"""Consent-based officer shift tracking over the existing SQLite database."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

import early_warning_service as service

try:
    import bcrypt
except ImportError:  # capability remains unavailable until the optional package is installed
    bcrypt = None


JWT_ISSUER = "rouge-officer-tracking"
JWT_TTL_SECONDS = 12 * 60 * 60
LOCATION_RETENTION_SECONDS = 30 * 24 * 60 * 60
LOCATION_MAX_ACCURACY_METERS = 200
LOCATION_MIN_INTERVAL_SECONDS = 30
LOCATION_MIN_DISTANCE_METERS = 50
CONSENT_VERSION = "2026-11-23"
PIN_PATTERN = re.compile(r"^[0-9]{4,6}$")
SERVICE_NUMBER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{2,79}$")
INCIDENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,49}$")
LOCATION_VIEW_REASONS = {"Dispatch", "SOS", "Welfare Check", "Routine"}
RANKS = {
    "Constable", "Corporal", "Sergeant", "Inspector", "ASP", "DSP", "SP",
    "CSP", "ACP", "DCP", "CP",
}
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(service.DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def initialise_tracking_database() -> None:
    """Extend existing official accounts and add shift/location tables."""
    service.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = _connect()
    try:
        account_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(official_access)")
        }
        account_migrations = {
            "rank": "TEXT NOT NULL DEFAULT ''",
            "division": "TEXT NOT NULL DEFAULT ''",
            "station": "TEXT NOT NULL DEFAULT ''",
            "work_phone": "TEXT NOT NULL DEFAULT ''",
            "tracking_pin_hash": "TEXT",
            "tracking_status": (
                "TEXT CHECK (tracking_status IS NULL OR tracking_status IN "
                "('PENDING_FIRST_LOGIN', 'ACTIVE', 'SUSPENDED', 'DEACTIVATED'))"
            ),
            "tracking_force_pin_change": "INTEGER NOT NULL DEFAULT 0",
            "tracking_created_at": "TEXT",
            "tracking_updated_at": "TEXT",
        }
        for column, definition in account_migrations.items():
            if column not in account_columns:
                connection.execute(
                    f"ALTER TABLE official_access ADD COLUMN {column} {definition}"
                )
        connection.executescript("""
            CREATE INDEX IF NOT EXISTS official_access_tracking_assignment
                ON official_access(tracking_status, division, station, service_number);
            CREATE TABLE IF NOT EXISTS shifts (
                shift_id TEXT PRIMARY KEY,
                service_key TEXT NOT NULL REFERENCES official_access(service_key),
                service_number TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'ENDED', 'SOS')),
                booked_on_at TEXT NOT NULL,
                booked_off_at TEXT,
                consent_at TEXT NOT NULL,
                consent_version TEXT NOT NULL,
                device_info TEXT NOT NULL DEFAULT ''
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_shift_per_officer
                ON shifts(service_key) WHERE status='ACTIVE';
            CREATE INDEX IF NOT EXISTS shifts_status_time
                ON shifts(status, booked_on_at);
            CREATE TABLE IF NOT EXISTS locations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shift_id TEXT NOT NULL REFERENCES shifts(shift_id),
                lat REAL NOT NULL,
                lng REAL NOT NULL,
                accuracy REAL NOT NULL,
                speed REAL,
                timestamp TEXT NOT NULL,
                sample_epoch REAL NOT NULL,
                battery_percent INTEGER,
                received_epoch REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS locations_shift_time
                ON locations(shift_id, received_epoch DESC);
            CREATE TABLE IF NOT EXISTS sos_alerts (
                id TEXT PRIMARY KEY,
                shift_id TEXT NOT NULL REFERENCES shifts(shift_id),
                service_key TEXT NOT NULL REFERENCES official_access(service_key),
                service_number TEXT NOT NULL,
                lat REAL NOT NULL,
                lng REAL NOT NULL,
                accuracy REAL NOT NULL,
                created_at TEXT NOT NULL,
                created_epoch REAL NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('OPEN', 'DISMISSED')),
                dismissed_by TEXT,
                dismissed_at TEXT
            );
            CREATE INDEX IF NOT EXISTS sos_alerts_status_time
                ON sos_alerts(status, created_epoch DESC);
            CREATE TABLE IF NOT EXISTS duty_area_geofences (
                division TEXT NOT NULL,
                station TEXT NOT NULL,
                center_lat REAL NOT NULL,
                center_lng REAL NOT NULL,
                radius_meters REAL NOT NULL,
                updated_by TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (division, station)
            );
        """)
        audit_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(audit_log)")
        }
        for column in ("who_viewed", "whose_location", "viewed_at", "incident_number"):
            if column not in audit_columns:
                connection.execute(f"ALTER TABLE audit_log ADD COLUMN {column} TEXT")
        location_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(locations)")
        }
        if "sample_epoch" not in location_columns:
            connection.execute(
                "ALTER TABLE locations ADD COLUMN sample_epoch REAL NOT NULL DEFAULT 0"
            )
        connection.executescript("""
            CREATE TRIGGER IF NOT EXISTS audit_no_update
            BEFORE UPDATE ON audit_log BEGIN
                SELECT RAISE(ABORT, 'audit log is append-only');
            END;
            CREATE TRIGGER IF NOT EXISTS audit_no_delete
            BEFORE DELETE ON audit_log BEGIN
                SELECT RAISE(ABORT, 'audit log is append-only');
            END;
        """)
        connection.commit()
    finally:
        connection.close()


def cleanup_expired_location_data(now_epoch: float | None = None) -> int:
    """Delete location and SOS coordinates older than 30 days, retaining audit history."""
    cutoff = (now_epoch if now_epoch is not None else time.time()) - LOCATION_RETENTION_SECONDS
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        deleted_locations = connection.execute(
            "DELETE FROM locations WHERE sample_epoch < ? OR received_epoch < ?",
            (cutoff, cutoff),
        ).rowcount
        connection.execute("DELETE FROM sos_alerts WHERE created_epoch < ?", (cutoff,))
        connection.commit()
        return deleted_locations
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def retention_loop() -> None:
    while True:
        try:
            deleted = cleanup_expired_location_data()
            if deleted:
                print(f"[officer-tracking] removed {deleted} location point(s) past retention")
        except sqlite3.Error as exc:
            print(f"[officer-tracking] location retention cleanup failed: {exc}", flush=True)
        time.sleep(60 * 60)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _jwt_secret() -> bytes:
    secret = os.environ.get("NSP_TRACKING_JWT_SECRET", "").encode("utf-8")
    if len(secret) < 32:
        raise RuntimeError(
            "Officer tracking is not configured: set NSP_TRACKING_JWT_SECRET "
            "to a persistent random value of at least 32 bytes."
        )
    return secret


def _issue_token(service_number: str, force_pin_change: bool) -> str:
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(json.dumps({
        "iss": JWT_ISSUER,
        "sub": service_number,
        "role": "officer",
        "force_pin_change": force_pin_change,
        "iat": now,
        "exp": now + JWT_TTL_SECONDS,
        "jti": secrets.token_urlsafe(16),
    }, separators=(",", ":")).encode())
    message = f"{header}.{payload}".encode("ascii")
    signature = hmac.new(_jwt_secret(), message, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url(signature)}"


def _decode_token(token: str) -> dict[str, Any] | None:
    try:
        header_text, payload_text, signature_text = token.split(".")
        header = json.loads(base64.urlsafe_b64decode(header_text + "=" * (-len(header_text) % 4)))
        payload = json.loads(base64.urlsafe_b64decode(payload_text + "=" * (-len(payload_text) % 4)))
        if header != {"alg": "HS256", "typ": "JWT"}:
            return None
        message = f"{header_text}.{payload_text}".encode("ascii")
        expected = _b64url(hmac.new(_jwt_secret(), message, hashlib.sha256).digest())
        if not hmac.compare_digest(expected, signature_text):
            return None
        if (
            payload.get("iss") != JWT_ISSUER
            or payload.get("role") != "officer"
            or not isinstance(payload.get("sub"), str)
            or not isinstance(payload.get("exp"), int)
            or payload["exp"] <= int(time.time())
        ):
            return None
        return payload
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, RuntimeError):
        return None


def _send(handler: Any, status: int, payload: dict[str, Any]) -> None:
    handler._json(status, payload)


def _trusted_proxy_hosts() -> set[str]:
    """Forwarding proxy addresses that may assert X-Forwarded-Proto for us."""
    configured = os.environ.get("NSP_TRUSTED_PROXY_HOSTS", "")
    return {part.strip() for part in configured.split(",") if part.strip()}


def _require_secure_request(handler: Any) -> bool:
    """Allow localhost development or a trusted reverse proxy that terminates TLS.

    Behind a PaaS router (Render, Fly, Cloud Run) the peer address is the proxy,
    never loopback, so the proxy check must not require a loopback peer. Instead it
    requires (a) NSP_TRUST_PROXY_TLS=true, (b) the first X-Forwarded-Proto value to
    be https, and (c) the peer to be a configured NSP_TRUSTED_PROXY_HOSTS entry when
    that list is set. Leaving the list empty trusts any Peer that passes (a) and (b);
    set it to the platform's proxy range to close off header spoofing.
    """
    try:
        peer = str(ipaddress.ip_address(handler.client_address[0]))
    except (ValueError, IndexError):
        peer = ""
    peer_is_loopback = False
    if peer:
        try:
            peer_is_loopback = ipaddress.ip_address(peer).is_loopback
        except ValueError:
            peer_is_loopback = False
    host = handler.headers.get("Host", "").split(":", 1)[0].strip("[]").casefold()
    host_is_loopback = host in {"localhost", "127.0.0.1", "::1"}
    forwarded_proto = (
        handler.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().casefold()
    )
    trusted = _trusted_proxy_hosts()
    proxy_is_trusted = not trusted or peer in trusted
    trusted_proxy_tls = (
        os.environ.get("NSP_TRACKING_TRUST_PROXY_TLS", "").casefold() == "true"
        or os.environ.get("NSP_TRUST_PROXY_TLS", "").casefold() == "true"
    ) and forwarded_proto == "https" and bool(peer) and proxy_is_trusted
    if (peer_is_loopback and host_is_loopback) or trusted_proxy_tls:
        return True
    _send(handler, 403, {"error": "Officer tracking requires HTTPS."})
    return False


def _token_from_request(handler: Any) -> str:
    return handler.headers.get("Authorization", "").removeprefix("Bearer ").strip()


def _require_officer(handler: Any, allow_pin_change: bool = False) -> dict[str, Any] | None:
    claims = _decode_token(_token_from_request(handler))
    if not claims:
        _send(handler, 401, {"error": "A valid officer JWT is required."})
        return None
    service_number = claims["sub"]
    connection = _connect()
    try:
        officer = connection.execute(
            """SELECT status, tracking_status, tracking_force_pin_change
               FROM official_access WHERE service_key=?""",
            (service_number.casefold(),),
        ).fetchone()
    finally:
        connection.close()
    if (
        not officer or officer["status"] != "approved"
        or officer["tracking_status"] in {"SUSPENDED", "DEACTIVATED"}
    ):
        _send(handler, 401, {"error": "This officer account is not active."})
        return None
    must_change = bool(officer["tracking_force_pin_change"])
    if must_change and not allow_pin_change:
        _send(handler, 403, {"error": "Change the temporary PIN before using shift features."})
        return None
    if not must_change and claims.get("force_pin_change") is True:
        _send(handler, 401, {"error": "The officer session is no longer valid; sign in again."})
        return None
    return {"service_number": service_number, "claims": claims, "must_change": must_change}


def _configured_service_numbers(variable: str) -> set[str]:
    return {
        part.strip().casefold()
        for part in os.environ.get(variable, "").split(",")
        if part.strip()
    }


def _require_control_role(handler: Any, allowed_roles: set[str]) -> tuple[str, str] | None:
    token = _token_from_request(handler)
    session = service.AUTH_SESSIONS.get(token)
    if not session or session.get("expires", 0) <= time.time():
        _send(handler, 401, {"error": "Sign in through the existing official account first."})
        return None
    service_number = str(session.get("service", ""))
    official_type = str(session.get("type", ""))
    if (
        not service_number
        or service_number.casefold() != handler.headers.get("X-NSP-Official", "").casefold()
        or official_type != handler.headers.get("X-NSP-Official-Type", "")
        or official_type not in {"Police officer", "Military intelligence"}
    ):
        _send(handler, 403, {"error": "The official session identity does not match this request."})
        return None
    connection = _connect()
    try:
        account = connection.execute(
            "SELECT status FROM official_access WHERE service_key=?",
            (service_number.casefold(),),
        ).fetchone()
    finally:
        connection.close()
    if not account or account["status"] != "approved":
        _send(handler, 403, {"error": "The official account is not currently approved."})
        return None
    roles = _control_roles(service_number)
    role = next((candidate for candidate in ("admin", "supervisor")
                 if candidate in roles and candidate in allowed_roles), "")
    if not role:
        _send(handler, 403, {"error": "This official is not configured for that tracking role."})
        return None
    return service_number, role


def _control_roles(service_number: str) -> list[str]:
    normalized = service_number.casefold()
    roles = []
    if normalized in _configured_service_numbers("NSP_TRACKING_ADMIN_SERVICE_NUMBERS"):
        roles.append("admin")
    if normalized in _configured_service_numbers("NSP_TRACKING_SUPERVISOR_SERVICE_NUMBERS"):
        roles.append("supervisor")
    return roles


def _text(value: Any, field: str, max_length: int, required: bool = True) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    result = service.clean_text(value, max_length)
    if required and not result:
        raise ValueError(f"{field} is required.")
    return result


def _service_number(value: Any) -> str:
    result = _text(value, "Service Number", 80).upper()
    if not SERVICE_NUMBER_PATTERN.fullmatch(result):
        raise ValueError("Service Number contains unsupported characters.")
    return result


def _pin_hash(pin: Any) -> str:
    if not isinstance(pin, str) or not PIN_PATTERN.fullmatch(pin):
        raise ValueError("PIN must contain 4 to 6 digits.")
    if bcrypt is None:
        raise RuntimeError("Install the officer-tracking dependencies before managing PINs.")
    return bcrypt.hashpw(pin.encode("ascii"), bcrypt.gensalt(rounds=12)).decode("ascii")


def _require_jwt_configuration(handler: Any) -> bool:
    try:
        _jwt_secret()
        return True
    except RuntimeError as exc:
        _send(handler, 503, {"error": str(exc)})
        return False


def _officer_fields(payload: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
    name = _text(payload.get("full_name", payload.get("fullName")), "Full Name", 120)
    service = _service_number(payload.get("service_number", payload.get("serviceNumber")))
    rank = _text(payload.get("rank"), "Rank", 24)
    if rank not in RANKS:
        raise ValueError("Choose a supported police rank.")
    division = _text(payload.get("division"), "Division", 80)
    station = _text(payload.get("station"), "Station", 100)
    phone = _text(payload.get("work_phone", payload.get("workPhone", "")), "Work Phone", 40, False)
    return name, service, rank, division, station, phone


def _audit(
    connection: sqlite3.Connection,
    who: str,
    action: str,
    reason: str,
    case_ref: str = "—",
    details: dict[str, Any] | None = None,
    who_viewed: str | None = None,
    whose_location: str | None = None,
    viewed_at: str | None = None,
    incident_number: str | None = None,
) -> None:
    stamp = _iso()
    connection.execute(
        """INSERT INTO audit_log
           (when_utc, who, action, case_ref, reason, details_json,
            who_viewed, whose_location, viewed_at, incident_number)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            stamp, service.clean_text(who, 80) or "UNKNOWN", service.clean_text(action, 220),
            service.clean_text(case_ref, 100) or "—", service.clean_text(reason, 500) or "Not provided",
            json.dumps(details or {}, ensure_ascii=False), who_viewed, whose_location,
            viewed_at, incident_number,
        ),
    )


