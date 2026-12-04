"use strict";

(() => {
  const app = document.getElementById("tracking-app");
  const CONSENT_TEXT = "Your location will be shared with Control Room ONLY while you are Booked On, for dispatch + officer safety. Data kept 30 days, then deleted. You can stop anytime.";
  const DIVISIONS = [
    "Abia", "Adamawa", "Akwa Ibom", "Anambra", "Bauchi", "Bayelsa", "Benue", "Borno",
    "Cross River", "Delta", "Ebonyi", "Edo", "Ekiti", "Enugu", "Gombe", "Imo", "Jigawa",
    "Kaduna", "Kano", "Katsina", "Kebbi", "Kogi", "Kwara", "Lagos", "Nasarawa", "Niger",
    "Ogun", "Ondo", "Osun", "Oyo", "Plateau", "Rivers", "Sokoto", "Taraba", "Yobe",
    "Zamfara", "Abuja FCT", "Other / enter below"
  ];
  const STATIONS = [
    "Ikeja", "Surulere", "Wuse", "Kano Municipal", "Port Harcourt", "Kaduna Central",
    "Other / enter below"
  ];
  const RANKS = ["Constable", "Corporal", "Sergeant", "Inspector", "ASP", "DSP", "SP", "CSP", "ACP", "DCP", "CP"];
  const REASONS = ["Dispatch", "SOS", "Welfare Check", "Routine"];
  const STATE = {
    officer: null,
    shift: null,
    watcherId: null,
    latestPosition: null,
    batteryPercent: null,
    controlSession: null,
    controlRole: null,
    controlRoles: [],
    officers: [],
    geofences: [],
    alerts: new Map(),
    sosCursor: 0,
    selectedService: "",
    audioEnabled: false,
    audioContext: null,
    loading: false
  };
  let queueTimer = null;
  let dashboardTimer = null;

  const esc = value => String(value ?? "").replace(/[&<>"']/g, char => ({
    "&":"&amp;", "<":"&lt;", ">":"&gt;", "\"":"&quot;", "'":"&#39;"
  }[char]));
  const isoNow = () => new Date().toISOString();
  const officerStoreKey = () => `nsp-officer-session:${STATE.officer?.serviceNumber || "unknown"}`;
  const queueKey = () => `nsp-location-queue:${STATE.officer?.serviceNumber || "unknown"}`;
  const lastPointKey = () => `nsp-last-location:${STATE.officer?.serviceNumber || "unknown"}`;
  const bookOffKey = () => `nsp-book-off-pending:${STATE.officer?.serviceNumber || "unknown"}`;

  function readStoredSession(key) {
    try {
      const session = JSON.parse(sessionStorage.getItem(key) || "null");
      if (session?.expiresAt && session.expiresAt <= Date.now()) {
        sessionStorage.removeItem(key);
        return null;
      }
      return session;
    } catch (error) {
      console.error("Could not read the tracking session:", error);
      sessionStorage.removeItem(key);
      return null;
    }
  }

  function writeQueue(items) {
    try {
      localStorage.setItem(queueKey(), JSON.stringify(items));
      return true;
    } catch (error) {
      setMessage(`Offline location queue could not be saved: ${error.message}. Keep the app online.`, "error");
      return false;
    }
  }

  function readQueue() {
    try {
      const items = JSON.parse(localStorage.getItem(queueKey()) || "[]");
      return Array.isArray(items) ? items : [];
    } catch (error) {
      console.error("Could not read the offline location queue:", error);
      localStorage.removeItem(queueKey());
      return [];
    }
  }

  function setMessage(message, kind = "") {
    const node = document.getElementById("tracking-message");
    if (!node) return;
    node.className = `message ${kind}`;
    node.textContent = message;
  }

  function api(path, body, session = "officer", method = "POST") {
    const headers = {};
    let activeSession;
    if (session === "officer") activeSession = STATE.officer;
    if (session === "control") activeSession = STATE.controlSession;
    if (activeSession?.token) headers.Authorization = `Bearer ${activeSession.token}`;
    if (session === "control" && activeSession) {
      headers["X-NSP-Official"] = activeSession.serviceNumber;
      headers["X-NSP-Official-Type"] = activeSession.officialType;
    }
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store"
    }).then(async response => {
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
      return result;
    });
  }

  function renderLogin(error = "") {
    stopGps();
    app.innerHTML = `
      <section class="panel">
        <div class="panel-head"><h1>Officer shift tracker</h1><p class="muted">Work phones only · no self-registration</p></div>
        <form id="officer-login" class="panel-body">
          <div class="grid">
            <div class="field full"><label for="login-service">Service Number</label><input id="login-service" name="serviceNumber" autocomplete="username" required placeholder="AP/NPF/12345"></div>
            <div class="field full"><label for="login-pin">PIN</label><input id="login-pin" name="pin" type="password" inputmode="numeric" pattern="[0-9]{4,6}" minlength="4" maxlength="6" autocomplete="current-password" required></div>
          </div>
          <p id="tracking-message" class="message ${error ? "error" : ""}" role="status">${esc(error)}</p>
          <div class="actions"><button class="btn-primary big-button" type="submit">Sign in</button></div>
          <p class="muted">Accounts are created by an authorised admin. Location is off until you consent when booking on.</p>
        </form>
      </section>
      <p class="notice warning">For safety, sign in only on an issued work phone. Keep this page open and visible during duty; Android may pause GPS in the background.</p>
      <p><a href="/">Return to ROUGE</a></p>`;
    document.getElementById("officer-login").addEventListener("submit", async event => {
      event.preventDefault();
      const serviceNumber = document.getElementById("login-service").value.trim();
      const pin = document.getElementById("login-pin").value;
      try {
        const result = await fetch("/api/auth/login", {
          method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify({serviceNumber, pin}), cache:"no-store"
        }).then(async response => {
          const value = await response.json().catch(() => ({}));
          if (!response.ok) throw new Error(value.error || `Sign in failed (${response.status}).`);
          return value;
        });
        STATE.officer = {
          token:result.token, serviceNumber:result.serviceNumber,
          expiresAt:Date.now() + result.expiresIn * 1000
        };
        sessionStorage.setItem(officerStoreKey(), JSON.stringify(STATE.officer));
        if (result.mustChangePin) return renderPinChange();
        await loadCurrentShift();
      } catch (error) {
        setMessage(error.message, "error");
      }
    });
  }

  function renderPinChange() {
    stopGps();
    app.innerHTML = `
      <section class="panel">
        <div class="panel-head"><h1>Change temporary PIN</h1><p class="muted">A new PIN is required before booking on.</p></div>
        <form id="pin-change" class="panel-body">
          <div class="grid">
            <div class="field"><label for="new-pin">New PIN · 4–6 digits</label><input id="new-pin" type="password" inputmode="numeric" pattern="[0-9]{4,6}" minlength="4" maxlength="6" autocomplete="new-password" required></div>
            <div class="field"><label for="confirm-pin">Confirm new PIN</label><input id="confirm-pin" type="password" inputmode="numeric" pattern="[0-9]{4,6}" minlength="4" maxlength="6" autocomplete="new-password" required></div>
          </div>
          <p id="tracking-message" class="message" role="status"></p>
          <div class="actions"><button class="btn-primary big-button" type="submit">Change PIN</button></div>
        </form>
      </section>`;
    document.getElementById("pin-change").addEventListener("submit", async event => {
      event.preventDefault();
      const newPin = document.getElementById("new-pin").value;
      if (newPin !== document.getElementById("confirm-pin").value) {
        return setMessage("The PIN entries do not match.", "error");
      }
      try {
        const result = await api("/api/auth/change-pin", {newPin});
        STATE.officer = {
          token:result.token, serviceNumber:result.serviceNumber,
          expiresAt:Date.now() + result.expiresIn * 1000
        };
        sessionStorage.setItem(officerStoreKey(), JSON.stringify(STATE.officer));
        await loadCurrentShift();
      } catch (error) {
        setMessage(error.message, "error");
      }
    });
  }

  async function loadCurrentShift() {
    try {
      const result = await api("/api/shift/current", undefined, "officer", "GET");
      STATE.shift = result.shift;
      STATE.controlRoomSms = result.controlRoomSms || "";
      if (STATE.shift) {
        renderOfficer();
        if (localStorage.getItem(bookOffKey())) {
          await retryPendingBookOff();
        } else {
          startGps();
          startQueueRetry();
        }
      } else {
        localStorage.removeItem(queueKey());
        localStorage.removeItem(lastPointKey());
        localStorage.removeItem(bookOffKey());
        renderOfficer();
      }
    } catch (error) {
      sessionStorage.removeItem(officerStoreKey());
      STATE.officer = null;
      renderLogin(error.message);
    }
  }

  function renderOfficer() {
    const active = Boolean(STATE.shift);
    const location = STATE.latestPosition;
    app.innerHTML = `
      <div class="row"><div><div class="muted">Signed in as</div><strong>${esc(STATE.officer.serviceNumber)}</strong></div>
        <button id="officer-signout" class="btn-secondary btn-small">Sign out</button></div>
      <div id="tracking-message" class="message ${active ? "success" : ""}" role="status">${active ? "BOOKED ON — Sharing only while this shift is active." : "BOOKED OFF — Not sharing location."}</div>
      ${active ? `
        <section class="panel">
          <div class="panel-head"><h2>Shift location sharing</h2><p class="muted">Booked on ${esc(new Date(STATE.shift.bookedOnAt).toLocaleString())}</p></div>
          <div class="panel-body">
            <p class="coords" id="location-readout">${location ? `${location.lat.toFixed(5)}, ${location.lng.toFixed(5)} · ±${Math.round(location.accuracy)}m` : "Waiting for a GPS fix…"}</p>
            <p id="battery-readout" class="muted">Battery: ${STATE.batteryPercent === null ? "not available" : `${STATE.batteryPercent}%`}</p>
            <p class="muted">Updates are sent only when accuracy is 200m or better, at most every 30 seconds or after moving over 50m. Queue: ${readQueue().length} pending.</p>
            <div class="actions">
              <button id="stop-sharing" class="btn-danger big-button">STOP SHARING IMMEDIATELY · BOOK OFF</button>
              <button id="sos-button" class="btn-danger big-button">SOS — OFFICER NEEDS ASSISTANCE</button>
            </div>
          </div>
        </section>
      ` : `
        <section class="panel">
          <div class="panel-head"><h2>Book on for a shift</h2></div>
          <div class="panel-body">
            <p class="notice">${esc(CONSENT_TEXT)}</p>
            <label class="consent-box"><input id="shift-consent" type="checkbox"><span>I understand and consent for this shift.</span></label>
            <button id="book-on" class="btn-primary big-button" disabled>BOOK ON</button>
            <p class="muted">Your location is not requested or collected before consent and Book On.</p>
          </div>
        </section>
      `}
      ${!active ? `<button id="sos-button" class="btn-danger big-button" disabled>SOS — available while Booked On</button><p class="muted">SOS shares location only during an active, consented shift.</p>` : ""}
      <p class="notice warning">Keep this page open and visible. A mobile browser may suspend GPS when backgrounded or the phone is locked.</p>
      <p><a href="/">Return to ROUGE</a></p>`;
    document.getElementById("officer-signout").addEventListener("click", officerSignOut);
    if (active) {
      document.getElementById("stop-sharing").addEventListener("click", bookOff);
      document.getElementById("sos-button").addEventListener("click", sendSos);
      updateBattery();
    } else {
      const checkbox = document.getElementById("shift-consent");
      const button = document.getElementById("book-on");
      checkbox.addEventListener("change", () => { button.disabled = !checkbox.checked; });
      button.addEventListener("click", bookOn);
    }
  }

  async function bookOn() {
    if (!window.isSecureContext || !navigator.geolocation) {
      setMessage("Secure-context geolocation is unavailable. Open this PWA over HTTPS or localhost on the issued work phone.", "error");
      return;
    }
    const checkbox = document.getElementById("shift-consent");
    if (!checkbox?.checked) return setMessage("Confirm consent before booking on.", "error");
    const button = document.getElementById("book-on");
    button.disabled = true;
    try {
      const result = await api("/api/shift/book-on", {
        consent:true,
        deviceInfo:navigator.userAgent.slice(0, 280)
      });
      STATE.shift = {shiftId:result.shiftId, status:result.status, bookedOnAt:result.bookedOnAt};
      STATE.latestPosition = null;
      localStorage.removeItem(queueKey());
      localStorage.removeItem(lastPointKey());
      localStorage.removeItem(bookOffKey());
      renderOfficer();
      startGps();
      startQueueRetry();
    } catch (error) {
      setMessage(error.message, "error");
      button.disabled = false;
    }
  }

  function stopGps() {
    if (STATE.watcherId !== null && navigator.geolocation) {
      navigator.geolocation.clearWatch(STATE.watcherId);
      STATE.watcherId = null;
    }
    if (queueTimer) {
      clearInterval(queueTimer);
      queueTimer = null;
    }
  }

  function startGps() {
    if (!STATE.shift || STATE.watcherId !== null) return;
    if (!window.isSecureContext || !navigator.geolocation) {
      setMessage("Location sharing needs a secure HTTPS/localhost page and browser geolocation.", "error");
      return;
    }
    STATE.watcherId = navigator.geolocation.watchPosition(
      onPosition,
      error => {
        const reason = error.code === 1 ? "Location permission was denied." :
          error.code === 2 ? "The phone could not determine a location." :
          "Location request timed out.";
        if (error.code === 1) {
          setMessage(`${reason} Ending this shift so the server does not keep it Booked On without location access.`, "error");
          bookOff().then(() => setMessage(`${reason} Shift ended; no location is being shared.`, "warning"));
        } else {
          setMessage(`${reason} No fix was sent; the phone will keep trying.`, "warning");
        }
      },
      {enableHighAccuracy:true, maximumAge:10000, timeout:15000}
    );
    startQueueRetry();
  }

  function onPosition(position) {
    const coords = position.coords;
    const point = {
      lat:coords.latitude, lng:coords.longitude, accuracy:coords.accuracy,
      speed:coords.speed, timestamp:position.timestamp || Date.now(),
      batteryPercent:STATE.batteryPercent
    };
    STATE.latestPosition = point;
    const readout = document.getElementById("location-readout");
    if (readout) readout.textContent = `${point.lat.toFixed(5)}, ${point.lng.toFixed(5)} · ±${Math.round(point.accuracy)}m`;
    if (point.accuracy > 200) {
      setMessage(`GPS accuracy is ±${Math.round(point.accuracy)}m. This fix was not sent; waiting for a more accurate reading.`, "warning");
      return;
    }
    const queue = readQueue().filter(item => item.shiftId === STATE.shift.shiftId);
    const previous = queue.length ? queue[queue.length - 1] : readLastPoint();
    const moved = previous
      ? distanceMeters(previous.lat, previous.lng, point.lat, point.lng)
      : Number.POSITIVE_INFINITY;
    const elapsed = previous ? point.timestamp - previous.timestamp : Number.POSITIVE_INFINITY;
    if (moved > 50 || elapsed >= 30000 || !previous) {
      if (queue.length >= 3000) {
        setMessage("Offline location queue is full. Reconnect and sync before continuing.", "error");
        return;
      }
      queue.push({...point, shiftId:STATE.shift.shiftId});
      if (!writeQueue(queue)) return;
      flushQueue();
    }
  }

  function readLastPoint() {
    try { return JSON.parse(localStorage.getItem(lastPointKey()) || "null"); }
    catch (error) {
      console.error("Could not read the last sent location:", error);
      localStorage.removeItem(lastPointKey());
      return null;
    }
  }

  function distanceMeters(lat1, lng1, lat2, lng2) {
    const radians = value => value * Math.PI / 180;
    const dLat = radians(lat2 - lat1);
    const dLng = radians(lng2 - lng1);
    const a = Math.sin(dLat / 2) ** 2
      + Math.cos(radians(lat1)) * Math.cos(radians(lat2)) * Math.sin(dLng / 2) ** 2;
    return 6371000 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  async function flushQueue() {
    if (STATE.loading || !STATE.shift || !navigator.onLine || localStorage.getItem(bookOffKey())) return;
    STATE.loading = true;
    try {
      let queue = readQueue();
      while (queue.length && STATE.shift && navigator.onLine) {
        const point = queue[0];
        if (point.shiftId !== STATE.shift.shiftId) {
          queue.shift();
          writeQueue(queue);
          continue;
        }
        try {
          await api("/api/location", {
            shiftId:point.shiftId, lat:point.lat, lng:point.lng,
            accuracy:point.accuracy, speed:point.speed,
            timestamp:point.timestamp, batteryPercent:point.batteryPercent
          });
          queue.shift();
          localStorage.setItem(lastPointKey(), JSON.stringify(point));
          writeQueue(queue);
        } catch (error) {
          if (/active shift/i.test(error.message)) {
            stopGps();
            STATE.shift = null;
            localStorage.removeItem(queueKey());
            renderOfficer();
            setMessage("The server ended this shift; location sharing is stopped.", "warning");
            break;
          }
          setMessage(`Location is queued until the connection returns: ${error.message}`, "warning");
          break;
        }
      }
      const status = document.getElementById("tracking-message");
      if (status && STATE.shift && !queue.length && navigator.onLine) {
        status.className = "message success";
        status.textContent = "BOOKED ON — Sharing only while this shift is active.";
      }
    } finally {
      STATE.loading = false;
    }
  }

  function startQueueRetry() {
    if (queueTimer) clearInterval(queueTimer);
    queueTimer = setInterval(async () => {
      if (localStorage.getItem(bookOffKey())) {
        await retryPendingBookOff();
      } else {
        await flushQueue();
      }
    }, 15000);
  }

  async function bookOff() {
    const shiftId = STATE.shift?.shiftId;
    stopGps();
    localStorage.removeItem(queueKey());
    if (shiftId) localStorage.setItem(bookOffKey(), shiftId);
    STATE.shift = null;
    renderOfficer();
    if (!navigator.onLine) {
      setMessage("GPS stopped on this phone. Book Off is pending until the network returns; no queued locations will be sent.", "warning");
      startQueueRetry();
      return;
    }
    await retryPendingBookOff();
  }

  async function retryPendingBookOff() {
    const shiftId = localStorage.getItem(bookOffKey());
    if (!shiftId) return;
    stopGps();
    localStorage.removeItem(queueKey());
    try {
      await api("/api/shift/book-off", {shiftId});
      localStorage.removeItem(bookOffKey());
      localStorage.removeItem(lastPointKey());
      STATE.shift = null;
      renderOfficer();
      setMessage("BOOKED OFF — Not sharing. The server ended the shift.", "success");
    } catch (error) {
      setMessage(`GPS is stopped locally, but server Book Off is pending: ${error.message}`, "warning");
      startQueueRetry();
    }
  }

  function getCurrentFix() {
    return new Promise((resolve, reject) => {
      if (!navigator.geolocation) return reject(new Error("GPS is unavailable."));
      navigator.geolocation.getCurrentPosition(resolve, reject, {
        enableHighAccuracy:true, maximumAge:10000, timeout:15000
      });
    });
  }

  async function sendSos() {
    if (!STATE.shift) return;
    if (!window.confirm("Send an SOS alert and your current GPS location to Control Room?")) return;
    let sosLocation = null;
    try {
      let position = STATE.latestPosition;
      if (!position || Date.now() - position.timestamp > 60000) {
        const fix = await getCurrentFix();
        position = {
          lat:fix.coords.latitude, lng:fix.coords.longitude,
          accuracy:fix.coords.accuracy
        };
      }
      if (!Number.isFinite(position.accuracy) || position.accuracy > 200) {
        throw new Error("GPS accuracy must be 200m or better before sending SOS.");
      }
      sosLocation = position;
      if (!navigator.onLine) throw new Error("Mobile data is unavailable.");
      const result = await api("/api/sos", {
        shiftId:STATE.shift.shiftId, lat:position.lat, lng:position.lng,
        accuracy:position.accuracy
      });
      setMessage(`SOS sent to Control Room · ${result.alertId}.`, "success");
    } catch (error) {
      if (STATE.controlRoomSms) {
        const point = sosLocation;
        const coordinates = point && Number.isFinite(point.lat) && Number.isFinite(point.lng)
          ? ` Location: https://maps.google.com/?q=${point.lat},${point.lng}`
          : " GPS location is unavailable.";
        const body = encodeURIComponent(`SOS ${STATE.officer.serviceNumber}.${coordinates}`);
        window.location.href = `sms:${STATE.controlRoomSms}?body=${body}`;
        setMessage(`Data SOS failed (${error.message}). Opening SMS to the configured Control Room number.`, "warning");
      } else {
        setMessage(`SOS could not be sent: ${error.message}. No Control Room SMS number is configured.`, "error");
      }
    }
  }

  async function updateBattery() {
    if (typeof navigator.getBattery !== "function") return;
    try {
      const battery = await navigator.getBattery();
      const show = () => {
        STATE.batteryPercent = Math.round(battery.level * 100);
        const node = document.getElementById("battery-readout");
        if (node) {
          node.textContent = `Battery: ${STATE.batteryPercent}%${STATE.batteryPercent < 15 ? " · LOW BATTERY — connect a charger" : ""}`;
          node.className = STATE.batteryPercent < 15 ? "warning" : "muted";
        }
      };
      show();
      battery.addEventListener("levelchange", show);
    } catch (error) {
      console.info("Battery status is unavailable in this browser:", error);
    }
  }

  function officerSignOut() {
    if (STATE.shift) {
      return setMessage("Book Off before signing out so the server can end the active shift.", "warning");
    }
    stopGps();
    if (STATE.officer) {
      localStorage.removeItem(queueKey());
      localStorage.removeItem(lastPointKey());
      localStorage.removeItem(bookOffKey());
      sessionStorage.removeItem(officerStoreKey());
    }
    STATE.officer = null;
    STATE.shift = null;
    renderLogin();
  }

  function selectInput(id, options, value = "") {
    return `<select id="${id}" required>${options.map(option =>
      `<option value="${esc(option)}" ${option === value ? "selected" : ""}>${esc(option)}</option>`
    ).join("")}</select>`;
  }

  function renderControlLogin(error = "") {
    app.innerHTML = `
      <section class="panel"><div class="panel-head"><h1>Control Room access</h1></div>
        <div class="panel-body">
          <p class="notice warning">Use the existing ROUGE official sign-in. Tracking access is granted only to service numbers configured by the system administrator.</p>
          <p id="tracking-message" class="message ${error ? "error" : ""}" role="status">${esc(error)}</p>
          <a class="btn-primary big-button row" href="/">Open the existing ROUGE sign-in</a>
        </div>
      </section>`;
  }

  async function renderControl() {
    const control = readStoredSession("nspOfficerTrackingControl");
    if (!control?.token || !control?.serviceNumber || !control?.officialType) {
      renderControlLogin("Sign in to ROUGE first, then open Officer tracking from the Tools screen.");
      return;
    }
    STATE.controlSession = control;
    try {
      const result = await api("/api/tracking/role", undefined, "control", "GET");
      STATE.controlRole = result.role;
      STATE.controlRoles = result.roles || [result.role];
    } catch (error) {
      renderControlLogin(error.message);
      return;
    }
    renderControlShell();
  }

  function renderControlShell() {
    const canAdmin = STATE.controlRoles.includes("admin");
    const canSupervise = STATE.controlRoles.includes("supervisor");
    app.innerHTML = `
      <div class="row"><div><div class="muted">Control Room · ${esc(STATE.controlRole)}</div><strong>${esc(STATE.controlSession.serviceNumber)}</strong></div>
        <a class="btn-secondary btn-small" href="/">Return to ROUGE</a></div>
      <div class="notice warning">Location access is restricted and audited. Select a reason and incident number before viewing on-duty locations. The map is a local coordinate plot; no third-party tile service receives officer positions.</div>
      <div class="tabs">
        ${canAdmin ? `<button class="tab" data-control-tab="admin" aria-selected="${!canSupervise}">Officer management</button>` : ""}
        ${canSupervise ? `<button class="tab" data-control-tab="control" aria-selected="${canSupervise}">Control Room</button>` : ""}
      </div>
      <div id="control-content"></div>`;
    app.querySelectorAll("[data-control-tab]").forEach(button => button.addEventListener("click", () => {
      app.querySelectorAll("[data-control-tab]").forEach(tab => tab.setAttribute("aria-selected", String(tab === button)));
      if (button.dataset.controlTab === "admin") renderAdmin();
      else renderControlRoom();
    }));
    if (canSupervise) renderControlRoom();
    else renderAdmin();
  }

  function parseCsv(text) {
    const rows = [];
    let row = [], cell = "", quoted = false;
    for (let index = 0; index < text.length; index++) {
      const char = text[index];
      if (quoted) {
        if (char === "\"" && text[index + 1] === "\"") { cell += "\""; index++; }
        else if (char === "\"") quoted = false;
        else cell += char;
      } else if (char === "\"") quoted = true;
      else if (char === ",") { row.push(cell.trim()); cell = ""; }
      else if (char === "\n" || char === "\r") {
        if (char === "\r" && text[index + 1] === "\n") index++;
        row.push(cell.trim()); cell = "";
        if (row.some(Boolean)) rows.push(row);
        row = [];
      } else cell += char;
    }
    if (quoted) throw new Error("CSV contains an unclosed quoted field.");
    row.push(cell.trim());
    if (row.some(Boolean)) rows.push(row);
    if (rows.length < 2) throw new Error("CSV must include a header and at least one officer.");
    const headers = rows.shift().map(header => header.toLowerCase().replace(/^\uFEFF/, ""));
    const required = ["full_name", "service_number", "rank", "division", "station", "temp_pin"];
    if (required.some(header => !headers.includes(header))) {
      throw new Error(`CSV headers must include: ${required.join(", ")}.`);
    }
    return rows.map(values => Object.fromEntries(headers.map((header, index) => [header, values[index] || ""])));
  }

  function renderAdmin() {
    const content = document.getElementById("control-content");
    if (!content) return;
    content.innerHTML = `
      <section class="panel"><div class="panel-head"><h1>Officer management</h1><p class="muted">Admin only · service number is unique · PINs are bcrypt-hashed server-side.</p></div>
        <form id="add-officer-form" class="panel-body">
          <div class="grid">
            <div class="field"><label for="officer-name">Full Name</label><input id="officer-name" required maxlength="120"></div>
            <div class="field"><label for="officer-service">Service Number</label><input id="officer-service" required placeholder="AP/NPF/12345"></div>
            <div class="field"><label for="officer-rank">Rank</label>${selectInput("officer-rank", RANKS)}</div>
            <div class="field"><label for="officer-division">Division</label>${selectInput("officer-division", DIVISIONS)}</div>
            <div class="field"><label for="officer-division-other">Other division</label><input id="officer-division-other" maxlength="80"></div>
            <div class="field"><label for="officer-station">Station</label>${selectInput("officer-station", STATIONS)}</div>
            <div class="field"><label for="officer-station-other">Other station</label><input id="officer-station-other" maxlength="100"></div>
            <div class="field"><label for="officer-phone">Work Phone · optional</label><input id="officer-phone" type="tel" maxlength="40"></div>
            <div class="field"><label for="officer-pin">Temporary PIN · 4–6 digits</label><input id="officer-pin" type="password" inputmode="numeric" pattern="[0-9]{4,6}" minlength="4" maxlength="6" required autocomplete="new-password"></div>
          </div>
          <p id="tracking-message" class="message" role="status"></p>
          <div class="actions"><button class="btn-primary" type="submit">Add officer</button></div>
        </form>
      </section>
      <section class="panel"><div class="panel-head"><h2>Bulk upload officers</h2></div><div class="panel-body">
        <p class="muted">CSV headers: full_name,service_number,rank,division,station,temp_pin. Duplicates and invalid rows are skipped and reported.</p>
        <input id="officer-csv" type="file" accept=".csv,text/csv">
        <div class="actions"><button id="upload-csv" class="btn-secondary">Upload CSV</button></div>
        <p id="csv-message" class="message" role="status"></p>
      </div></section>
      <section class="panel"><div class="panel-head"><h2>Station geofences</h2><p class="muted">Only add coordinates verified by your authorised operations team. A geofence is not created by guessing a station location.</p></div>
        <form id="geofence-form" class="panel-body">
          <div class="grid">
            <div class="field"><label for="geofence-division">Division</label>${selectInput("geofence-division", DIVISIONS)}</div>
            <div class="field"><label for="geofence-station">Station</label><input id="geofence-station" required maxlength="100"></div>
            <div class="field"><label for="geofence-lat">Centre latitude</label><input id="geofence-lat" type="number" step="any" min="-90" max="90" required></div>
            <div class="field"><label for="geofence-lng">Centre longitude</label><input id="geofence-lng" type="number" step="any" min="-180" max="180" required></div>
            <div class="field"><label for="geofence-radius">Radius · metres</label><input id="geofence-radius" type="number" min="50" max="50000" required></div>
          </div>
          <div class="actions"><button class="btn-primary">Save geofence</button></div>
        </form>
      </section>
      <section class="panel"><div class="panel-head"><h2>Officer accounts</h2></div><div class="panel-body table-wrap" id="officer-table">Loading officers…</div></section>
      <div id="admin-modal"></div>`;
    bindAdminForms(content);
    loadAdminRecords();
  }

  function formValue(form, id) { return form.querySelector(`#${id}`).value.trim(); }

  function bindAdminForms(content) {
    content.querySelector("#add-officer-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.currentTarget;
      const divisionChoice = formValue(form, "officer-division");
      const stationChoice = formValue(form, "officer-station");
      const division = divisionChoice === "Other / enter below" ? formValue(form, "officer-division-other") : divisionChoice;
      const station = stationChoice === "Other / enter below" ? formValue(form, "officer-station-other") : stationChoice;
      try {
        const result = await api("/api/admin/add-officer", {
          fullName:formValue(form, "officer-name"), serviceNumber:formValue(form, "officer-service"),
          rank:formValue(form, "officer-rank"), division, station,
          workPhone:formValue(form, "officer-phone"), tempPin:formValue(form, "officer-pin")
        }, "control");
        setMessage(`${result.serviceNumber} added as PENDING_FIRST_LOGIN.`, "success");
        form.reset();
        loadAdminRecords();
      } catch (error) { setMessage(error.message, "error"); }
    });
    content.querySelector("#upload-csv").addEventListener("click", async () => {
      const input = content.querySelector("#officer-csv");
      const output = content.querySelector("#csv-message");
      const file = input.files[0];
      if (!file) { output.textContent = "Choose a CSV file first."; output.className = "message error"; return; }
      if (file.size > 1024 * 1024) { output.textContent = "CSV file must be no larger than 1 MB."; output.className = "message error"; return; }
      try {
        const officers = parseCsv(await file.text());
        const result = await api("/api/admin/bulk-add-officers", {officers}, "control");
        output.className = "message success";
        output.textContent = `Added ${result.added}; skipped ${result.skipped}.${result.errors?.length ? ` First issue: row ${result.errors[0].row}: ${result.errors[0].error}` : ""}`;
        input.value = "";
        loadAdminRecords();
      } catch (error) {
        output.className = "message error";
        output.textContent = error.message;
      }
    });
    content.querySelector("#geofence-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.currentTarget;
      const divisionChoice = formValue(form, "geofence-division");
      const division = divisionChoice === "Other / enter below"
        ? prompt("Enter the division name")?.trim() : divisionChoice;
      if (!division) return;
      try {
        await api("/api/admin/geofences", {
          division, station:formValue(form, "geofence-station"),
          lat:Number(formValue(form, "geofence-lat")), lng:Number(formValue(form, "geofence-lng")),
          radiusMeters:Number(formValue(form, "geofence-radius"))
        }, "control");
        form.reset();
        setMessage("Station geofence saved.", "success");
      } catch (error) { setMessage(error.message, "error"); }
    });
    content.addEventListener("click", async event => {
      const button = event.target.closest("[data-officer-action]");
      if (!button) return;
      const serviceNumber = button.dataset.service;
      const action = button.dataset.officerAction;
      try {
        if (action === "suspend" || action === "deactivate") {
          const label = action === "suspend" ? "Suspend this officer and end their active shift?" : "Deactivate this officer and end their active shift?";
          if (!window.confirm(label)) return;
          await api(`/api/admin/${action}-officer`, {serviceNumber}, "control");
        } else {
          openAdminModal(action, serviceNumber);
          return;
        }
        loadAdminRecords();
      } catch (error) { setMessage(error.message, "error"); }
    });
  }

  function openAdminModal(action, serviceNumber) {
    const modal = document.getElementById("admin-modal");
    if (action === "transfer") {
      modal.innerHTML = `<section class="panel"><div class="panel-head"><h2>Transfer ${esc(serviceNumber)}</h2></div><form id="transfer-form" class="panel-body">
        <div class="grid"><div class="field"><label for="transfer-division">Division</label>${selectInput("transfer-division", DIVISIONS)}</div>
        <div class="field"><label for="transfer-division-other">Other division</label><input id="transfer-division-other"></div>
        <div class="field"><label for="transfer-station">Station</label>${selectInput("transfer-station", STATIONS)}</div>
        <div class="field"><label for="transfer-station-other">Other station</label><input id="transfer-station-other"></div></div>
        <div class="actions"><button class="btn-primary">Save transfer</button><button type="button" class="btn-secondary" id="close-admin-modal">Cancel</button></div></form></section>`;
      modal.querySelector("#close-admin-modal").addEventListener("click", () => { modal.innerHTML = ""; });
      modal.querySelector("#transfer-form").addEventListener("submit", async event => {
        event.preventDefault();
        const form = event.currentTarget;
        const div = formValue(form, "transfer-division");
        const st = formValue(form, "transfer-station");
        try {
          await api("/api/admin/transfer-officer", {
            serviceNumber,
            division:div === "Other / enter below" ? formValue(form, "transfer-division-other") : div,
            station:st === "Other / enter below" ? formValue(form, "transfer-station-other") : st
          }, "control");
          modal.innerHTML = "";
          loadAdminRecords();
        } catch (error) { alert(error.message); }
      });
      return;
    }
    modal.innerHTML = `<section class="panel"><div class="panel-head"><h2>Reset PIN · ${esc(serviceNumber)}</h2></div><form id="reset-pin-form" class="panel-body">
      <div class="field"><label for="reset-pin">Temporary PIN · 4–6 digits</label><input id="reset-pin" type="password" inputmode="numeric" pattern="[0-9]{4,6}" minlength="4" maxlength="6" required autocomplete="new-password"></div>
      <div class="actions"><button class="btn-primary">Reset PIN</button><button type="button" class="btn-secondary" id="close-admin-modal">Cancel</button></div></form></section>`;
    modal.querySelector("#close-admin-modal").addEventListener("click", () => { modal.innerHTML = ""; });
    modal.querySelector("#reset-pin-form").addEventListener("submit", async event => {
      event.preventDefault();
      try {
        await api("/api/admin/reset-pin", {serviceNumber, tempPin:formValue(event.currentTarget, "reset-pin")}, "control");
        modal.innerHTML = "";
        loadAdminRecords();
      } catch (error) { alert(error.message); }
    });
  }

  async function loadAdminRecords() {
    const table = document.getElementById("officer-table");
    if (!table) return;
    try {
      const result = await api("/api/admin/officers", undefined, "control", "GET");
      if (!document.getElementById("officer-table")) return;
      table.innerHTML = result.officers.length ? `<table><thead><tr><th>Service No.</th><th>Name / Rank</th><th>Division / Station</th><th>Status</th><th>Actions</th></tr></thead><tbody>${result.officers.map(officer => `
        <tr><td>${esc(officer.serviceNumber)}</td><td>${esc(officer.fullName)}<br>${esc(officer.rank)}</td>
          <td>${esc(officer.division)}<br>${esc(officer.station)}</td>
          <td class="status status-${officer.status.toLowerCase()}">${esc(officer.status)}${officer.forcePinChange ? "<br>PIN change required" : ""}</td>
          <td><div class="row">
            <button class="btn-secondary btn-small" data-officer-action="transfer" data-service="${esc(officer.serviceNumber)}">Transfer</button>
            <button class="btn-secondary btn-small" data-officer-action="reset-pin" data-service="${esc(officer.serviceNumber)}">Reset PIN</button>
            ${officer.status !== "SUSPENDED" && officer.status !== "DEACTIVATED" ? `<button class="btn-danger btn-small" data-officer-action="suspend" data-service="${esc(officer.serviceNumber)}">Suspend</button>` : ""}
            ${officer.status !== "DEACTIVATED" ? `<button class="btn-danger btn-small" data-officer-action="deactivate" data-service="${esc(officer.serviceNumber)}">Deactivate</button>` : ""}
          </div></td></tr>`).join("")}</tbody></table>` : `<p class="muted">No officer accounts have been added.</p>`;
    } catch (error) { table.textContent = error.message; }
  }

  function renderControlRoom() {
    const content = document.getElementById("control-content");
    if (!content) return;
    content.innerHTML = `
      <section class="panel"><div class="panel-head"><h1>On-duty officers</h1><p class="muted">Only ACTIVE Booked On shifts are returned. Each dashboard refresh is audit-logged.</p></div>
        <div class="panel-body">
          <div class="grid">
            <div class="field"><label for="filter-division">Division</label><select id="filter-division"><option value="">All divisions</option></select></div>
            <div class="field"><label for="filter-station">Station</label><select id="filter-station"><option value="">All stations</option></select></div>
            <div class="field"><label for="view-reason">Reason for viewing</label>${selectInput("view-reason", REASONS)}</div>
            <div class="field"><label for="incident-number">Incident Number · required</label><input id="incident-number" required maxlength="50" placeholder="e.g. DISPATCH-2026-001"></div>
          </div>
          <div class="actions"><button id="refresh-duty" class="btn-primary">Refresh on-duty list · log this view</button><button id="enable-sound" class="btn-secondary">Enable SOS sound</button></div>
          <p id="tracking-message" class="message" role="status"></p>
        </div>
      </section>
      <div id="sos-banner"></div>
      <section class="panel"><div class="panel-head"><h2>Local coordinate plot</h2><p class="muted">No external map tiles; configured station geofences only.</p></div><div class="panel-body"><div id="officer-map"></div><div id="officer-detail"></div></div></section>
      <section class="panel"><div class="panel-head"><h2>Booked On officers</h2></div><div class="panel-body table-wrap" id="duty-table"><p class="muted">Enter a reason and incident number, then refresh.</p></div></section>`;
    content.querySelector("#refresh-duty").addEventListener("click", loadOnDuty);
    content.querySelector("#enable-sound").addEventListener("click", enableSound);
    content.querySelector("#incident-number").value = "";
    refreshSos();
    if (dashboardTimer) clearInterval(dashboardTimer);
    dashboardTimer = setInterval(refreshSos, 15000);
  }

  async function loadOnDuty() {
    const reason = document.getElementById("view-reason").value;
    const incident = document.getElementById("incident-number").value.trim();
    if (!incident) return setMessage("An incident number is required and will be included in the audit record.", "error");
    const query = new URLSearchParams({
      reason, incident_number:incident,
      division:document.getElementById("filter-division").value,
      station:document.getElementById("filter-station").value
    });
    try {
      const result = await api(`/api/officers/on-duty?${query}`, undefined, "control", "GET");
      STATE.officers = result.officers;
      STATE.geofences = result.geofences;
      populateFilters();
      renderDutyTable();
      drawMap();
      setMessage(`${result.officers.length} active shift(s). This view was recorded in the append-only audit log.`, "success");
    } catch (error) { setMessage(error.message, "error"); }
  }

  function populateFilters() {
    const division = document.getElementById("filter-division");
    const station = document.getElementById("filter-station");
    if (!division || !station) return;
    const oldDivision = division.value, oldStation = station.value;
    const divisions = [...new Set(STATE.officers.map(item => item.division))].sort();
    const stations = [...new Set(STATE.officers.map(item => item.station))].sort();
    division.innerHTML = `<option value="">All divisions</option>${divisions.map(value => `<option>${esc(value)}</option>`).join("")}`;
    station.innerHTML = `<option value="">All stations</option>${stations.map(value => `<option>${esc(value)}</option>`).join("")}`;
    division.value = divisions.includes(oldDivision) ? oldDivision : "";
    station.value = stations.includes(oldStation) ? oldStation : "";
  }

  function renderDutyTable() {
    const table = document.getElementById("duty-table");
    if (!table) return;
    table.innerHTML = STATE.officers.length ? `<table><thead><tr><th>Service No.</th><th>Officer</th><th>Division / Station</th><th>Status</th><th>Last update</th><th>Battery</th><th>Accuracy</th></tr></thead><tbody>${STATE.officers.map(officer => `
      <tr data-select-officer="${esc(officer.serviceNumber)}" tabindex="0" role="button">
        <td>${esc(officer.serviceNumber)}</td><td>${esc(officer.rank)} ${esc(officer.fullName)}</td>
        <td>${esc(officer.division)} / ${esc(officer.station)}</td><td class="status status-active">BOOKED ON</td>
        <td>${officer.lastUpdate ? esc(new Date(officer.lastUpdate).toLocaleString()) : "No fix yet"}</td>
        <td>${officer.batteryPercent === null ? "—" : `${officer.batteryPercent}%`}</td>
        <td>${officer.accuracy === null ? "—" : `±${Math.round(officer.accuracy)}m`}</td>
      </tr>`).join("")}</tbody></table>` : `<p class="muted">No officers are currently Booked On for this filter.</p>`;
    table.querySelectorAll("[data-select-officer]").forEach(row => {
      const select = () => loadOfficerDetail(row.dataset.selectOfficer);
      row.addEventListener("click", select);
      row.addEventListener("keydown", event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); select(); } });
    });
  }

  async function loadOfficerDetail(serviceNumber) {
    const reason = document.getElementById("view-reason")?.value || "Routine";
    const incident = document.getElementById("incident-number")?.value.trim();
    if (!incident) return setMessage("Enter an incident number before opening an officer location.", "error");
    const query = new URLSearchParams({reason, incident_number:incident});
    try {
      const result = await api(`/api/officer/${encodeURIComponent(serviceNumber)}/location?${query}`, undefined, "control", "GET");
      STATE.selectedService = serviceNumber;
      if (result.officer.location) {
        STATE.mapFocus = {lat:Number(result.officer.location.lat), lng:Number(result.officer.location.lng)};
      }
      document.getElementById("officer-detail").innerHTML = `<div class="notice">
        <strong>${esc(result.officer.rank)} ${esc(result.officer.fullName)} · ${esc(result.officer.serviceNumber)}</strong>
        <p>${esc(result.officer.division)} / ${esc(result.officer.station)} · Status ${esc(result.officer.status)}</p>
        ${result.officer.location ? `<p class="coords">${Number(result.officer.location.lat).toFixed(5)}, ${Number(result.officer.location.lng).toFixed(5)} · ±${Math.round(result.officer.location.accuracy)}m · speed ${result.officer.location.speed === null ? "—" : `${Number(result.officer.location.speed).toFixed(1)} m/s`}</p><p>Last check-in ${esc(new Date(result.officer.location.timestamp).toLocaleString())}</p>` : `<p class="muted">No qualifying GPS update yet.</p>`}
        <p class="muted">This individual location view was added to the append-only audit log.</p></div>`;
      drawMap();
    } catch (error) { setMessage(error.message, "error"); }
  }

  function mapBounds() {
    return STATE.mapFocus
      ? {minLng:STATE.mapFocus.lng - 1.2, maxLng:STATE.mapFocus.lng + 1.2,
          minLat:STATE.mapFocus.lat - .8, maxLat:STATE.mapFocus.lat + .8}
      : {minLng:2, maxLng:15, minLat:4, maxLat:14};
  }

  function project(lat, lng) {
    const bounds = mapBounds();
    const x = 56 + (lng - bounds.minLng) / (bounds.maxLng - bounds.minLng) * 688;
    const y = 44 + (bounds.maxLat - lat) / (bounds.maxLat - bounds.minLat) * 408;
    return {x, y};
  }

  function drawMap() {
    const node = document.getElementById("officer-map");
    if (!node) return;
    let markup = `<svg class="map-plot" viewBox="0 0 800 500" role="img" aria-label="Local Nigeria latitude and longitude plot of on-duty officers"><rect x="0" y="0" width="800" height="500" fill="#08170f"/>`;
    const bounds = mapBounds();
    const latitudeStep = STATE.mapFocus ? .2 : 2;
    const longitudeStep = STATE.mapFocus ? .3 : 2;
    for (let lat = Math.ceil(bounds.minLat / latitudeStep) * latitudeStep; lat <= bounds.maxLat; lat += latitudeStep) {
      const y = project(lat, bounds.minLng).y;
      markup += `<line class="grid-line" x1="56" x2="744" y1="${y}" y2="${y}"/><text x="8" y="${y + 4}">${lat.toFixed(1)}°N</text>`;
    }
    for (let lng = Math.ceil(bounds.minLng / longitudeStep) * longitudeStep; lng <= bounds.maxLng; lng += longitudeStep) {
      const x = project(bounds.minLat, lng).x;
      markup += `<line class="grid-line" x1="${x}" x2="${x}" y1="44" y2="452"/><text x="${x - 12}" y="476">${lng.toFixed(1)}°E</text>`;
    }
    STATE.geofences.forEach(fence => {
      const center = project(fence.lat, fence.lng);
      const latitudeDegrees = fence.radiusMeters / 111320;
      const longitudeDegrees = fence.radiusMeters / (111320 * Math.max(.2, Math.cos(fence.lat * Math.PI / 180)));
      const rx = longitudeDegrees / (bounds.maxLng - bounds.minLng) * 688;
      const ry = latitudeDegrees / (bounds.maxLat - bounds.minLat) * 408;
      markup += `<ellipse class="fence" cx="${center.x}" cy="${center.y}" rx="${Math.max(3, rx)}" ry="${Math.max(3, ry)}"><title>${esc(fence.station)} geofence · ${Math.round(fence.radiusMeters)}m</title></ellipse>`;
    });
    STATE.officers.forEach(officer => {
      if (officer.lat === null || officer.lng === null
        || !Number.isFinite(Number(officer.lat)) || !Number.isFinite(Number(officer.lng))) return;
      const point = project(Number(officer.lat), Number(officer.lng));
      const selected = officer.serviceNumber === STATE.selectedService;
      markup += `<g data-map-service="${esc(officer.serviceNumber)}" tabindex="0" role="button" aria-label="Select ${esc(officer.serviceNumber)}">
        ${selected ? `<circle class="selected-ring" cx="${point.x}" cy="${point.y}" r="8"/>` : ""}
        <circle class="officer-dot" cx="${point.x}" cy="${point.y}" r="7"><title>${esc(officer.serviceNumber)} · ${esc(officer.station)}</title></circle></g>`;
    });
    for (const alert of STATE.alerts.values()) {
      const point = project(Number(alert.lat), Number(alert.lng));
      markup += `<g><circle class="sos-dot" cx="${point.x}" cy="${point.y}" r="9"/><text x="${point.x + 10}" y="${point.y - 10}">SOS</text></g>`;
    }
    markup += `<text x="58" y="24">NIGERIA · local schematic coordinate plot</text></svg>`;
    node.innerHTML = markup;
    node.querySelectorAll("[data-map-service]").forEach(marker => {
      const choose = () => loadOfficerDetail(marker.dataset.mapService);
      marker.addEventListener("click", choose);
      marker.addEventListener("keydown", event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); choose(); } });
    });
  }

  async function enableSound() {
    try {
      const AudioContext = window.AudioContext || window.webkitAudioContext;
      if (!AudioContext) throw new Error("Audio alerts are unavailable in this browser.");
      STATE.audioContext = STATE.audioContext || new AudioContext();
      await STATE.audioContext.resume();
      STATE.audioEnabled = true;
      setMessage("SOS sound enabled for this page session.", "success");
    } catch (error) { setMessage(error.message, "error"); }
  }

  function playSosSound() {
    if (!STATE.audioEnabled || !STATE.audioContext) return;
    const oscillator = STATE.audioContext.createOscillator();
    const gain = STATE.audioContext.createGain();
    oscillator.frequency.value = 880;
    gain.gain.value = .12;
    oscillator.connect(gain);
    gain.connect(STATE.audioContext.destination);
    oscillator.start();
    oscillator.stop(STATE.audioContext.currentTime + .45);
  }

  async function refreshSos() {
    if (!STATE.controlRoles.includes("supervisor")) return;
    try {
      const result = await api(`/api/sos/active?since=${STATE.sosCursor}`, undefined, "control", "GET");
      let hasNew = false;
      for (const alert of result.alerts) {
        if (!STATE.alerts.has(alert.id)) {
          STATE.alerts.set(alert.id, alert);
          hasNew = true;
          STATE.selectedService = alert.serviceNumber;
          STATE.mapFocus = {lat:Number(alert.lat), lng:Number(alert.lng)};
        }
      }
      STATE.sosCursor = Math.max(STATE.sosCursor, Number(result.cursor || 0));
      if (hasNew) {
        playSosSound();
        const banner = document.getElementById("sos-banner");
        if (banner) banner.scrollIntoView({behavior:"smooth", block:"center"});
        document.getElementById("officer-map")?.scrollIntoView({behavior:"smooth", block:"center"});
      }
      renderSos();
      drawMap();
    } catch (error) {
      const banner = document.getElementById("sos-banner");
      if (banner) banner.innerHTML = `<p class="message error">SOS feed unavailable: ${esc(error.message)}</p>`;
    }
  }

  function renderSos() {
    const node = document.getElementById("sos-banner");
    if (!node) return;
    const alerts = [...STATE.alerts.values()];
    node.innerHTML = alerts.length ? `<section class="danger-banner"><h2>🚨 SOS — OFFICER NEEDS ASSISTANCE</h2>${alerts.map(alert => `
      <div class="row"><div><strong>${esc(alert.rank)} ${esc(alert.fullName)} · ${esc(alert.serviceNumber)}</strong>
        <div>${esc(alert.division)} / ${esc(alert.station)} · ${esc(new Date(alert.createdAt).toLocaleString())} · ±${Math.round(alert.accuracy)}m</div>
        <div class="coords">${Number(alert.lat).toFixed(5)}, ${Number(alert.lng).toFixed(5)}</div></div>
        <button class="btn-danger" data-dismiss-sos="${esc(alert.id)}">Dismiss</button></div>`).join("")}</section>` : "";
    node.querySelectorAll("[data-dismiss-sos]").forEach(button => button.addEventListener("click", async () => {
      try {
        await api(`/api/sos/${encodeURIComponent(button.dataset.dismissSos)}/dismiss`, {}, "control");
        STATE.alerts.delete(button.dataset.dismissSos);
        renderSos();
        drawMap();
      } catch (error) { setMessage(error.message, "error"); }
    }));
  }

  function controlNavigation() {
    const session = readStoredSession("nspOfficerTrackingControl");
    if (!session) return;
    STATE.controlSession = session;
  }

  async function start() {
    if ("serviceWorker" in navigator && window.isSecureContext) {
      navigator.serviceWorker.register("/service-worker.js").catch(error => {
        console.warn("Officer tracker offline shell could not be registered:", error);
      });
    }
    window.addEventListener("online", async () => {
      if (STATE.shift && localStorage.getItem(bookOffKey())) await retryPendingBookOff();
      else await flushQueue();
    });
    const params = new URLSearchParams(location.search);
    if (params.get("control") === "1") {
      controlNavigation();
      await renderControl();
      return;
    }
    const officer = readStoredSession("nsp-officer-session:unknown");
    if (officer) {
      STATE.officer = officer;
      await loadCurrentShift();
      return;
    }
    const storedKeys = Object.keys(sessionStorage).filter(key => key.startsWith("nsp-officer-session:"));
    if (storedKeys.length) {
      STATE.officer = readStoredSession(storedKeys[0]);
      if (STATE.officer) {
        await loadCurrentShift();
        return;
      }
    }
    renderLogin();
  }

  start();
})();
