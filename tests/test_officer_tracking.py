import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import bcrypt
import early_warning_service as service
import officer_tracking as tracking


class FakeHandler:
    def __init__(self, path="/", headers=None):
        self.path = path
        self.headers = {"Host": "127.0.0.1:8765", **(headers or {})}
        self.client_address = ("127.0.0.1", 12345)
        self.status = None
        self.payload = None

    def _json(self, status, payload):
        self.status = status
        self.payload = payload


class OfficerTrackingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db_path = Path(self.directory.name) / "existing-app.sqlite3"
        self.db_patch = patch.object(service, "DB_PATH", self.db_path)
        self.db_patch.start()
        self.env_patch = patch.dict(os.environ, {
            "NSP_TRACKING_JWT_SECRET": "test-key-" * 8,
            "NSP_TRACKING_ADMIN_SERVICE_NUMBERS": "MZ-123",
            "NSP_TRACKING_SUPERVISOR_SERVICE_NUMBERS": "MZ-123",
            "NSP_TRACKING_TRUST_PROXY_TLS": "false",
        })
        self.env_patch.start()
        service.AUTH_SESSIONS.clear()
        service.initialise_database()
        service.AUTH_SESSIONS["control-token"] = {
            "service": "MZ-123", "type": "Military intelligence",
            "expires": time.time() + 3600,
        }
        self.admin_headers = {
            "Authorization": "Bearer control-token",
            "X-NSP-Official": "MZ-123",
            "X-NSP-Official-Type": "Military intelligence",
        }

    def tearDown(self):
        service.AUTH_SESSIONS.clear()
        self.env_patch.stop()
        self.db_patch.stop()
        self.directory.cleanup()

    def post(self, path, payload, headers=None):
        handler = FakeHandler(path, headers)
        handled = tracking.handle_post(handler, path, payload)
        self.assertTrue(handled)
        return handler

    def get(self, path, headers=None):
        handler = FakeHandler(path, headers)
        handled = tracking.handle_get(handler, path.split("?", 1)[0])
        self.assertTrue(handled)
        return handler

    def add_officer(self, service_number="AP/NPF/12345", pin="1234"):
        return self.post("/api/admin/add-officer", {
            "fullName": "Musa Ibrahim", "serviceNumber": service_number,
            "rank": "Sergeant", "division": "Lagos", "station": "Ikeja",
            "workPhone": "", "tempPin": pin,
        }, self.admin_headers)

    def officer_login(self, service_number="AP/NPF/12345", pin="1234"):
        return self.post("/api/auth/login", {"serviceNumber": service_number, "pin": pin})

    def test_existing_database_migration_adds_tracking_tables_and_audit_columns(self):
        connection = sqlite3.connect(self.db_path)
        try:
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertTrue({"shifts", "locations", "sos_alerts", "duty_area_geofences",
                             "audit_log", "official_access"}.issubset(tables))
            self.assertNotIn("officers", tables)
            account_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(official_access)")
            }
            self.assertTrue({
                "rank", "division", "station", "work_phone", "tracking_pin_hash",
                "tracking_status", "tracking_force_pin_change",
            }.issubset(account_columns))
            audit_columns = {row[1] for row in connection.execute("PRAGMA table_info(audit_log)")}
            self.assertTrue({"who_viewed", "whose_location", "viewed_at", "incident_number"}.issubset(audit_columns))
        finally:
            connection.close()

    def test_admin_add_hashes_pin_and_duplicates_are_rejected(self):
        added = self.add_officer()
        self.assertEqual(added.status, 201)
        duplicate = self.add_officer()
        self.assertEqual(duplicate.status, 409)

        connection = sqlite3.connect(self.db_path)
        try:
            row = connection.execute(
                """SELECT tracking_pin_hash, tracking_status,
                          tracking_force_pin_change, status
                   FROM official_access WHERE service_key=?""",
                ("ap/npf/12345",),
            ).fetchone()
            self.assertTrue(bcrypt.checkpw(b"1234", row[0].encode("ascii")))
            self.assertEqual(row[1:], ("PENDING_FIRST_LOGIN", 1, "approved"))
        finally:
            connection.close()

    def test_existing_police_account_is_extended_not_duplicated(self):
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                """INSERT INTO official_access
                   (service_key, service_number, full_name, official_type, agency_unit,
                    passcode_salt, passcode_hash, photo_data, fingerprint_enrolled,
                    status, requested_epoch)
                   VALUES ('ap/npf/54321', 'AP/NPF/54321', 'Officer Existing',
                           'Police officer', 'Lagos', 'salt', 'hash', '', 1,
                           'approved', ?)""",
                (time.time(),),
            )
            connection.commit()
        finally:
            connection.close()

        result = self.add_officer(service_number="AP/NPF/54321")
        self.assertEqual(result.status, 201)
        connection = sqlite3.connect(self.db_path)
        try:
            rows = connection.execute(
                """SELECT service_number, tracking_status, tracking_pin_hash
                   FROM official_access WHERE service_key='ap/npf/54321'"""
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][:2], ("AP/NPF/54321", "PENDING_FIRST_LOGIN"))
            self.assertTrue(bcrypt.checkpw(b"1234", rows[0][2].encode("ascii")))
        finally:
            connection.close()

    def test_bulk_add_skips_duplicate_and_invalid_records(self):
        self.add_officer()
        result = self.post("/api/admin/bulk-add-officers", {
            "officers": [
                {"full_name":"Duplicate", "service_number":"AP/NPF/12345", "rank":"Sergeant",
                 "division":"Lagos", "station":"Ikeja", "temp_pin":"1234"},
                {"full_name":"Adaeze Okafor", "service_number":"AP/NPF/12346", "rank":"Constable",
                 "division":"Lagos", "station":"Surulere", "temp_pin":"4567"},
                {"full_name":"Invalid", "service_number":"AP/NPF/12347", "rank":"Chief",
                 "division":"Lagos", "station":"Ikeja", "temp_pin":"1234"},
            ]
        }, self.admin_headers)
        self.assertEqual(result.status, 200)
        self.assertEqual((result.payload["added"], result.payload["skipped"]), (1, 2))
        self.assertEqual(len(result.payload["errors"]), 2)

    def test_consent_pin_change_book_off_and_inactive_location_rejection(self):
        self.add_officer()
        login = self.officer_login()
        self.assertEqual(login.status, 200)
        self.assertTrue(login.payload["mustChangePin"])
        token = login.payload["token"]
        officer_headers = {"Authorization": f"Bearer {token}"}

        changed = self.post("/api/auth/change-pin", {"newPin": "5678"}, officer_headers)
        self.assertEqual(changed.status, 200)
        self.assertFalse(changed.payload["mustChangePin"])
        officer_headers = {"Authorization": f"Bearer {changed.payload['token']}"}

        denied = self.post("/api/shift/book-on", {"consent": False}, officer_headers)
        self.assertEqual(denied.status, 400)
        booked = self.post("/api/shift/book-on", {"consent": True, "deviceInfo": "test phone"}, officer_headers)
        self.assertEqual(booked.status, 201)
        location = self.post("/api/location", {
            "shiftId": booked.payload["shiftId"], "lat": 6.5244, "lng": 3.3792,
            "accuracy": 18, "speed": 0.4, "timestamp": time.time() * 1000,
            "batteryPercent": 72,
        }, officer_headers)
        self.assertEqual(location.status, 201)

        ended = self.post("/api/shift/book-off", {"shiftId": booked.payload["shiftId"]}, officer_headers)
        self.assertEqual(ended.status, 200)
        rejected = self.post("/api/location", {
            "shiftId": booked.payload["shiftId"], "lat": 6.5244, "lng": 3.3792,
            "accuracy": 18, "timestamp": time.time() * 1000,
        }, officer_headers)
        self.assertEqual(rejected.status, 403)

    def test_suspension_ends_active_shift_and_prevents_next_login(self):
        self.add_officer()
        login = self.officer_login()
        changed = self.post("/api/auth/change-pin", {"newPin": "5678"}, {
            "Authorization": f"Bearer {login.payload['token']}"
        })
        headers = {"Authorization": f"Bearer {changed.payload['token']}"}
        booked = self.post("/api/shift/book-on", {"consent": True}, headers)
        self.assertEqual(booked.status, 201)

        suspended = self.post("/api/admin/suspend-officer", {
            "serviceNumber": "AP/NPF/12345",
        }, self.admin_headers)
        self.assertEqual(suspended.status, 200)
        failed_login = self.officer_login(pin="5678")
        self.assertEqual(failed_login.status, 401)

        connection = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(connection.execute(
                "SELECT status FROM shifts WHERE shift_id=?", (booked.payload["shiftId"],)
            ).fetchone()[0], "ENDED")
            self.assertEqual(connection.execute(
                """SELECT tracking_status FROM official_access
                   WHERE service_key='ap/npf/12345'"""
            ).fetchone()[0], "SUSPENDED")
        finally:
            connection.close()

    def test_supervisor_location_views_are_audited_and_audit_is_append_only(self):
        self.add_officer()
        login = self.officer_login()
        changed = self.post("/api/auth/change-pin", {"newPin":"5678"}, {
            "Authorization": f"Bearer {login.payload['token']}"
        })
        booked = self.post("/api/shift/book-on", {"consent":True}, {
            "Authorization": f"Bearer {changed.payload['token']}"
        })
        self.post("/api/location", {
            "shiftId":booked.payload["shiftId"], "lat":6.5, "lng":3.4,
            "accuracy":25, "timestamp":time.time() * 1000,
        }, {"Authorization":f"Bearer {changed.payload['token']}"})

        query = "/api/officers/on-duty?reason=Dispatch&incident_number=DISPATCH-42"
        listed = self.get(query, self.admin_headers)
        self.assertEqual(listed.status, 200)
        self.assertEqual(len(listed.payload["officers"]), 1)
        self.assertEqual(listed.payload["officers"][0]["serviceNumber"], "AP/NPF/12345")

        detail = self.get(
            "/api/officer/AP%2FNPF%2F12345/location?reason=Welfare%20Check&incident_number=WC-7",
            self.admin_headers,
        )
        self.assertEqual(detail.status, 200)
        self.assertEqual(detail.payload["officer"]["location"]["lat"], 6.5)

        connection = sqlite3.connect(self.db_path)
        try:
            audits = connection.execute(
                """SELECT who_viewed, whose_location, reason, incident_number
                   FROM audit_log WHERE action='OFFICER LOCATION VIEWED' ORDER BY id"""
            ).fetchall()
            self.assertEqual(audits, [
                ("MZ-123", "AP/NPF/12345", "Dispatch", "DISPATCH-42"),
                ("MZ-123", "AP/NPF/12345", "Welfare Check", "WC-7"),
            ])
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM audit_log WHERE action='OFFICER LOCATION VIEWED'")
        finally:
            connection.close()

    def test_retention_removes_old_coordinates_but_not_audit_rows(self):
        self.add_officer()
        login = self.officer_login()
        changed = self.post("/api/auth/change-pin", {"newPin":"5678"}, {
            "Authorization": f"Bearer {login.payload['token']}"
        })
        booked = self.post("/api/shift/book-on", {"consent":True}, {
            "Authorization":f"Bearer {changed.payload['token']}"
        })
        old_epoch = time.time() - tracking.LOCATION_RETENTION_SECONDS - 1
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                """INSERT INTO locations
                   (shift_id, lat, lng, accuracy, timestamp, sample_epoch, received_epoch)
                   VALUES (?, 6.5, 3.4, 20, ?, ?, ?)""",
                (booked.payload["shiftId"], "2020-01-01T00:00:00Z", old_epoch, old_epoch),
            )
            connection.execute(
                """INSERT INTO sos_alerts
                   (id, shift_id, service_key, service_number, lat, lng, accuracy,
                    created_at, created_epoch, status)
                   VALUES ('SOS-OLD', ?, 'ap/npf/12345', 'AP/NPF/12345',
                           6.5, 3.4, 20, ?, ?, 'DISMISSED')""",
                (booked.payload["shiftId"], "2020-01-01T00:00:00Z", old_epoch),
            )
            connection.commit()
        finally:
            connection.close()

        tracking.cleanup_expired_location_data()
        connection = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sos_alerts").fetchone()[0], 0)
            self.assertGreater(connection.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], 0)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