def _audit_action(
    who: str, action: str, reason: str, details: dict[str, Any] | None = None
) -> None:
    connection = _connect()
    try:
        _audit(connection, who, action, reason, details=details)
        connection.commit()
    finally:
        connection.close()


def _record_location_view(
    connection: sqlite3.Connection,
    viewer: str,
    subject: str,
    reason: str,
    incident: str,
) -> None:
    viewed_at = _iso()
    _audit(
        connection, viewer, "OFFICER LOCATION VIEWED", reason, incident,
        details={"incidentNumber": incident, "reason": reason},
        who_viewed=viewer, whose_location=subject, viewed_at=viewed_at,
        incident_number=incident,
    )


def _view_params(query: dict[str, list[str]]) -> tuple[str, str]:
    reason = query.get("reason", [""])[0]
    incident = query.get("incident_number", [""])[0]
    if reason not in LOCATION_VIEW_REASONS:
        raise ValueError("Choose Dispatch, SOS, Welfare Check, or Routine as the view reason.")
    if not isinstance(incident, str) or not INCIDENT_PATTERN.fullmatch(incident):
        raise ValueError("A valid incident number is required for every location view.")
    return reason, incident


def _parse_timestamp(value: Any) -> tuple[str, float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        epoch = float(value)
        if epoch > 10_000_000_000:
            epoch /= 1000
        instant = datetime.fromtimestamp(epoch, timezone.utc)
    elif isinstance(value, str):
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        instant = instant.astimezone(timezone.utc)
        epoch = instant.timestamp()
    else:
        raise ValueError("A valid location timestamp is required.")
    now_epoch = time.time()
    if epoch < now_epoch - LOCATION_RETENTION_SECONDS or epoch > now_epoch + 300:
        raise ValueError("Location timestamp is outside the accepted time range.")
    return _iso(instant), epoch


def _location_point(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "lat": row["lat"], "lng": row["lng"], "accuracy": row["accuracy"],
        "speed": row["speed"], "timestamp": row["timestamp"],
        "batteryPercent": row["battery_percent"],
    }


def _haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lam = math.radians(lng2 - lng1)
    value = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lam / 2) ** 2
    )
    return radius * 2 * math.atan2(math.sqrt(value), math.sqrt(max(0, 1 - value)))


def _handle_officer_login(handler: Any, payload: dict[str, Any]) -> bool:
    if "pin" not in payload or payload.get("officialType"):
        return False
    if bcrypt is None:
        _send(handler, 503, {"error": "Officer sign-in is unavailable until bcrypt is installed."})
        return True
    service_number = payload.get("serviceNumber")
    pin = payload.get("pin")
    try:
        service = _service_number(service_number)
    except ValueError:
        _send(handler, 400, {"error": "Enter a valid service number and 4–6 digit PIN."})
        return True
    if not isinstance(pin, str) or not PIN_PATTERN.fullmatch(pin):
        _send(handler, 400, {"error": "Enter a valid service number and 4–6 digit PIN."})
        return True
    if not _secure_login_attempt_allowed(handler, service):
        _send(handler, 429, {"error": "Too many sign-in attempts. Try again in 15 minutes."})
        return True
    connection = _connect()
    try:
        row = connection.execute(
            """SELECT service_number, status, tracking_pin_hash, tracking_status,
                      tracking_force_pin_change
               FROM official_access WHERE service_key=?""",
            (service.casefold(),),
        ).fetchone()
    finally:
        connection.close()
    verified = bool(
        row and row["status"] == "approved"
        and row["tracking_status"] in {"PENDING_FIRST_LOGIN", "ACTIVE"}
        and row["tracking_pin_hash"]
    )
    try:
        verified = verified and bcrypt.checkpw(
            pin.encode("ascii"), row["tracking_pin_hash"].encode("ascii")
        )
    except (ValueError, TypeError):
        verified = False
    if not verified:
        _send(handler, 401, {"error": "No active officer account matches those sign-in details."})
        return True
    try:
        token = _issue_token(row["service_number"], bool(row["tracking_force_pin_change"]))
    except RuntimeError as exc:
        _send(handler, 503, {"error": str(exc)})
        return True
    _clear_login_attempts(handler, service)
    _audit_action(row["service_number"], "OFFICER SIGN-IN", "Service number and PIN verified")
    _send(handler, 200, {
        "ok": True, "serviceNumber": row["service_number"], "token": token,
        "tokenType": "Bearer", "expiresIn": JWT_TTL_SECONDS,
        "mustChangePin": bool(row["tracking_force_pin_change"]),
    })
    return True


def _client_key(handler: Any, service: str) -> str:
    return f"{handler.client_address[0]}:{service.casefold()}"


def _secure_login_attempt_allowed(handler: Any, service: str) -> bool:
    key = _client_key(handler, service)
    now = time.time()
    with _LOGIN_LOCK:
        attempts = [when for when in _LOGIN_ATTEMPTS.get(key, []) if now - when < 900]
        if len(attempts) >= 8:
            _LOGIN_ATTEMPTS[key] = attempts
            return False
        attempts.append(now)
        _LOGIN_ATTEMPTS[key] = attempts
        return True


def _clear_login_attempts(handler: Any, service: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_ATTEMPTS.pop(_client_key(handler, service), None)


def _handle_change_pin(handler: Any, payload: dict[str, Any]) -> bool:
    auth = _require_officer(handler, allow_pin_change=True)
    if not auth:
        return True
    if bcrypt is None:
        _send(handler, 503, {"error": "Officer PIN changes are unavailable until bcrypt is installed."})
        return True
    try:
        _jwt_secret()
    except RuntimeError as exc:
        _send(handler, 503, {"error": str(exc)})
        return True
    try:
        new_hash = _pin_hash(payload.get("newPin"))
    except ValueError as exc:
        _send(handler, 400, {"error": str(exc)})
        return True
    service = auth["service_number"]
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT status, tracking_status, tracking_force_pin_change FROM official_access
               WHERE service_key=?""",
            (service.casefold(),),
        ).fetchone()
        if (
            not row or row["status"] != "approved"
            or row["tracking_status"] not in {"PENDING_FIRST_LOGIN", "ACTIVE"}
        ):
            connection.rollback()
            _send(handler, 403, {"error": "This officer account cannot change its PIN."})
            return True
        connection.execute(
            """UPDATE official_access SET tracking_pin_hash=?, tracking_force_pin_change=0,
               tracking_status=CASE WHEN tracking_status='PENDING_FIRST_LOGIN' THEN 'ACTIVE'
                                    ELSE tracking_status END,
               tracking_updated_at=? WHERE service_key=?""",
            (new_hash, _iso(), service.casefold()),
        )
        _audit(connection, service, "OFFICER PIN CHANGED", "Officer changed temporary PIN")
        connection.commit()
    finally:
        connection.close()
    try:
        token = _issue_token(service, False)
    except RuntimeError as exc:
        _send(handler, 503, {"error": str(exc)})
        return True
    _send(handler, 200, {
        "ok": True, "serviceNumber": service, "token": token,
        "tokenType": "Bearer", "expiresIn": JWT_TTL_SECONDS, "mustChangePin": False,
    })
    return True


def _role_response(handler: Any) -> bool:
    role = _require_control_role(handler, {"admin", "supervisor"})
    if not role:
        return True
    _send(handler, 200, {
        "role": role[1], "roles": _control_roles(role[0]), "serviceNumber": role[0],
    })
    return True


def _add_officer(
    connection: sqlite3.Connection, payload: dict[str, Any], actor: str
) -> str:
    name, service_number, rank, division, station, phone = _officer_fields(payload)
    pin_hash = _pin_hash(payload.get("temp_pin", payload.get("tempPin")))
    now = _iso()
    now_epoch = time.time()
    passcode_salt = os.urandom(16)
    random_passcode = secrets.token_urlsafe(32)
    passcode_hash = hashlib.pbkdf2_hmac(
        "sha256", random_passcode.encode("utf-8"), passcode_salt,
        service.PASSCODE_ITERATIONS,
    )
    existing = connection.execute(
        """SELECT official_type, status, tracking_status FROM official_access
           WHERE service_key=?""",
        (service_number.casefold(),),
    ).fetchone()
    if existing:
        if existing["tracking_status"] is not None:
            raise sqlite3.IntegrityError("Duplicate Service Number.")
        if existing["official_type"] != "Police officer" or existing["status"] != "approved":
            raise ValueError("An existing account must be an approved Police officer account.")
        connection.execute(
            """UPDATE official_access SET full_name=?, agency_unit=?, rank=?, division=?,
               station=?, work_phone=?, tracking_pin_hash=?,
               tracking_status='PENDING_FIRST_LOGIN', tracking_force_pin_change=1,
               tracking_created_at=?, tracking_updated_at=?
               WHERE service_key=?""",
            (
                name, f"{division} / {station}", rank, division, station, phone,
                pin_hash, now, now, service_number.casefold(),
            ),
        )
    else:
        connection.execute(
            """INSERT INTO official_access
               (service_key, service_number, full_name, official_type, agency_unit,
                passcode_salt, passcode_hash, photo_data, fingerprint_enrolled, status,
                requested_epoch, reviewer, reviewed_epoch, rank, division, station,
                work_phone, tracking_pin_hash, tracking_status,
                tracking_force_pin_change, tracking_created_at, tracking_updated_at)
               VALUES (?, ?, ?, 'Police officer', ?, ?, ?, '', 1, 'approved', ?, ?, ?,
                       ?, ?, ?, ?, ?, 'PENDING_FIRST_LOGIN', 1, ?, ?)""",
            (
                service_number.casefold(), service_number, name, f"{division} / {station}",
                passcode_salt.hex(), passcode_hash.hex(), now_epoch, actor, now_epoch,
                rank, division, station, phone, pin_hash, now, now,
            ),
        )
    _audit(
        connection, actor, "OFFICER ADDED",
        "Admin created a pending officer account", service_number,
        {"rank": rank, "division": division, "station": station},
    )
    return service_number


def _handle_add_officer(handler: Any, payload: dict[str, Any]) -> bool:
    role = _require_control_role(handler, {"admin"})
    if not role:
        return True
    if bcrypt is None:
        _send(handler, 503, {"error": "Officer management is unavailable until bcrypt is installed."})
        return True
    if not _require_jwt_configuration(handler):
        return True
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        service = _add_officer(connection, payload, role[0])
        connection.commit()
    except sqlite3.IntegrityError:
        connection.rollback()
        _send(handler, 409, {"error": "That Service Number already exists."})
        return True
    except ValueError as exc:
        connection.rollback()
        _send(handler, 400, {"error": str(exc)})
        return True
    finally:
        connection.close()
    _send(handler, 201, {"added": 1, "serviceNumber": service, "status": "PENDING_FIRST_LOGIN"})
    return True


def _handle_bulk_add(handler: Any, payload: dict[str, Any]) -> bool:
    role = _require_control_role(handler, {"admin"})
    if not role:
        return True
    if bcrypt is None:
        _send(handler, 503, {"error": "Officer management is unavailable until bcrypt is installed."})
        return True
    if not _require_jwt_configuration(handler):
        return True
    records = payload.get("officers")
    if not isinstance(records, list) or not records or len(records) > 250:
        _send(handler, 400, {"error": "Provide between 1 and 250 officers."})
        return True
    added = 0
    skipped = 0
    errors: list[dict[str, Any]] = []
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        for index, record in enumerate(records, 1):
            if not isinstance(record, dict):
                skipped += 1
                if len(errors) < 100:
                    errors.append({"row": index, "error": "Each row must be an object."})
                continue
            try:
                _add_officer(connection, record, role[0])
                added += 1
            except sqlite3.IntegrityError:
                skipped += 1
                if len(errors) < 100:
                    errors.append({"row": index, "error": "Duplicate Service Number."})
            except ValueError as exc:
                skipped += 1
                if len(errors) < 100:
                    errors.append({"row": index, "error": str(exc)})
        connection.commit()
    except sqlite3.Error as exc:
        connection.rollback()
        _send(handler, 500, {"error": f"Bulk upload failed; no officers were added: {exc}"})
        return True
    finally:
        connection.close()
    _send(handler, 200, {"added": added, "skipped": skipped, "errors": errors})
    return True


def _target_service(path: str, prefix: str) -> str:
    encoded = path.removeprefix(prefix)
    if not encoded or "/" in encoded:
        raise ValueError("A valid Service Number is required.")
    return _service_number(urllib.parse.unquote(encoded))


def _admin_officer_action(
    handler: Any, path: str, payload: dict[str, Any]
) -> bool:
    actions = {
        "/api/admin/suspend-officer": "suspend",
        "/api/admin/deactivate-officer": "deactivate",
        "/api/admin/transfer-officer": "transfer",
        "/api/admin/reset-pin": "reset-pin",
    }
    action = actions.get(path)
    if not action:
        return False
    role = _require_control_role(handler, {"admin"})
    if not role:
        return True
    if action == "reset-pin" and bcrypt is None:
        _send(handler, 503, {"error": "PIN reset is unavailable until bcrypt is installed."})
        return True
    if action == "reset-pin" and not _require_jwt_configuration(handler):
        return True
    try:
        service = _service_number(payload.get("serviceNumber"))
    except ValueError as exc:
        _send(handler, 400, {"error": str(exc)})
        return True
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        officer = connection.execute(
            """SELECT tracking_status FROM official_access
               WHERE service_key=? AND tracking_status IS NOT NULL""",
            (service.casefold(),),
        ).fetchone()
        if not officer:
            connection.rollback()
            _send(handler, 404, {"error": "Officer not found."})
            return True
        if action == "transfer":
            try:
                division = _text(payload.get("division"), "Division", 80)
                station = _text(payload.get("station"), "Station", 100)
            except ValueError as exc:
                connection.rollback()
                _send(handler, 400, {"error": str(exc)})
                return True
            connection.execute(
                """UPDATE official_access SET division=?, station=?, agency_unit=?,
                   tracking_updated_at=? WHERE service_key=?""",
                (division, station, f"{division} / {station}", _iso(), service.casefold()),
            )
        elif action == "reset-pin":
            try:
                new_hash = _pin_hash(payload.get("tempPin"))
            except ValueError as exc:
                connection.rollback()
                _send(handler, 400, {"error": str(exc)})
                return True
            if officer["tracking_status"] == "DEACTIVATED":
                connection.rollback()
                _send(handler, 409, {"error": "A deactivated officer cannot receive a PIN reset."})
                return True
            connection.execute(
                """UPDATE official_access SET tracking_pin_hash=?, tracking_force_pin_change=1,
                   tracking_updated_at=? WHERE service_key=?""",
                (new_hash, _iso(), service.casefold()),
            )
        else:
            status = "SUSPENDED" if action == "suspend" else "DEACTIVATED"
            connection.execute(
                """UPDATE official_access SET tracking_status=?, tracking_updated_at=?
                   WHERE service_key=?""",
                (status, _iso(), service.casefold()),
            )
            connection.execute(
                """UPDATE shifts SET status='ENDED', booked_off_at=?
                   WHERE service_key=? AND status='ACTIVE'""",
                (_iso(), service.casefold()),
            )
        _audit(
            connection, role[0], f"OFFICER {action.upper().replace('-', ' ')}",
            "Admin action", service,
            {"status": action, "division": payload.get("division"), "station": payload.get("station")},
        )
        connection.commit()
    except sqlite3.Error as exc:
        connection.rollback()
        _send(handler, 500, {"error": f"Officer action failed: {exc}"})
        return True
    finally:
        connection.close()
    _send(handler, 200, {"ok": True, "serviceNumber": service, "action": action})
    return True


def _handle_geofence(handler: Any, payload: dict[str, Any]) -> bool:
    role = _require_control_role(handler, {"admin"})
    if not role:
        return True
    try:
        division = _text(payload.get("division"), "Division", 80)
        station = _text(payload.get("station"), "Station", 100)
        lat = float(payload.get("lat"))
        lng = float(payload.get("lng"))
        radius = float(payload.get("radiusMeters"))
        if (
            not all(math.isfinite(value) for value in (lat, lng, radius))
            or not -90 <= lat <= 90 or not -180 <= lng <= 180
            or not 50 <= radius <= 50_000
        ):
            raise ValueError("Enter valid coordinates and a geofence radius from 50 to 50,000 metres.")
    except (TypeError, ValueError) as exc:
        _send(handler, 400, {"error": str(exc) or "Enter valid geofence details."})
        return True
    connection = _connect()
    try:
        connection.execute(
            """INSERT INTO duty_area_geofences
               (division, station, center_lat, center_lng, radius_meters, updated_by, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(division, station) DO UPDATE SET
                 center_lat=excluded.center_lat, center_lng=excluded.center_lng,
                 radius_meters=excluded.radius_meters, updated_by=excluded.updated_by,
                 updated_at=excluded.updated_at""",
            (division, station, lat, lng, radius, role[0], _iso()),
        )
        _audit(connection, role[0], "DUTY AREA GEOFENCE UPDATED",
               "Admin updated station geofence", f"{division}/{station}",
               {"radiusMeters": radius})
        connection.commit()
    finally:
        connection.close()
    _send(handler, 200, {"ok": True})
    return True


def _handle_book_on(handler: Any, payload: dict[str, Any]) -> bool:
    auth = _require_officer(handler)
    if not auth:
        return True
    if payload.get("consent") is not True:
        _send(handler, 400, {"error": "Explicit consent is required for every shift."})
        return True
    service = auth["service_number"]
    try:
        device_info = _text(payload.get("deviceInfo", ""), "Device info", 300, False)
    except ValueError as exc:
        _send(handler, 400, {"error": str(exc)})
        return True
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        officer = connection.execute(
            """SELECT status, tracking_status FROM official_access
               WHERE service_key=?""",
            (service.casefold(),),
        ).fetchone()
        if (
            not officer or officer["status"] != "approved"
            or officer["tracking_status"] != "ACTIVE"
        ):
            connection.rollback()
            _send(handler, 403, {"error": "Only active officers can book on."})
            return True
        existing = connection.execute(
            "SELECT shift_id FROM shifts WHERE service_key=? AND status='ACTIVE'",
            (service.casefold(),),
        ).fetchone()
        if existing:
            connection.rollback()
            _send(handler, 409, {"error": "An active shift already exists for this officer."})
            return True
        shift_id = f"SH-{secrets.token_urlsafe(18)}"
        booked_on = _iso()
        connection.execute(
            """INSERT INTO shifts
               (shift_id, service_key, service_number, status, booked_on_at, booked_off_at,
                consent_at, consent_version, device_info)
               VALUES (?, ?, ?, 'ACTIVE', ?, NULL, ?, ?, ?)""",
            (
                shift_id, service.casefold(), service, booked_on, booked_on,
                CONSENT_VERSION, device_info,
            ),
        )
        _audit(connection, service, "SHIFT BOOKED ON",
               "Officer explicitly consented to location sharing for this shift",
               shift_id, {"consentVersion": CONSENT_VERSION})
        connection.commit()
    except sqlite3.IntegrityError:
        connection.rollback()
        _send(handler, 409, {"error": "An active shift already exists for this officer."})
        return True
    finally:
        connection.close()
    _send(handler, 201, {
        "shiftId": shift_id, "status": "ACTIVE", "bookedOnAt": booked_on,
        "consentAt": booked_on,
    })
    return True


def _handle_book_off(handler: Any, payload: dict[str, Any]) -> bool:
    auth = _require_officer(handler)
    if not auth:
        return True
    service = auth["service_number"]
    requested_shift = payload.get("shiftId")
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        query = "SELECT shift_id FROM shifts WHERE service_key=? AND status='ACTIVE'"
        params: tuple[Any, ...] = (service.casefold(),)
        if requested_shift:
            query += " AND shift_id=?"
            params += (requested_shift,)
        shift = connection.execute(query, params).fetchone()
        if not shift:
            connection.rollback()
            _send(handler, 200, {"ok": True, "status": "ENDED"})
            return True
        booked_off = _iso()
        connection.execute(
            "UPDATE shifts SET status='ENDED', booked_off_at=? WHERE shift_id=? AND status='ACTIVE'",
            (booked_off, shift["shift_id"]),
        )
        _audit(connection, service, "SHIFT BOOKED OFF",
               "Officer stopped location sharing", shift["shift_id"])
        connection.commit()
    finally:
        connection.close()
    _send(handler, 200, {"ok": True, "status": "ENDED", "bookedOffAt": booked_off})
    return True


def _handle_location(handler: Any, payload: dict[str, Any]) -> bool:
    auth = _require_officer(handler)
    if not auth:
        return True
    try:
        shift_id = _text(payload.get("shiftId"), "Shift ID", 80)
        lat, lng = float(payload.get("lat")), float(payload.get("lng"))
        accuracy = float(payload.get("accuracy"))
        if (
            not all(math.isfinite(value) for value in (lat, lng, accuracy))
            or not -90 <= lat <= 90 or not -180 <= lng <= 180
            or not 0 <= accuracy <= LOCATION_MAX_ACCURACY_METERS
        ):
            raise ValueError("Coordinates must be valid and accuracy must be 200 metres or better.")
        speed_value = payload.get("speed")
        speed = None if speed_value is None else float(speed_value)
        if speed is not None and (not math.isfinite(speed) or not 0 <= speed <= 100):
            raise ValueError("Speed must be a non-negative metres-per-second value.")
        battery_value = payload.get("batteryPercent")
        battery = None if battery_value is None else int(battery_value)
        if battery is not None and not 0 <= battery <= 100:
            raise ValueError("Battery percentage must be between 0 and 100.")
        stamp, timestamp_epoch = _parse_timestamp(payload.get("timestamp"))
    except (TypeError, ValueError, OverflowError) as exc:
        _send(handler, 400, {"error": str(exc) or "Invalid location update."})
        return True
    service = auth["service_number"]
    now_epoch = time.time()
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        shift = connection.execute(
            """SELECT booked_on_at FROM shifts
               WHERE shift_id=? AND service_key=? AND status='ACTIVE'""",
            (shift_id, service.casefold()),
        ).fetchone()
        if not shift:
            connection.rollback()
            _send(handler, 403, {"error": "Location updates require this officer's active shift."})
            return True
        shift_started = datetime.fromisoformat(shift["booked_on_at"].replace("Z", "+00:00")).timestamp()
        if timestamp_epoch < shift_started - 300:
            connection.rollback()
            _send(handler, 400, {"error": "Location timestamp predates this shift."})
            return True
        previous = connection.execute(
            """SELECT lat, lng, timestamp, received_epoch FROM locations
               WHERE shift_id=? ORDER BY received_epoch DESC LIMIT 1""",
            (shift_id,),
        ).fetchone()
        if previous:
            moved = _haversine_meters(previous["lat"], previous["lng"], lat, lng)
            previous_epoch = datetime.fromisoformat(
                previous["timestamp"].replace("Z", "+00:00")
            ).timestamp()
            elapsed = timestamp_epoch - previous_epoch
            if elapsed < LOCATION_MIN_INTERVAL_SECONDS and moved <= LOCATION_MIN_DISTANCE_METERS:
                connection.commit()
                _send(handler, 202, {"stored": False, "reason": "throttled"})
                return True
        connection.execute(
            """INSERT INTO locations
               (shift_id, lat, lng, accuracy, speed, timestamp, sample_epoch,
                battery_percent, received_epoch)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (shift_id, lat, lng, accuracy, speed, stamp, timestamp_epoch, battery, now_epoch),
        )
        connection.commit()
    finally:
        connection.close()
    _send(handler, 201, {"stored": True, "timestamp": stamp})
    return True


def _handle_sos(handler: Any, payload: dict[str, Any]) -> bool:
    auth = _require_officer(handler)
    if not auth:
        return True
    try:
        shift_id = _text(payload.get("shiftId"), "Shift ID", 80)
        lat, lng = float(payload.get("lat")), float(payload.get("lng"))
        accuracy = float(payload.get("accuracy"))
        if (
            not all(math.isfinite(value) for value in (lat, lng, accuracy))
            or not -90 <= lat <= 90 or not -180 <= lng <= 180
            or not 0 <= accuracy <= LOCATION_MAX_ACCURACY_METERS
        ):
            raise ValueError("A valid GPS fix with accuracy of 200 metres or better is required for SOS.")
    except (TypeError, ValueError) as exc:
        _send(handler, 400, {"error": str(exc) or "Invalid SOS location."})
        return True
    service = auth["service_number"]
    alert_id = f"SOS-{secrets.token_urlsafe(12)}"
    created = _iso()
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        active = connection.execute(
            """SELECT 1 FROM shifts
               WHERE shift_id=? AND service_key=? AND status='ACTIVE'""",
            (shift_id, service.casefold()),
        ).fetchone()
        if not active:
            connection.rollback()
            _send(handler, 403, {"error": "SOS requires this officer's active shift."})
            return True
        connection.execute(
            """INSERT INTO sos_alerts
               (id, shift_id, service_key, service_number, lat, lng, accuracy,
                created_at, created_epoch, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')""",
            (
                alert_id, shift_id, service.casefold(), service, lat, lng, accuracy,
                created, time.time(),
            ),
        )
        _audit(connection, service, "OFFICER SOS SENT", "Officer requested assistance",
               alert_id, {"accuracy": accuracy})
        connection.commit()
    finally:
        connection.close()
    _send(handler, 201, {"ok": True, "alertId": alert_id, "createdAt": created})
    return True


def _handle_sos_dismiss(handler: Any, path: str) -> bool:
    prefix = "/api/sos/"
    alert_id = path.removeprefix(prefix).removesuffix("/dismiss")
    if not alert_id or alert_id == path or "/" in alert_id:
        return False
    role = _require_control_role(handler, {"supervisor"})
    if not role:
        return True
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT service_number, status FROM sos_alerts WHERE id=?", (alert_id,)
        ).fetchone()
        if not row:
            connection.rollback()
            _send(handler, 404, {"error": "SOS alert not found."})
            return True
        connection.execute(
            """UPDATE sos_alerts SET status='DISMISSED', dismissed_by=?, dismissed_at=?
               WHERE id=? AND status='OPEN'""",
            (role[0], _iso(), alert_id),
        )
        _audit(connection, role[0], "SOS ALERT DISMISSED", "Supervisor acknowledged SOS",
               alert_id, {"serviceNumber": row["service_number"]})
        connection.commit()
    finally:
        connection.close()
    _send(handler, 200, {"ok": True, "status": "DISMISSED"})
    return True


def _get_officers(handler: Any, query: dict[str, list[str]]) -> bool:
    role = _require_control_role(handler, {"admin"})
    if not role:
        return True
    status_filter = query.get("status", [""])[0]
    params: list[Any] = []
    where = ""
    if status_filter:
        allowed = {"PENDING_FIRST_LOGIN", "ACTIVE", "SUSPENDED", "DEACTIVATED"}
        if status_filter not in allowed:
            _send(handler, 400, {"error": "Invalid officer status filter."})
            return True
        where = "WHERE tracking_status IS NOT NULL AND tracking_status=?"
        params.append(status_filter)
    else:
        where = "WHERE tracking_status IS NOT NULL"
    connection = _connect()
    try:
        rows = connection.execute(
            f"""SELECT service_number, full_name, rank, division, station, work_phone,
                       tracking_status, tracking_force_pin_change, tracking_created_at
                FROM official_access {where}
                ORDER BY division, station, full_name LIMIT 1000""",
            params,
        ).fetchall()
    finally:
        connection.close()
    _send(handler, 200, {"officers": [
        {
            "serviceNumber": row["service_number"], "fullName": row["full_name"],
            "rank": row["rank"], "division": row["division"], "station": row["station"],
            "workPhone": row["work_phone"], "status": row["tracking_status"],
            "forcePinChange": bool(row["tracking_force_pin_change"]),
            "createdAt": row["tracking_created_at"],
        }
        for row in rows
    ]})
    return True


def _get_current_shift(handler: Any) -> bool:
    auth = _require_officer(handler)
    if not auth:
        return True
    connection = _connect()
    try:
        shift = connection.execute(
            """SELECT shift_id, booked_on_at, consent_at FROM shifts
               WHERE service_key=? AND status='ACTIVE'
               ORDER BY booked_on_at DESC LIMIT 1""",
            (auth["service_number"].casefold(),),
        ).fetchone()
    finally:
        connection.close()
    sms_number = re.sub(r"[^+0-9]", "", os.environ.get("NSP_TRACKING_CONTROL_ROOM_SMS_NUMBER", ""))
    _send(handler, 200, {
        "shift": None if not shift else {
            "shiftId": shift["shift_id"], "status": "ACTIVE",
            "bookedOnAt": shift["booked_on_at"], "consentAt": shift["consent_at"],
        },
        "controlRoomSms": sms_number,
    })
    return True


def _get_on_duty(handler: Any, query: dict[str, list[str]]) -> bool:
    role = _require_control_role(handler, {"supervisor"})
    if not role:
        return True
    try:
        reason, incident = _view_params(query)
    except ValueError as exc:
        _send(handler, 400, {"error": str(exc)})
        return True
    division = service.clean_text(query.get("division", [""])[0], 80)
    station = service.clean_text(query.get("station", [""])[0], 100)
    where = ["s.status='ACTIVE'", "o.status='approved'", "o.tracking_status='ACTIVE'"]
    params: list[Any] = []
    if division:
        where.append("o.division=?")
        params.append(division)
    if station:
        where.append("o.station=?")
        params.append(station)
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            f"""SELECT o.service_number, o.full_name, o.rank, o.division, o.station,
                       s.shift_id, s.booked_on_at, l.lat, l.lng, l.accuracy, l.speed,
                       l.timestamp, l.battery_percent
                FROM official_access o JOIN shifts s ON s.service_key=o.service_key
                LEFT JOIN locations l ON l.id=(
                    SELECT recent.id FROM locations recent
                    WHERE recent.shift_id=s.shift_id
                    ORDER BY recent.received_epoch DESC LIMIT 1
                )
                WHERE {' AND '.join(where)}
                ORDER BY o.division, o.station, o.rank, o.full_name LIMIT 500""",
            params,
        ).fetchall()
        for row in rows:
            _record_location_view(connection, role[0], row["service_number"], reason, incident)
        geofences = connection.execute(
            """SELECT division, station, center_lat, center_lng, radius_meters
               FROM duty_area_geofences ORDER BY division, station"""
        ).fetchall()
        connection.commit()
    finally:
        connection.close()
    officers = []
    for row in rows:
        officers.append({
            "serviceNumber": row["service_number"], "fullName": row["full_name"],
            "rank": row["rank"], "division": row["division"], "station": row["station"],
            "status": "ACTIVE", "shiftId": row["shift_id"], "bookedOnAt": row["booked_on_at"],
            "lastUpdate": row["timestamp"], "lat": row["lat"], "lng": row["lng"],
            "accuracy": row["accuracy"], "speed": row["speed"],
            "batteryPercent": row["battery_percent"],
        })
    _send(handler, 200, {
        "officers": officers,
        "geofences": [{
            "division": row["division"], "station": row["station"],
            "lat": row["center_lat"], "lng": row["center_lng"],
            "radiusMeters": row["radius_meters"],
        } for row in geofences],
    })
    return True


def _get_officer_location(handler: Any, path: str, query: dict[str, list[str]]) -> bool:
    prefix = "/api/officer/"
    suffix = "/location"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return False
    encoded = path[len(prefix):-len(suffix)]
    if not encoded or "/" in encoded:
        return False
    role = _require_control_role(handler, {"supervisor"})
    if not role:
        return True
    try:
        service = _service_number(urllib.parse.unquote(encoded))
        reason, incident = _view_params(query)
    except ValueError as exc:
        _send(handler, 400, {"error": str(exc)})
        return True
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT o.service_number, o.full_name, o.rank, o.division, o.station,
                      s.shift_id, s.booked_on_at, l.lat, l.lng, l.accuracy, l.speed,
                      l.timestamp, l.battery_percent
               FROM official_access o JOIN shifts s ON s.service_key=o.service_key
               LEFT JOIN locations l ON l.id=(
                    SELECT recent.id FROM locations recent
                    WHERE recent.shift_id=s.shift_id
                    ORDER BY recent.received_epoch DESC LIMIT 1
               )
               WHERE o.service_key=? AND o.tracking_status='ACTIVE'
                 AND o.status='approved' AND s.status='ACTIVE'""",
            (service.casefold(),),
        ).fetchone()
        if not row:
            connection.rollback()
            _send(handler, 404, {"error": "No Booked On officer matched that Service Number."})
            return True
        _record_location_view(connection, role[0], row["service_number"], reason, incident)
        connection.commit()
    finally:
        connection.close()
    _send(handler, 200, {
        "officer": {
            "serviceNumber": row["service_number"], "fullName": row["full_name"],
            "rank": row["rank"], "division": row["division"], "station": row["station"],
            "status": "ACTIVE", "shiftId": row["shift_id"], "bookedOnAt": row["booked_on_at"],
            "lastUpdate": row["timestamp"], "location": {
                "lat": row["lat"], "lng": row["lng"], "accuracy": row["accuracy"],
                "speed": row["speed"], "timestamp": row["timestamp"],
                "batteryPercent": row["battery_percent"],
            } if row["lat"] is not None else None,
        }
    })
    return True


def _get_active_sos(handler: Any, query: dict[str, list[str]]) -> bool:
    role = _require_control_role(handler, {"supervisor"})
    if not role:
        return True
    try:
        since = float(query.get("since", ["0"])[0] or 0)
        if since > 10_000_000_000:
            since /= 1000
        if not math.isfinite(since) or since < 0:
            raise ValueError
    except (TypeError, ValueError):
        _send(handler, 400, {"error": "Invalid SOS cursor."})
        return True
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            """SELECT a.id, a.service_number, o.full_name, o.rank, o.division, o.station,
                      a.shift_id, a.lat, a.lng, a.accuracy, a.created_at, a.created_epoch
               FROM sos_alerts a JOIN official_access o ON o.service_key=a.service_key
               WHERE a.status='OPEN' AND a.created_epoch>=? AND a.created_epoch>?
               ORDER BY a.created_epoch ASC LIMIT 100""",
            (time.time() - LOCATION_RETENTION_SECONDS, since),
        ).fetchall()
        for row in rows:
            _record_location_view(connection, role[0], row["service_number"], "SOS", row["id"])
        connection.commit()
    finally:
        connection.close()
    cursor = max((row["created_epoch"] for row in rows), default=since) * 1000
    _send(handler, 200, {"cursor": cursor, "alerts": [{
        "id": row["id"], "serviceNumber": row["service_number"], "fullName": row["full_name"],
        "rank": row["rank"], "division": row["division"], "station": row["station"],
        "shiftId": row["shift_id"], "lat": row["lat"], "lng": row["lng"],
        "accuracy": row["accuracy"], "createdAt": row["created_at"],
    } for row in rows]})
    return True


def handle_get(handler: Any, path: str) -> bool:
    if not path.startswith(("/api/tracking/", "/api/shift/", "/api/officers/",
                            "/api/officer/", "/api/sos/", "/api/admin/officers",
                            "/api/admin/geofences")):
        return False
    if not _require_secure_request(handler):
        return True
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    if path == "/api/tracking/role":
        return _role_response(handler)
    if path == "/api/shift/current":
        return _get_current_shift(handler)
    if path == "/api/admin/officers":
        return _get_officers(handler, query)
    if path == "/api/officers/on-duty":
        return _get_on_duty(handler, query)
    if path.startswith("/api/officer/") and path.endswith("/location"):
        return _get_officer_location(handler, path, query)
    if path == "/api/sos/active":
        return _get_active_sos(handler, query)
    if path == "/api/admin/geofences":
        role = _require_control_role(handler, {"admin"})
        if not role:
            return True
        connection = _connect()
        try:
            rows = connection.execute(
                """SELECT division, station, center_lat, center_lng, radius_meters,
                          updated_by, updated_at FROM duty_area_geofences
                   ORDER BY division, station"""
            ).fetchall()
        finally:
            connection.close()
        _send(handler, 200, {"geofences": [
            {"division": row["division"], "station": row["station"],
             "lat": row["center_lat"], "lng": row["center_lng"],
             "radiusMeters": row["radius_meters"], "updatedBy": row["updated_by"],
             "updatedAt": row["updated_at"]}
            for row in rows
        ]})
        return True
    _send(handler, 404, {"error": "Unknown officer tracking route."})
    return True


def handle_post(handler: Any, path: str, payload: dict[str, Any]) -> bool:
    if path == "/api/auth/login" and ("pin" not in payload or payload.get("officialType")):
        return False
    if path in {"/api/auth/login", "/api/auth/change-pin"}:
        if not _require_secure_request(handler):
            return True
        if path == "/api/auth/login":
            return _handle_officer_login(handler, payload)
        return _handle_change_pin(handler, payload)
    if not path.startswith((
        "/api/admin/", "/api/shift/", "/api/location", "/api/sos",
    )):
        return False
    if not _require_secure_request(handler):
        return True
    if path == "/api/admin/add-officer":
        return _handle_add_officer(handler, payload)
    if path == "/api/admin/bulk-add-officers":
        return _handle_bulk_add(handler, payload)
    if path in {
        "/api/admin/suspend-officer", "/api/admin/deactivate-officer",
        "/api/admin/transfer-officer", "/api/admin/reset-pin",
    }:
        return _admin_officer_action(handler, path, payload)
    if path == "/api/admin/geofences":
        return _handle_geofence(handler, payload)
    if path == "/api/shift/book-on":
        return _handle_book_on(handler, payload)
    if path == "/api/shift/book-off":
        return _handle_book_off(handler, payload)
    if path == "/api/location":
        return _handle_location(handler, payload)
    if path == "/api/sos":
        return _handle_sos(handler, payload)
    if path.startswith("/api/sos/") and path.endswith("/dismiss"):
        return _handle_sos_dismiss(handler, path)
    _send(handler, 404, {"error": "Unknown officer tracking route."})
    return True
