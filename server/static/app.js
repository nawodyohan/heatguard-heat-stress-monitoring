/* HEATGUARD dashboard client
   Polls the Flask server and renders: site overview (4.8.3), worker profile view (4.8.2),
   selective call broadcast (4.8.4) and analytics. No build step; plain JS + Leaflet + Chart.js. */
(function () {
  "use strict";

  const CAUTION = window.HG.caution, DANGER = window.HG.danger;
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const LEVEL_TEXT = { safe: "Safe", caution: "Caution", danger: "Danger", offline: "Offline" };
  const ADVICE = {
    safe: "Continue work normally",
    caution: "Slow down, take a short rest soon",
    danger: "Stop work and rest immediately",
    offline: "Watch is not reporting",
  };

  const S = {
    ov: null, stats: null,
    selected: new Set(),
    levelFilter: "", kindFilter: "", search: "", team: "",
    openIp: null, drawerTab: "live",
    seenEvents: null,
    sound: loadSound(), audio: null, heatAck: {}, zoneAck: {}, activeAlerts: [],
    ack: loadAck(),
    lastListHtml: "", lastFeedHtml: "",
    firstFit: false,
  };

  // ------------------------------------------------------------ helpers
  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  async function api(url, opts) {
    const r = await fetch(url, opts);
    if (r.status === 401) { location.href = "/login?next=/"; throw new Error("login"); }
    if (!r.ok) throw new Error(r.status + " " + url);
    const ct = r.headers.get("content-type") || "";
    return ct.includes("json") ? r.json() : r.text();
  }
  const postJSON = (url, body, method = "POST") =>
    api(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function fmtTime(t) { return new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }); }
  function fmtHM(t) { return new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false }); }
  function ago(t, now) {
    if (!t) return "never";
    const s = Math.max(0, (now || Date.now() / 1000) - t);
    if (s < 5) return "now";
    if (s < 60) return Math.round(s) + " s ago";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    return Math.round(s / 3600) + " h ago";
  }
  function dur(sec) {
    sec = Math.round(sec);
    if (sec < 60) return sec + " s";
    const m = Math.floor(sec / 60);
    if (m < 60) return m + " min";
    return Math.floor(m / 60) + " h " + (m % 60) + " m";
  }
  // walked distance from GPS points, same rules as the server (smooth 10 fixes, ignore < 5 m jitter, > 7 m/s jumps)
  function distM(a, b) {
    const R = 6371000, toR = Math.PI / 180, dLa = (b[0] - a[0]) * toR, dLo = (b[1] - a[1]) * toR;
    const h = Math.sin(dLa / 2) ** 2 + Math.cos(a[0] * toR) * Math.cos(b[0] * toR) * Math.sin(dLo / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(h));
  }
  function walkedMeters(rows) {
    let total = 0, last = null; const win = [];
    rows.forEach(r => {
      if (!r.lat || !r.lng) return;
      win.push([r.lat, r.lng]); if (win.length > 10) win.shift();
      const p = [win.reduce((s, q) => s + q[0], 0) / win.length, win.reduce((s, q) => s + q[1], 0) / win.length];
      if (!last) { last = { t: r.t, p }; return; }
      const d = distM(last.p, p);
      if (d < 5) return;
      if (d / Math.max(1, r.t - last.t) <= 7) total += d;
      last = { t: r.t, p };
    });
    return total;
  }
  function fmtDist(m) { return m == null ? "--" : m < 1000 ? Math.round(m) + " m" : (m / 1000).toFixed(2) + " km"; }
  function walkedToday(ip) { const r = S.stats && S.stats.workers.find(x => x.ip === ip); return r ? r.distance_m : null; }
  function nameOf(w) { const p = w.profile || {}; return p.name || p.worker_id || w.ip; }
  function metaOf(w) {
    const p = w.profile || {};
    return [p.worker_id && p.name ? p.worker_id : "", p.team, p.position].filter(Boolean).join(" · ") || w.ip;
  }
  function initials(w) {
    const n = nameOf(w);
    if (/^\d/.test(n)) return "W";
    return n.split(/\s+/).filter(Boolean).slice(0, 2).map(x => x[0]).join("").toUpperCase() || "W";
  }
  function avatarHtml(w) {
    return w.has_pic ? `<img src="/api/worker_pic?ip=${encodeURIComponent(w.ip)}&v=${w.pic_v}" alt="">` : esc(initials(w));
  }
  function levelColor(l) { return l === "danger" ? css("--danger") : l === "caution" ? css("--caution-dot") : l === "safe" ? css("--safe") : css("--offline"); }
  function levelOf(h) { return h > DANGER ? "danger" : h >= CAUTION ? "caution" : "safe"; }
  function toast(msg) {
    const t = $("#toast"); t.textContent = msg; t.classList.add("show");
    clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.remove("show"), 2600);
  }
  function loadSound() { try { return localStorage.getItem("hg-sound") !== "off"; } catch (e) { return true; } }
  function loadAck() { try { return JSON.parse(localStorage.getItem("hg-ack") || "{}"); } catch (e) { return {}; } }
  function saveAck() { try { localStorage.setItem("hg-ack", JSON.stringify(S.ack)); } catch (e) {} }

  // ------------------------------------------------------------ clock / theme / sound
  setInterval(() => { $("#clock").textContent = new Date().toLocaleTimeString([], { hour12: false }); }, 1000);

  // greeting line under the big "Dashboard" title
  function greet() {
    const d = new Date(), h = d.getHours();
    const hi = h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
    $("#greeting").textContent = `${hi} · ${window.HG.site} · ` +
      d.toLocaleDateString([], { weekday: "long", day: "numeric", month: "short" });
  }
  greet(); setInterval(greet, 60000);

  // numbers roll up / down smoothly instead of jumping
  function countTo(el, n) {
    n = +n || 0;
    const from = el._v == null ? 0 : el._v;
    if (from === n && el._v != null) return;
    el._v = n;
    cancelAnimationFrame(el._raf);
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) { el.textContent = n; return; }
    const t0 = performance.now(), D = 700;
    const step = now => {
      const k = Math.min(1, (now - t0) / D), e = 1 - Math.pow(1 - k, 3);
      el.textContent = Math.round(from + (n - from) * e);
      if (k < 1) el._raf = requestAnimationFrame(step);
    };
    el._raf = requestAnimationFrame(step);
  }
  setTimeout(() => document.body.classList.add("ready"), 1600);   // first-load list animation only

  // ---- notification bell: unread count + dropdown of the latest alerts
  S.unread = 0;
  function showUnread() {
    const b = $("#bellBadge");
    b.hidden = !S.unread; b.textContent = S.unread > 99 ? "99+" : S.unread;
  }
  function ringBell() {
    const btn = $("#bellBtn"); btn.classList.remove("ring"); void btn.offsetWidth; btn.classList.add("ring");
  }
  function renderBell(events) {
    const list = events.filter(e => e.kind !== "online").slice(0, 8);
    const html = list.length ? list.map(e => evHtml(e, false)).join("") : `<li class="empty">No notifications yet.</li>`;
    if (html !== S.lastBellHtml) { $("#bellFeed").innerHTML = html; S.lastBellHtml = html; }
  }
  function closeBell() { $("#bellMenu").hidden = true; $("#bellBtn").setAttribute("aria-expanded", "false"); }
  $("#bellBtn").addEventListener("click", e => {
    e.stopPropagation();
    const open = $("#bellMenu").hidden;
    $("#bellMenu").hidden = !open; $("#bellBtn").setAttribute("aria-expanded", String(open));
    if (open) { S.unread = 0; showUnread(); if (S.ov) renderBell(S.ov.events); }
  });
  $("#bellMenu").addEventListener("click", e => e.stopPropagation());
  document.addEventListener("click", closeBell);
  document.addEventListener("keydown", e => { if (e.key === "Escape") closeBell(); });
  $("#bellRead").addEventListener("click", () => { S.unread = 0; showUnread(); });
  $("#bellFeed").addEventListener("click", e => {
    const li = e.target.closest("li[data-ip]"); if (li) { closeBell(); openWorker(li.dataset.ip); }
  });
  $("#bellAll").addEventListener("click", () => { closeBell(); goSection("alerts"); });

  // ---- sidebar menu: scroll to a section (desktop) or switch view (phone)
  function goSection(name) {
    $$(".side-nav [data-nav]").forEach(b => b.classList.toggle("active", b.dataset.nav === name));
    S.navLock = Date.now();
    if (isMobile()) { setView(name === "overview" ? "workers" : name); return; }
    if (name === "overview") { window.scrollTo({ top: 0, behavior: "smooth" }); return; }
    const el = $("#sec-" + name); if (!el) return;
    const y = el.getBoundingClientRect().top + window.scrollY - $(".topbar").offsetHeight - 12;
    window.scrollTo({ top: Math.max(0, y), behavior: "smooth" });
    el.classList.remove("spot"); void el.offsetWidth; el.classList.add("spot");
    setTimeout(() => el.classList.remove("spot"), 1400);
  }
  $$(".side-nav [data-nav]").forEach(b => b.addEventListener("click", () => goSection(b.dataset.nav)));
  $("#sideCallAll").addEventListener("click", () => $("#callAll").click());
  window.addEventListener("scroll", () => {
    if (Date.now() - (S.navLock || 0) < 900) return;       // let a clicked item stay lit while scrolling
    const y = window.scrollY, top = $(".topbar").offsetHeight + 40;
    let cur = "overview";
    if (y > 120) cur = $(".side-nav button.active") && ["workers", "map", "alerts"].includes($(".side-nav button.active").dataset.nav)
      ? $(".side-nav button.active").dataset.nav : "workers";
    const an = $("#sec-analytics");
    if (an && an.getBoundingClientRect().top < window.innerHeight * 0.45) cur = "analytics";
    const st = $("#sec-settings"); if (st && st.getBoundingClientRect().top < window.innerHeight * 0.45) cur = "settings";
    const ex = $("#sec-export");
    if (ex && ex.getBoundingClientRect().top < window.innerHeight * 0.6) cur = "export";
    if (y < 60) cur = "overview";
    $$(".side-nav [data-nav]").forEach(b => b.classList.toggle("active", b.dataset.nav === cur));
  }, { passive: true });

  $("#themeBtn").addEventListener("click", () => {
    const dark = document.documentElement.getAttribute("data-theme") === "dark" ||
      (!document.documentElement.getAttribute("data-theme") && matchMedia("(prefers-color-scheme: dark)").matches);
    const next = dark ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try { localStorage.setItem("hg-theme", next); } catch (e) {}
    restyleCharts();
  });

  // Sound is ON by default. Browsers only allow audio after the first click/tap on the page,
  // so the audio engine is unlocked on the first touch anywhere.
  function ensureAudio() {
    if (!S.audio) { try { S.audio = new (window.AudioContext || window.webkitAudioContext)(); } catch (e) {} }
    if (S.audio && S.audio.state === "suspended") S.audio.resume();
    if ("Notification" in window && Notification.permission === "default") { try { Notification.requestPermission(); } catch (e) {} }
  }
  function showSoundState() {
    $("#soundBtn").setAttribute("aria-pressed", S.sound);
    $("#soundBtn").title = S.sound ? "Sound alerts on. Click to mute." : "Sound alerts are off. Click to turn on.";
    $("#soundWaves").setAttribute("opacity", S.sound ? "1" : ".25");
  }
  ["pointerdown", "keydown"].forEach(ev => document.addEventListener(ev, () => { if (S.sound) ensureAudio(); }, { once: true, capture: true }));
  showSoundState();
  $("#soundBtn").addEventListener("click", () => {
    S.sound = !S.sound;
    try { localStorage.setItem("hg-sound", S.sound ? "on" : "off"); } catch (e) {}
    if (S.sound) { ensureAudio(); beep([880], 0.12); }
    showSoundState();
  });
  function beep(freqs, len) {
    if (!S.sound || !S.audio) return;
    const a = S.audio; if (a.state === "suspended") a.resume();
    let t = a.currentTime;
    freqs.forEach(f => {
      const o = a.createOscillator(), g = a.createGain();
      o.frequency.value = f; o.type = "sine";
      g.gain.setValueAtTime(0.0001, t); g.gain.exponentialRampToValueAtTime(0.5, t + 0.01);
      g.gain.exponentialRampToValueAtTime(0.0001, t + len);
      o.connect(g); g.connect(a.destination); o.start(t); o.stop(t + len + 0.02);
      t += len + 0.06;
    });
  }
  // ---- construction-site sound library (code-made, no files)
  const SOUNDS = [
    ["Simple beep", (o, n) => { o("sine", 880, 0, .15); o("sine", 880, .22, .15); }],
    ["Reverse beeper", (o) => { for (let i = 0; i < 4; i++) o("square", 1050, i * .9, .45, .6); }],
    ["Air horn", (o) => { for (let i = 0; i < 3; i++) { o("sawtooth", 233, i * .55, .4, .7); o("sawtooth", 294, i * .55, .4, .5); } }],
    ["Truck horn", (o) => { for (let i = 0; i < 2; i++) { o("sawtooth", 370, i * .45, .32, .6); o("sawtooth", 466, i * .45, .32, .45); } }],
    ["Site siren", (o) => { for (let i = 0; i < 2; i++) { o("sawtooth", 500, i * 1.2, .6, .5, 1100); o("sawtooth", 1100, i * 1.2 + .6, .6, .5, 500); } }],
    ["Crane warning bell", (o) => { for (let i = 0; i < 8; i++) { o("sine", 1800, i * .16, .15, .8); o("sine", 2700, i * .16, .1, .3); } }],
    ["Forklift alarm", (o) => { for (let i = 0; i < 6; i++) o("square", 2600, i * .22, .09, .4, 3200); }],
    ["Shift whistle", (o, n) => { o("triangle", 392, 0, 1.6, .8); o("triangle", 523, 0, 1.6, .5); n(0, 1.6, .15); }],
    ["Heavy machine alarm", (o) => { for (let i = 0; i < 3; i++) o("square", 150, i * .6, .4, .7); }],
    ["Proximity warning", (o) => { let t = 0; [.5, .4, .3, .2, .14, .1, .08, .08].forEach(g => { o("sine", 1400, t, .07, 1); t += g; }); }],
    ["Hydraulic hiss + beep", (o, n) => { n(0, .5, 1); o("square", 880, .55, .25, .6); o("square", 880, .9, .25, .6); }],
    ["Off (silent)", () => {}],
  ];
  const SND_KINDS = [["sos", "SOS button", 4], ["danger", "Danger (HSI > 100%)", 2], ["caution", "Caution (HSI 90–100%)", 1],
    ["zone", "Out of safe zone", 9], ["bell", "Other notifications", 5]];
  S.snd = Object.fromEntries(SND_KINDS.map(k => [k[0], k[2]])); S.sndVol = .6; S.sndRepeat = 0;
  try { S.sndRepeat = +(localStorage.getItem("hg-repeat") || 0); } catch (e) {}
  try { Object.assign(S.snd, JSON.parse(localStorage.getItem("hg-sounds") || "{}")); S.sndVol = +(localStorage.getItem("hg-vol") || .6); } catch (e) {}
  function synth(idx, force) {
    if ((!S.sound && !force) || !S.audio) return;
    const a = S.audio; if (a.state === "suspended") a.resume();
    const t0 = a.currentTime + .02, V = .35 * S.sndVol;
    const o = (type, f, t, d, v = .6, f2) => {
      const x = a.createOscillator(), g = a.createGain(); x.type = type;
      x.frequency.setValueAtTime(f, t0 + t); if (f2) x.frequency.linearRampToValueAtTime(f2, t0 + t + d);
      g.gain.setValueAtTime(0, t0 + t); g.gain.linearRampToValueAtTime(v * V, t0 + t + .01);
      g.gain.setValueAtTime(v * V, t0 + t + d - .03); g.gain.linearRampToValueAtTime(0, t0 + t + d);
      x.connect(g).connect(a.destination); x.start(t0 + t); x.stop(t0 + t + d + .02);
    };
    const n = (t, d, v = .5) => {
      const b = a.createBuffer(1, a.sampleRate * d, a.sampleRate), c = b.getChannelData(0);
      for (let i = 0; i < c.length; i++) c[i] = (Math.random() * 2 - 1) * (1 - i / c.length);
      const s = a.createBufferSource(), f = a.createBiquadFilter(), g = a.createGain();
      f.type = "highpass"; f.frequency.value = 2500; g.gain.value = v * V; s.buffer = b;
      s.connect(f).connect(g).connect(a.destination); s.start(t0 + t);
    };
    (SOUNDS[idx] || SOUNDS[0])[1](o, n);
  }
  function alertSound(kind) { synth(S.snd[kind] ?? 0); }
  function renderSettings() {
    $("#setGrid").innerHTML = SND_KINDS.map(([k, label]) => `<div class="set-row" data-k="${k}">
      <b>${label}</b><select aria-label="${label} sound">${SOUNDS.map((s, i) => `<option value="${i}"${+S.snd[k] === i ? " selected" : ""}>${i ? i + ". " : ""}${s[0]}</option>`).join("")}</select>
      <button class="btn play" title="Play">▶ Play</button></div>`).join("");
    $("#sVol").value = S.sndVol; $("#sRepeat").value = S.sndRepeat;
  }
  function saveSnd() { try { localStorage.setItem("hg-sounds", JSON.stringify(S.snd)); localStorage.setItem("hg-vol", S.sndVol); } catch (e) {} }
  renderSettings();
  $("#setBtn").addEventListener("click", () => goSection("settings"));
  $("#setGrid").addEventListener("change", e => { const r = e.target.closest(".set-row"); S.snd[r.dataset.k] = +e.target.value; saveSnd(); ensureAudio(); synth(+e.target.value, true); toast("Sound saved"); });
  $("#setGrid").addEventListener("click", e => { if (!e.target.closest(".play")) return; const r = e.target.closest(".set-row"); ensureAudio(); synth(+S.snd[r.dataset.k], true); });
  $("#sVol").addEventListener("change", e => { S.sndVol = +e.target.value; saveSnd(); ensureAudio(); synth(0, true); });
  $("#sRepeat").addEventListener("change", e => { S.sndRepeat = +e.target.value; try { localStorage.setItem("hg-repeat", S.sndRepeat); } catch (x) {} toast(S.sndRepeat ? "Repeats every " + S.sndRepeat + " s until Dismiss" : "Each alert rings once"); });
  $("#sReset").addEventListener("click", () => { SND_KINDS.forEach(k => S.snd[k[0]] = k[2]); S.sndVol = .6; S.sndRepeat = 0; try { localStorage.setItem("hg-repeat", 0); } catch (x) {} saveSnd(); renderSettings(); toast("Default sounds restored"); });

  function notify(title, body) {
    if (S.sound && "Notification" in window && Notification.permission === "granted") {
      try { new Notification(title, { body, requireInteraction: true }); } catch (e) {}
    }
  }

  // ------------------------------------------------------------ mobile views
  $$(".tabbar button").forEach(b => b.addEventListener("click", () => setView(b.dataset.go)));
  function setView(v) {
    document.body.dataset.view = v;
    $$(".tabbar button").forEach(b => b.classList.toggle("active", b.dataset.go === v));
    if (v === "map") setTimeout(() => map.invalidateSize(), 50);
    if (v === "analytics") setTimeout(() => { fleetChart.resize(); hourChart.resize(); }, 50);
    if (v === "alerts") $("#tabAlertBadge").hidden = true;
    window.scrollTo({ top: 0 });
  }
  const isMobile = () => matchMedia("(max-width: 760px)").matches;

  // ------------------------------------------------------------ map
  const map = L.map("map", { zoomControl: true, attributionControl: true }).setView([7.87, 80.77], 7);
  const street = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
    { maxZoom: 20, maxNativeZoom: 19, className: "street-tiles", attribution: "© OpenStreetMap" }).addTo(map);
  const sat = L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    { maxZoom: 20, maxNativeZoom: 19, attribution: "Imagery © Esri" });
  const markers = {};
  const hotLayer = L.layerGroup();

  $("#layerBtn").addEventListener("click", () => {
    const onSat = map.hasLayer(sat);
    if (onSat) { map.removeLayer(sat); street.addTo(map); } else { map.removeLayer(street); sat.addTo(map); }
    $("#layerBtn").textContent = onSat ? "Satellite" : "Street";
  });
  $("#fitBtn").addEventListener("click", () => fitAll(true));
  $("#hotBtn").addEventListener("click", () => {
    const on = !map.hasLayer(hotLayer);
    if (on) { hotLayer.addTo(map); drawHotspots(); } else map.removeLayer(hotLayer);
    $("#hotBtn").classList.toggle("on", on);
    if (on && S.stats && !S.stats.hotspots.length) toast("No Caution / Danger locations recorded today");
  });

  function fitAll(user) {
    const pts = Object.values(markers).map(m => m.getLatLng());
    zonePts().forEach(p => pts.push(L.latLng(p)));
    if (pts.length === 1) map.setView(pts[0], 18);
    else if (pts.length > 1) map.fitBounds(L.latLngBounds(pts).pad(0.25), { maxZoom: 19 });
    else if (user) toast("No GPS positions yet");
  }

  // ---------------- safe zone (geofence): drawing tools on the map (Leaflet.Draw)
  // Polygon / rectangle / circle to draw, pencil to move corners, bin to delete.
  // A circle is turned into a 36-corner polygon, because the server checks polygons.
  const ZONE_STYLE = { color: "#2563eb", weight: 2, fillColor: "#2563eb", fillOpacity: 0.08, dashArray: "6 6" };
  const zoneGroup = L.featureGroup().addTo(map);
  let zoneEditing = false;
  const r7 = v => Math.round(v * 1e7) / 1e7;
  function zonePts() {
    const l = zoneGroup.getLayers()[0];
    return l ? l.getLatLngs()[0].map(p => [r7(p.lat), r7(p.lng)]) : [];
  }
  function showZone(poly) {
    zoneGroup.clearLayers();
    if (poly && poly.length > 2) L.polygon(poly, ZONE_STYLE).bindTooltip("Safe zone").addTo(zoneGroup);
  }
  function circlePts(c, r) {
    const out = [];
    for (let i = 0; i < 36; i++) {
      const a = (i / 36) * 2 * Math.PI;
      out.push([r7(c.lat + (r / 111320) * Math.cos(a)), r7(c.lng + (r / (111320 * Math.cos(c.lat * Math.PI / 180))) * Math.sin(a))]);
    }
    return out;
  }
  async function saveZone(pts) {
    try {
      await postJSON("/api/geofence", { polygon: pts });
      toast(pts.length ? "Safe zone saved" : "Safe zone deleted");
    } catch (e) { toast("Could not save the safe zone"); }
  }
  Object.assign(L.drawLocal.draw.toolbar.buttons, {
    polygon: "Draw safe zone: click the corners, click the first corner to finish",
    rectangle: "Draw a rectangle safe zone", circle: "Draw a round safe zone",
  });
  Object.assign(L.drawLocal.edit.toolbar.buttons, {
    edit: "Move the safe-zone corners", editDisabled: "No safe zone to edit",
    remove: "Delete the safe zone", removeDisabled: "No safe zone to delete",
  });
  map.addControl(new L.Control.Draw({
    position: "topleft",
    draw: {
      polygon: { allowIntersection: false, showArea: false, shapeOptions: ZONE_STYLE },
      rectangle: { showArea: false, shapeOptions: ZONE_STYLE },
      circle: { showRadius: true, shapeOptions: ZONE_STYLE },
      polyline: false, marker: false, circlemarker: false,
    },
    edit: { featureGroup: zoneGroup, remove: true },
  }));
  const DE = L.Draw.Event;
  map.on([DE.DRAWSTART, DE.EDITSTART, DE.DELETESTART].join(" "), () => { zoneEditing = true; });
  map.on([DE.DRAWSTOP, DE.EDITSTOP, DE.DELETESTOP].join(" "), () => { zoneEditing = false; });
  map.on(DE.CREATED, e => {
    const pts = e.layerType === "circle" ? circlePts(e.layer.getLatLng(), e.layer.getRadius())
      : e.layer.getLatLngs()[0].map(p => [r7(p.lat), r7(p.lng)]);
    showZone(pts); saveZone(pts);             // one safe zone: a new drawing replaces the old one
  });
  map.on(DE.EDITED, () => saveZone(zonePts()));
  map.on(DE.DELETED, () => { showZone([]); saveZone([]); });

  function pinClass(w) {
    if (w.btn || sosActive(w)) return "pin-sos";
    if (w.calling) return "pin-call";
    if (w.geo) return "pin-zone";
    return "pin-" + (w.online ? w.level : "safe");
  }
  function updateMarkers(workers) {
    const seen = new Set();
    workers.forEach(w => {
      if (!w.online || !w.lat || !w.lng) return;
      seen.add(w.ip);
      const html = `<div class="pin ${pinClass(w)}">${avatarHtml(w)}</div>`;
      const wk = walkedToday(w.ip);
      const tip = `<b>${esc(nameOf(w))}</b><br>HSI ${w.hsi}% · ${LEVEL_TEXT[w.level] || ""}` + (wk != null ? `<br>Walked today: ${fmtDist(wk)}` : "");
      let m = markers[w.ip];
      if (!m) {
        m = markers[w.ip] = L.marker([w.lat, w.lng], { icon: L.divIcon({ html, className: "", iconSize: [38, 38], iconAnchor: [19, 19] }) })
          .addTo(map).bindTooltip(tip, { direction: "top", offset: [0, -18] });
        m.on("click", () => openWorker(w.ip));
        m._hgHtml = html;
      } else {
        m.setLatLng([w.lat, w.lng]);
        if (m._hgHtml !== html) { m.setIcon(L.divIcon({ html, className: "", iconSize: [38, 38], iconAnchor: [19, 19] })); m._hgHtml = html; }
        m.setTooltipContent(tip);
      }
      m.setZIndexOffset(w.level === "danger" || w.btn ? 1000 : 0);
    });
    Object.keys(markers).forEach(ip => { if (!seen.has(ip)) { map.removeLayer(markers[ip]); delete markers[ip]; } });
    $("#mapNote").hidden = seen.size > 0;
  }
  function drawHotspots() {
    hotLayer.clearLayers();
    (S.stats ? S.stats.hotspots : []).forEach(([la, ln, lv]) =>
      L.circleMarker([la, ln], { radius: 7, stroke: false, fillColor: levelColor(lv), fillOpacity: 0.35 }).addTo(hotLayer));
  }

  // ------------------------------------------------------------ alert banner: SOS + heat stress
  // One banner shows the most urgent alert that nobody has dismissed yet.
  // It keeps beeping (SOS / Danger every 4 s, Caution every 15 s) until "Dismiss".
  // A dismissed heat alert comes back if the worker gets worse (Caution -> Danger),
  // or drops to Safe and later goes up again.
  const RANK = { safe: 0, offline: 0, caution: 1, danger: 2 };
  function sosActive(w) {
    if (!w.last_emergency) return false;
    const fresh = (S.ov.now - w.last_emergency) < 15 * 60;
    return fresh && (S.ack[w.ip] || 0) < w.last_emergency;
  }
  function heatActive(w) {
    if (!w.online || RANK[w.level] < 1) return false;
    return RANK[S.heatAck[w.ip] || "safe"] < RANK[w.level];
  }
  function updateHeatAcks(workers) {
    workers.forEach(w => {
      const acked = S.heatAck[w.ip]; if (!acked) return;
      const now = w.online ? w.level : "safe";
      if (RANK[now] === 0) delete S.heatAck[w.ip];          // back to safe: next rise alerts again
      else if (RANK[now] < RANK[acked]) S.heatAck[w.ip] = now; // went down: a new rise alerts again
    });
  }
  // out of the safe zone: alert until dismissed; a dismissed worker alerts again
  // the next time they leave (after coming back inside)
  function zoneActive(w) { return w.online && !!w.geo && !S.zoneAck[w.ip]; }
  function updateZoneAcks(workers) {
    workers.forEach(w => { if (S.zoneAck[w.ip] && !(w.online && w.geo)) delete S.zoneAck[w.ip]; });
  }
  let banner = null;   // {kind, ip}
  function activeAlerts(workers) {
    const sos = workers.filter(sosActive).sort((a, b) => b.last_emergency - a.last_emergency).map(w => ({ kind: "sos", w }));
    const danger = workers.filter(w => heatActive(w) && w.level === "danger").sort((a, b) => b.hsi - a.hsi).map(w => ({ kind: "danger", w }));
    const zone = workers.filter(zoneActive).map(w => ({ kind: "zone", w }));
    const caution = workers.filter(w => heatActive(w) && w.level === "caution").sort((a, b) => b.hsi - a.hsi).map(w => ({ kind: "caution", w }));
    return sos.concat(danger, zone, caution);
  }
  function renderSos(workers) {
    updateHeatAcks(workers);
    updateZoneAcks(workers);
    const sosCount = workers.filter(sosActive).length;
    $("#kSos").textContent = sosCount;
    $("#kSos").closest(".kpi").classList.toggle("alerting", sosCount > 0);
    const list = activeAlerts(workers);
    S.activeAlerts = list;
    if (!list.length) { $("#sosBanner").hidden = true; banner = null; fitDrawer(); return; }
    const { kind, w } = list[0]; banner = { kind, ip: w.ip };
    const more = list.length > 1 ? ` (+${list.length - 1} more)` : "";
    const where = w.lat && w.lng ? `${w.lat.toFixed(5)}, ${w.lng.toFixed(5)}` : "no GPS fix";
    $("#sosBanner").hidden = false;
    $("#sosBanner").dataset.kind = kind;
    $("#sosIcon").textContent = { sos: "SOS", danger: "HOT", caution: "WARM", zone: "ZONE" }[kind];
    if (kind === "zone") {
      $("#sosTitle").textContent = `OUT OF SAFE ZONE: ${nameOf(w)} left the work area${more}`;
      $("#sosSub").textContent = `Now at ${where} · HSI ${Math.round(w.hsi)}%` + (w.profile.phone ? ` · ${w.profile.phone}` : "");
    } else if (kind === "sos") {
      $("#sosTitle").textContent = `EMERGENCY: ${nameOf(w)} pressed SOS${more}`;
      $("#sosSub").textContent = `${fmtTime(w.last_emergency)} · HSI ${w.hsi}% · ${where}` + (w.profile.phone ? ` · ${w.profile.phone}` : "");
    } else {
      $("#sosTitle").textContent = (kind === "danger" ? `DANGER: ${nameOf(w)} HSI ${Math.round(w.hsi)}%: stop work now`
        : `CAUTION: ${nameOf(w)} HSI ${Math.round(w.hsi)}%: rest soon`) + more;
      $("#sosSub").textContent = `${ADVICE[kind]} · ${where}` + (w.profile.phone ? ` · ${w.profile.phone}` : "");
    }
    fitDrawer();
  }
  // the open drawer starts below the alert banner, so the banner buttons stay usable
  function fitDrawer() {
    const b = $("#sosBanner");
    $("#drawer").style.top = !b.hidden ? Math.max(0, b.getBoundingClientRect().bottom) + "px" : "0px";
  }
  window.addEventListener("scroll", () => { if (!$("#sosBanner").hidden) fitDrawer(); }, { passive: true });
  window.addEventListener("resize", fitDrawer);
  $("#sosAck").addEventListener("click", () => {
    if (!banner) return;
    const w = S.ov.workers.find(x => x.ip === banner.ip); if (!w) return;
    if (banner.kind === "sos") { S.ack[w.ip] = w.last_emergency; saveAck(); }
    else if (banner.kind === "zone") S.zoneAck[w.ip] = true;
    else S.heatAck[w.ip] = w.level;
    renderAll();
  });
  $("#sosLocate").addEventListener("click", () => banner && locate(banner.ip));
  $("#sosCall").addEventListener("click", () => banner && callIps([banner.ip]));

  // repeat the alarm until dismissed
  let lastNag = 0;
  setInterval(() => {
    const list = S.activeAlerts || []; if (!list.length) return;
    const top = list[0].kind, now = Date.now();
    if (!S.sndRepeat) return;                                // Settings: play once only
    const every = S.sndRepeat * 1000;
    if (now - lastNag < every) return;
    lastNag = now;
    if (top === "sos") { alertSound("sos"); vibrate([300, 100, 300, 100, 300]); }
    else if (top === "danger") { alertSound("danger"); vibrate([400, 150, 400]); }
    else if (top === "zone") { alertSound("zone"); vibrate([200, 100, 200]); }
    else alertSound("caution");
  }, 1000);
  function vibrate(p) { try { if (navigator.vibrate) navigator.vibrate(p); } catch (e) {} }

  // ------------------------------------------------------------ overview rendering
  function renderAll() {
    const ov = S.ov; if (!ov) return;
    const ws = ov.workers, c = ov.counts;
    countTo($("#kOnline"), c.online); $("#kTotal").textContent = "/ " + c.total;
    countTo($("#kSafe"), c.safe); countTo($("#kCaution"), c.caution); countTo($("#kDanger"), c.danger);
    $("#kGeo").textContent = c.geofence + " outside safe zone";
    $("#kDanger").closest(".kpi").classList.toggle("alerting", c.danger > 0);
    renderSos(ws);
    renderStatus(c);
    renderEnv(ov.station);
    renderTeams(ws);
    renderList(ws);
    renderFeed(ov.events);
    updateMarkers(ws);
    const poly = ov.geofence || [];
    const polyR = poly.map(p => [r7(p[0]), r7(p[1])]);
    if (!zoneEditing && JSON.stringify(polyR) !== JSON.stringify(zonePts())) showZone(polyR);
    if (!S.firstFit && (Object.keys(markers).length || poly.length)) { S.firstFit = true; fitAll(false); }
    if (S.openIp) renderDrawerLive();
    updateBroadcastButtons();
  }

  function renderStatus(c) {
    const el = $("#siteStatus"), txt = $("#siteStatusText");
    const sos = +$("#kSos").textContent;
    let lvl = "safe", t = "All workers safe";
    if (sos) { lvl = "sos"; t = "EMERGENCY: SOS pressed"; }
    else if (c.danger) { lvl = "danger"; t = `${c.danger} worker${c.danger > 1 ? "s" : ""} in DANGER`; }
    else if (c.caution) { lvl = "caution"; t = `${c.caution} worker${c.caution > 1 ? "s" : ""} in CAUTION`; }
    else if (!c.online) { lvl = "idle"; t = "No watches online"; }
    el.dataset.level = lvl; txt.textContent = t;
    $("#hero").dataset.level = lvl;
    $("#heroMsg").textContent = t;
    const pct = c.online ? Math.round(c.safe / c.online * 100) : 0;
    $("#hSafePct").textContent = c.online ? pct + "%" : "--";
    $("#hSafeBar").style.width = pct + "%";
    document.title = (sos ? "SOS · " : c.danger ? `(${c.danger}) DANGER · ` : "") + "HEATGUARD Dashboard";
  }

  function renderEnv(s) {
    const f = (v, u, d = 1) => (v == null ? "--" : Number(v).toFixed(d) + u);
    $("#eTa").textContent = f(s.Ta, "°"); $("#eRH").textContent = f(s.RH, "%", 0);
    $("#eTg").textContent = f(s.Tg, "°"); $("#eVa").textContent = f(s.Va, " m/s");
    $("#eWbgt").textContent = f(s.wbgt, "°");
    const b = $("#envBadge");
    b.classList.toggle("stale", s.stale);
    b.textContent = s.sensor_age == null ? "No sensor data" : s.stale ? `Stale · ${dur(s.sensor_age)}` : "Live";
    b.title = s.stale ? "The base station has not sent Ta/RH recently. HSI uses the last known values." : "Base station is reporting";
  }

  function renderTeams(ws) {
    const teams = [...new Set(ws.map(w => (w.profile.team || "").trim()).filter(Boolean))].sort();
    const key = teams.join("|");
    if (key === renderTeams._k) return; renderTeams._k = key;
    const opts = teams.map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join("");
    const f = $("#teamFilter"), cur = f.value;
    f.innerHTML = `<option value="">All teams</option>` + opts; f.value = cur;
    const tc = $("#teamCall"), cur2 = tc.value;
    tc.innerHTML = `<option value="">Team…</option>` + opts; tc.value = cur2;
    $("#teamList").innerHTML = opts;
  }

  function renderList(ws) {
    const q = S.search.toLowerCase();
    const shown = ws.filter(w => {
      if (S.levelFilter && w.level !== S.levelFilter) return false;
      if (S.team && (w.profile.team || "") !== S.team) return false;
      if (q && !(nameOf(w) + " " + metaOf(w) + " " + w.ip).toLowerCase().includes(q)) return false;
      return true;
    });
    $("#workerCount").textContent = ws.length;
    let html = shown.map(w => {
      const tags = [];
      if (sosActive(w)) tags.push(`<span class="tag tag-sos">SOS</span>`);
      if (w.geo) tags.push(`<span class="tag tag-zone">Out of zone</span>`);
      if (w.calling) tags.push(`<span class="tag tag-call">Calling</span>`);
      if (!w.online) tags.push(`<span class="tag tag-off">Offline · ${esc(ago(w.last_seen, S.ov.now))}</span>`);
      else if (w.wbgt_risk && w.wbgt_risk !== "safe") tags.push(`<span class="tag tag-wbgt" title="Table 3 WBGT / workload risk">WBGT ${esc(w.wbgt_risk)}</span>`);
      return `<div class="worker${sosActive(w) ? " sos" : ""}${S.openIp === w.ip ? " selected-row" : ""}" data-ip="${esc(w.ip)}" data-level="${w.level}">
        <input type="checkbox" ${S.selected.has(w.ip) ? "checked" : ""} aria-label="Select ${esc(nameOf(w))}">
        <div class="avatar">${avatarHtml(w)}</div>
        <div class="w-main"><div class="w-name">${esc(nameOf(w))}</div><div class="w-meta">${esc(metaOf(w))}</div>${tags.length ? `<div class="w-tags">${tags.join("")}</div>` : ""}</div>
        <div class="w-hsi"><b>${w.online ? Math.round(w.hsi) : "--"}</b><small>${w.online ? "% HSI" : "offline"}</small></div>
      </div>`;
    }).join("");
    if (!shown.length) html = `<div class="empty">${ws.length ? "No workers match the filter." : "Waiting for watches to connect…"}</div>`;
    if (html !== S.lastListHtml) { $("#workerList").innerHTML = html; S.lastListHtml = html; }
  }

  $("#workerList").addEventListener("click", e => {
    const row = e.target.closest(".worker"); if (!row) return;
    const ip = row.dataset.ip;
    if (e.target.matches("input[type=checkbox]")) {
      e.target.checked ? S.selected.add(ip) : S.selected.delete(ip);
      S.lastListHtml = ""; updateBroadcastButtons(); return;
    }
    openWorker(ip);
  });
  $("#search").addEventListener("input", e => { S.search = e.target.value; renderList(S.ov ? S.ov.workers : []); });
  $("#teamFilter").addEventListener("change", e => { S.team = e.target.value; renderList(S.ov.workers); });
  $$(".workers-panel .level-filter .chip").forEach(b => b.addEventListener("click", () => {
    $$(".workers-panel .level-filter .chip").forEach(x => x.classList.toggle("active", x === b));
    S.levelFilter = b.dataset.level; renderList(S.ov.workers);
  }));

  // ------------------------------------------------------------ alerts feed
  const EV_ICON = { emergency: "SOS", level: "HSI", geofence: "ZN", call: "☎", online: "ON" };
  function evHtml(e, isNew) {
    return `<li class="ev-${esc(e.kind)} l-${esc(e.level || "")}${isNew ? " new" : ""}" data-ip="${esc(e.ip)}">
      <div class="ev-ico">${EV_ICON[e.kind] || "•"}</div>
      <div><div class="ev-text">${esc(e.text)}</div><div class="ev-time">${fmtTime(e.t)}</div></div></li>`;
  }
  function renderFeed(events) {
    const key = e => e.t + "|" + e.ip + "|" + e.kind + "|" + e.text;
    const fresh = [];
    if (S.seenEvents === null) S.seenEvents = new Set(events.map(key));
    else events.forEach(e => { if (!S.seenEvents.has(key(e))) { S.seenEvents.add(key(e)); fresh.push(e); } });
    fresh.forEach(onNewEvent);
    const list = events.filter(e => !S.kindFilter || e.kind === S.kindFilter);
    $("#alertCount").textContent = events.filter(e => e.kind !== "online").length;
    $("#sideAlertCount").textContent = $("#alertCount").textContent;
    if (!$("#bellMenu").hidden || S.lastBellHtml == null) renderBell(events);
    const freshKeys = new Set(fresh.map(key));
    const html = list.length ? list.map(e => evHtml(e, freshKeys.has(key(e)))).join("") : `<li class="empty">No alerts yet.</li>`;
    if (html.replace(/ new"/g, '"') !== S.lastFeedHtml) { $("#feed").innerHTML = html; S.lastFeedHtml = html.replace(/ new"/g, '"'); }
  }
  function onNewEvent(e) {
    if (e.kind === "emergency") {
      alertSound("sos"); notify("EMERGENCY (SOS)", e.text); toast(e.text);
    } else if (e.kind === "level" && e.level === "danger") {
      alertSound("danger"); notify("Heat stress DANGER", e.text); toast(e.text);
    } else if (e.kind === "level" && e.level === "caution") {
      alertSound("caution"); notify("Heat stress CAUTION", e.text);
    } else if (e.kind === "geofence") {
      if (e.level === "safe") toast(e.text);                       // back inside
      else { alertSound("zone"); notify("Worker left the safe zone", e.text); toast(e.text); }
    }
    if (!["online", "emergency", "level", "geofence"].includes(e.kind)) alertSound("bell");
    if (e.kind !== "online") { S.unread++; showUnread(); ringBell(); if (!$("#bellMenu").hidden) renderBell(S.ov.events); }
    if (e.kind !== "online" && isMobile() && document.body.dataset.view !== "alerts") {
      const b = $("#tabAlertBadge"); b.hidden = false; b.textContent = (+b.textContent || 0) + 1;
    }
  }
  $("#feed").addEventListener("click", e => { const li = e.target.closest("li[data-ip]"); if (li) openWorker(li.dataset.ip); });
  $$(".alerts-panel .chip").forEach(b => b.addEventListener("click", () => {
    $$(".alerts-panel .chip").forEach(x => x.classList.toggle("active", x === b));
    S.kindFilter = b.dataset.kind; S.lastFeedHtml = ""; renderFeed(S.ov.events);
  }));

  // ------------------------------------------------------------ broadcast (4.8.4) + WhatsApp
  // The watch rings (purple + buzzer) and the voice call goes over WhatsApp:
  // one person -> WhatsApp opens on their chat (tap the call icon),
  // several -> team WhatsApp group (if a link is saved) or a list to pick in WhatsApp's "New call".
  const IS_PHONE = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
  let waGroups = {};
  api("/api/whatsapp_groups").then(g => { waGroups = g || {}; }).catch(() => {});

  function waNumber(phone) {
    let d = String(phone || "").replace(/[^\d+]/g, "");
    if (d.startsWith("+")) d = d.slice(1);
    else if (d.startsWith("00")) d = d.slice(2);
    else if (d.startsWith("0") && d.length === 10) d = "94" + d.slice(1);   // Sri Lankan 07X XXX XXXX
    else if (d.length === 9) d = "94" + d;
    return d.length >= 10 ? d : "";
  }
  function waChatUrl(num) { return IS_PHONE ? `https://wa.me/${num}` : `whatsapp://send?phone=${num}`; }
  function openUrl(url) {
    if (url.startsWith("whatsapp:")) location.href = url;           // opens the WhatsApp app, page stays
    else window.open(url, "_blank", "noopener");
  }
  function workerByIp(ip) { return (S.ov ? S.ov.workers : []).find(w => w.ip === ip) || { ip, profile: {} }; }

  function updateBroadcastButtons() {
    const n = S.selected.size;
    $("#callSelected").disabled = !n;
    $("#callSelected").textContent = n ? `Call selected (${n})` : "Call selected";
    $("#selInfo").textContent = n ? `· ${n} selected` : "· tick workers to select";
    $("#callTeam").disabled = !$("#teamCall").value;
  }
  $("#teamCall").addEventListener("change", updateBroadcastButtons);

  async function ringWatches(body) {
    try {
      const r = await postJSON("/api/broadcast", body);
      poll();
      return r.sent || 0;
    } catch (e) { return 0; }
  }
  function waIntro(people, rung) {
    return `${people.length} worker${people.length > 1 ? "s" : ""} · ` +
      (rung ? `${rung} watch${rung > 1 ? "es" : ""} ringing for 20 s` : "no watch online to ring");
  }

  // one or more workers by IP (Call selected, drawer Call, SOS Call)
  function callIps(ips) {
    ips = [...new Set(ips)];
    if (ips.length === 1) {
      const w = workerByIp(ips[0]), num = waNumber(w.profile.phone);
      if (num) openUrl(waChatUrl(num));                    // must run inside the click
      ringWatches({ mode: "selected", ips }).then(rung => toast(
        (rung ? "Watch ringing · " : "Watch offline · ") +
        (num ? "WhatsApp opened: tap the call icon" : "No phone number in this worker's profile")));
      return;
    }
    const people = ips.map(workerByIp);
    ringWatches({ mode: "selected", ips }).then(rung => showWa("Call selected workers", waIntro(people, rung), people, null));
  }
  $("#callSelected").addEventListener("click", () => callIps([...S.selected]));
  $("#callTeam").addEventListener("click", () => {
    const team = $("#teamCall").value; if (!team) return;
    const people = (S.ov ? S.ov.workers : []).filter(w => (w.profile.team || "").trim() === team);
    const link = waGroups[team];
    if (link) openUrl(link);
    ringWatches({ mode: "team", team }).then(rung => showWa(`Call team ${team}`, waIntro(people, rung), people, team));
  });
  $("#callAll").addEventListener("click", () => {
    if (!confirm("Ring ALL watches and open the WhatsApp group call?")) return;
    const people = S.ov ? S.ov.workers : [];
    if (waGroups.__all__) openUrl(waGroups.__all__);
    ringWatches({ mode: "all" }).then(rung => showWa("Call all workers", waIntro(people, rung), people, "__all__"));
  });

  let waState = { team: null, people: [] };
  function showWa(title, sub, people, team) {
    waState = { team, people };
    $("#waTitle").textContent = title;
    $("#waSub").textContent = sub;
    const link = team ? waGroups[team] : null;
    $("#waGroupBox").hidden = !link;
    if (link) $("#waOpenGroup").href = link;
    $("#waSteps").hidden = !!link;
    $(".wa-link").hidden = !team;
    $("#waLinkSummary").textContent = team === "__all__" ? "Save a WhatsApp group link for the whole site"
      : `Save a WhatsApp group link for team ${team}`;
    $("#waLinkInput").value = link || "";
    $("#waPeople").innerHTML = people.length ? people.map(w => {
      const num = waNumber(w.profile.phone);
      return `<li><div><b>${esc(nameOf(w))}</b><div class="muted">${esc(num ? "+" + num : "")}${w.online ? "" : " · watch offline"}</div></div>` +
        (num ? `<a class="btn btn-sm btn-wa" href="${esc(waChatUrl(num))}" ${IS_PHONE ? 'target="_blank" rel="noopener"' : ""}>WhatsApp</a>`
             : `<span class="nophone">No phone number</span>`) + `</li>`;
    }).join("") : `<li class="muted">No workers.</li>`;
    $("#waOpenApp").href = IS_PHONE ? "https://wa.me/" : "whatsapp://";
    if (!$("#waModal").open) $("#waModal").showModal();
  }
  $("#waClose").addEventListener("click", () => $("#waModal").close());
  $("#waCopy").addEventListener("click", () => {
    const txt = waState.people.map(w => { const n = waNumber(w.profile.phone); return `${nameOf(w)}: ${n ? "+" + n : "no number"}`; }).join("\n");
    const done = () => toast("Names and numbers copied");
    if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(txt).then(done); return; }
    // phones on http://192.168.x.x are not a "secure context": use the older copy command
    const t = document.createElement("textarea"); t.value = txt; document.body.appendChild(t);
    t.select(); try { document.execCommand("copy"); done(); } catch (e) {}
    document.body.removeChild(t);
  });
  $("#waLinkSave").addEventListener("click", async () => {
    const link = $("#waLinkInput").value.trim();
    try {
      waGroups = await postJSON("/api/whatsapp_groups", { team: waState.team, link });
      toast(link ? "Group link saved" : "Group link removed");
      showWa($("#waTitle").textContent, $("#waSub").textContent, waState.people, waState.team);
    } catch (e) { toast("Paste a WhatsApp group link (https://chat.whatsapp.com/...)"); }
  });

  // drawer: test the watch's LED + buzzer
  $$(".test-row [data-test]").forEach(b => b.addEventListener("click", async () => {
    if (!S.openIp) return;
    const w = currentWorker();
    if (w && !w.online && b.dataset.test !== "stop") { toast("Watch is offline"); return; }
    await postJSON("/api/test_alert", { ip: S.openIp, kind: b.dataset.test });
    toast({ caution: "Watch: yellow blink + tik-tik (12 s)", danger: "Watch: red blink + siren (12 s)",
            zone: "Watch: blue light + ding-dong (12 s)", call: "Watch: purple blink + phone ring (20 s)",
            stop: "Watch test stopped" }[b.dataset.test]);
  }));

  // ------------------------------------------------------------ charts
  Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
  Chart.defaults.font.size = 11;
  Chart.defaults.font.family = '"Jakarta", "Segoe UI", system-ui, sans-serif';
  Chart.defaults.font.weight = 600;
  function hatch(color) {                       // yellow / black diagonal stripes for Caution bars
    const c = document.createElement("canvas"); c.width = c.height = 10;
    const x = c.getContext("2d");
    x.fillStyle = color; x.fillRect(0, 0, 10, 10);
    x.strokeStyle = "rgba(17,17,17,.55)"; x.lineWidth = 2;
    x.beginPath(); x.moveTo(-2, 12); x.lineTo(12, -2); x.moveTo(-2, 2); x.lineTo(2, -2); x.moveTo(8, 12); x.lineTo(12, 8); x.stroke();
    return x.createPattern(c, "repeat");
  }
  function areaFill(ctx) {
    const { chart } = ctx, a = chart.chartArea; if (!a) return "transparent";
    const g = chart.ctx.createLinearGradient(0, a.top, 0, a.bottom);
    g.addColorStop(0, "rgba(255, 214, 10, .38)"); g.addColorStop(1, "rgba(255, 214, 10, 0)");
    return g;
  }
  const thresholdPlugin = {
    id: "thresholds",
    beforeDatasetsDraw(chart) {
      const { ctx, chartArea: a, scales: { y } } = chart; if (!y || !a) return;
      const yC = y.getPixelForValue(CAUTION), yD = y.getPixelForValue(DANGER);
      ctx.save();
      ctx.fillStyle = css("--caution-bg"); ctx.fillRect(a.left, Math.max(a.top, yD), a.width, Math.max(0, yC - Math.max(a.top, yD)));
      ctx.fillStyle = css("--danger-bg"); ctx.fillRect(a.left, a.top, a.width, Math.max(0, yD - a.top));
      ctx.setLineDash([4, 4]); ctx.lineWidth = 1;
      [[yC, css("--caution-dot"), CAUTION + "%"], [yD, css("--danger"), DANGER + "%"]].forEach(([py, col, lab]) => {
        if (py < a.top || py > a.bottom) return;
        ctx.strokeStyle = col; ctx.beginPath(); ctx.moveTo(a.left, py); ctx.lineTo(a.right, py); ctx.stroke();
        ctx.fillStyle = col; ctx.font = "700 10px " + Chart.defaults.font.family; ctx.fillText(lab, a.right - 30, py - 4);
      });
      ctx.restore();
    },
  };
  function lineOptions() {
    const grid = css("--line"), tick = css("--muted");
    return {
      responsive: true, maintainAspectRatio: false, animation: false, parsing: false, normalized: true,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      scales: {
        x: { type: "linear", grid: { color: grid }, ticks: { color: tick, maxTicksLimit: 7, callback: function (v) { return (this.max - this.min) < 900 ? fmtTime(v) : fmtHM(v); } } },
        y: { min: 0, suggestedMax: 130, grid: { color: grid }, ticks: { color: tick, callback: v => v + "%" } },
      },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { title: it => fmtTime(it[0].parsed.x), label: it => ` HSI ${it.parsed.y.toFixed(1)}%` } },
      },
    };
  }
  function hsiDataset() {
    return {
      data: [], borderWidth: 2.5, pointRadius: 0, pointHoverRadius: 5, pointHoverBackgroundColor: "#111",
      pointHoverBorderColor: "#ffd60a", pointHoverBorderWidth: 2, tension: 0.35, fill: "origin", backgroundColor: areaFill,
      segment: { borderColor: c => levelColor(levelOf(Math.max(c.p0.parsed.y, c.p1.parsed.y))) },
      borderColor: css("--safe"),
    };
  }
  const fleetChart = new Chart($("#fleetChart"), { type: "line", data: { datasets: [hsiDataset()] }, options: lineOptions(), plugins: [thresholdPlugin] });
  const workerChart = new Chart($("#workerChart"), { type: "line", data: { datasets: [hsiDataset()] }, options: lineOptions(), plugins: [thresholdPlugin] });
  // ---- mouse-wheel zoom on the time axis, drag to move, double-click to reset
  function addZoom(ch) {
    const cv = ch.canvas, box = cv.parentElement;
    const chip = document.createElement("button");
    chip.className = "zoom-reset"; chip.textContent = "Reset zoom"; chip.hidden = true;
    box.style.position = "relative"; box.appendChild(chip);
    const hint = document.createElement("span"); hint.className = "zoom-hint"; hint.textContent = "Scroll to zoom · drag to move · double-click to reset";
    box.appendChild(hint);
    const full = () => { const d = ch.data.datasets[0].data; return d.length ? [d[0].x, d[d.length - 1].x] : null; };
    const apply = (mn, mx) => {
      const f = full(); if (!f) return;
      if (mx - mn < 20) { const c = (mn + mx) / 2; mn = c - 10; mx = c + 10; }      // 20 s closest
      if (mn <= f[0] && mx >= f[1]) { reset(); return; }
      ch._zoom = [mn, mx]; ch.options.scales.x.min = mn; ch.options.scales.x.max = mx;
      chip.hidden = false; ch.update("none");
    };
    const reset = () => { ch._zoom = null; delete ch.options.scales.x.min; delete ch.options.scales.x.max; chip.hidden = true; ch.update("none"); };
    ch._reapplyZoom = () => { if (ch._zoom) { ch.options.scales.x.min = ch._zoom[0]; ch.options.scales.x.max = ch._zoom[1]; } };
    cv.addEventListener("wheel", e => {
      const x = ch.scales.x; if (!x || !full()) return;
      e.preventDefault();
      const at = x.getValueForPixel(e.offsetX), k = e.deltaY < 0 ? 0.8 : 1.25;
      apply(at - (at - x.min) * k, at + (x.max - at) * k);
    }, { passive: false });
    let drag = null;
    cv.addEventListener("pointerdown", e => { if (ch._zoom) { drag = { x: e.clientX, mn: ch.scales.x.min, mx: ch.scales.x.max }; cv.setPointerCapture(e.pointerId); cv.style.cursor = "grabbing"; } });
    cv.addEventListener("pointermove", e => {
      if (!drag) return;
      const x = ch.scales.x, per = (drag.mx - drag.mn) / (x.right - x.left), dv = (drag.x - e.clientX) * per;
      ch._zoom = [drag.mn + dv, drag.mx + dv]; ch._reapplyZoom(); ch.update("none");
    });
    const end = () => { drag = null; cv.style.cursor = ""; };
    cv.addEventListener("pointerup", end); cv.addEventListener("pointercancel", end);
    cv.addEventListener("dblclick", reset);
    chip.addEventListener("click", reset);
    ch._resetZoom = reset;
  }
  addZoom(fleetChart); addZoom(workerChart);
  $("#fleetWindow").addEventListener("change", () => fleetChart._resetZoom());

  const hourChart = new Chart($("#hourChart"), {
    type: "bar",
    data: { labels: [], datasets: [
      { label: "Caution", data: [], backgroundColor: hatch("#ffd60a"), borderRadius: 8, borderSkipped: false, stack: "s", maxBarThickness: 26 },
      { label: "Danger", data: [], backgroundColor: css("--danger"), borderRadius: 8, borderSkipped: false, stack: "s", maxBarThickness: 26 },
    ] },
    options: {
      responsive: true, maintainAspectRatio: false, animation: { duration: 900, easing: "easeOutQuart" },
      scales: {
        x: { stacked: true, grid: { display: false }, ticks: { color: css("--muted"), maxRotation: 0, autoSkip: true, maxTicksLimit: 12 } },
        y: { stacked: true, beginAtZero: true, suggestedMax: 10, grid: { color: css("--line") }, ticks: { color: css("--muted"), precision: 0, callback: v => v + "m" } },
      },
      plugins: { legend: { position: "bottom", labels: { color: css("--muted"), boxWidth: 10, boxHeight: 10 } },
        tooltip: { callbacks: { label: it => ` ${it.dataset.label}: ${it.parsed.y.toFixed(1)} worker-min` } } },
    },
  });
  function restyleCharts() {
    setTimeout(() => {
      [fleetChart, workerChart].forEach(ch => { const o = lineOptions(); ch.options.scales = o.scales; ch._reapplyZoom && ch._reapplyZoom(); ch.update("none"); });
      hourChart.data.datasets[0].backgroundColor = hatch("#ffd60a");
      hourChart.data.datasets[1].backgroundColor = css("--danger");
      hourChart.options.scales.x.ticks.color = css("--muted");
      hourChart.options.scales.y.ticks.color = css("--muted");
      hourChart.options.scales.y.grid.color = css("--line");
      hourChart.options.plugins.legend.labels.color = css("--muted");
      hourChart.update("none");
    }, 30);
  }
  function downsample(rows, maxPts) {
    if (rows.length <= maxPts) return rows.map(r => ({ x: r.t, y: r.val }));
    const step = Math.ceil(rows.length / maxPts), out = [];
    for (let i = 0; i < rows.length; i += step) {
      let best = rows[i];
      for (let j = i; j < Math.min(i + step, rows.length); j++) if (rows[j].val > best.val) best = rows[j];
      out.push({ x: best.t, y: best.val });   // keep the peak of each bucket so alerts are not hidden
    }
    return out;
  }

  async function loadFleet() {
    const w = $("#fleetWindow").value;
    try {
      const rows = await api("/api/history?seconds=" + w);
      const today0 = new Date(); today0.setHours(0, 0, 0, 0);
      const rr = w === "all" ? rows.filter(r => r.t >= today0 / 1000) : rows;
      fleetChart.data.datasets[0].data = downsample(rr, 600);
      fleetChart.update("none");
    } catch (e) {}
  }
  $("#fleetWindow").addEventListener("change", loadFleet);

  async function loadStats() {
    try {
      S.stats = await api("/api/stats");
      const ph = S.stats.per_hour;
      const used = ph.filter(h => h.caution_min || h.danger_min).map(h => h.hour);
      const nowH = new Date().getHours();
      const lo = Math.min(6, ...used, nowH), hi = Math.max(18, ...used, nowH);
      const slice = ph.filter(h => h.hour >= lo && h.hour <= hi);
      hourChart.data.labels = slice.map(h => String(h.hour).padStart(2, "0") + ":00");
      hourChart.data.datasets[0].data = slice.map(h => h.caution_min);
      hourChart.data.datasets[1].data = slice.map(h => h.danger_min);
      hourChart.update("none");
      const rows = S.stats.workers;
      $("#exposureBody").innerHTML = rows.length ? rows.map(w => `<tr data-ip="${esc(w.ip)}">
          <td>${esc(w.name)}${w.team ? `<div class="muted small">${esc(w.team)}</div>` : ""}</td>
          <td class="${w.caution_s ? "c" : ""}">${dur(w.caution_s)}</td>
          <td class="${w.danger_s ? "d" : ""}">${dur(w.danger_s)}</td>
          <td>${w.max_hsi}%</td>
          <td>${fmtDist(w.distance_m)}</td></tr>`).join("") : `<tr><td colspan="5" class="empty">No data yet today.</td></tr>`;
      if (map.hasLayer(hotLayer)) drawHotspots();
    } catch (e) {}
  }
  $("#exposureBody").addEventListener("click", e => { const tr = e.target.closest("tr[data-ip]"); if (tr) openWorker(tr.dataset.ip); });

  // ------------------------------------------------------------ worker drawer (4.8.2)
  let trailMap = null, trailLayer = null;
  function currentWorker() { return S.ov && S.ov.workers.find(w => w.ip === S.openIp); }

  function openWorker(ip) {
    S.openIp = ip; S.lastListHtml = "";
    $("#drawer").classList.add("open"); $("#drawer").setAttribute("aria-hidden", "false");
    $("#scrim").hidden = false;
    renderDrawerLive(); setTab(S.drawerTab);
    loadWorkerHistory(); loadWorkerEvents(); fillProfile();
    clearInterval(openWorker._t);
    openWorker._t = setInterval(() => { loadWorkerHistory(); if (S.drawerTab === "events") loadWorkerEvents(); }, 5000);
  }
  function closeDrawer() {
    S.openIp = null; S.lastListHtml = "";
    $("#drawer").classList.remove("open"); $("#drawer").setAttribute("aria-hidden", "true");
    $("#scrim").hidden = true; clearInterval(openWorker._t);
    if (S.ov) renderList(S.ov.workers);
  }
  $("#dClose").addEventListener("click", closeDrawer);
  $("#scrim").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", e => { if (e.key === "Escape" && S.openIp) closeDrawer(); });

  $$(".tab").forEach(t => t.addEventListener("click", () => setTab(t.dataset.tab)));
  function setTab(name) {
    S.drawerTab = name;
    $$(".tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
    $$(".tab-pane").forEach(p => p.hidden = p.dataset.pane !== name);
    if (name === "trail") { initTrail(); loadWorkerHistory(); }
    if (name === "events") loadWorkerEvents();
    if (name === "live") setTimeout(() => workerChart.resize(), 30);
  }

  function renderDrawerLive() {
    const w = currentWorker(); if (!w) return;
    const lvl = w.online ? w.level : "offline";
    const av = $("#dAvatar"); av.innerHTML = avatarHtml(w); av.style.setProperty("--lvl", levelColor(lvl));
    $("#dName").textContent = nameOf(w);
    $("#dMeta").textContent = metaOf(w) + (w.profile.worker_id || w.profile.team ? " · " + w.ip : "");
    $("#dStatus").dataset.level = lvl;
    $("#dHsi").textContent = w.online ? w.hsi.toFixed(0) : "--";
    $("#dLevel").textContent = sosActive(w) ? "SOS / " + LEVEL_TEXT[lvl] : LEVEL_TEXT[lvl];
    $("#dAdvice").textContent = ADVICE[lvl];
    const bar = $("#dBar"); bar.style.width = Math.min(100, (w.hsi / 150) * 100) + "%"; bar.style.background = levelColor(lvl);
    $("#dTemp").textContent = w.temp == null ? "--" : Number(w.temp).toFixed(1) + " °C";
    $("#dWork").textContent = w.work_class ? w.work_class[0].toUpperCase() + w.work_class.slice(1) : "--";
    $("#dWbgt").textContent = w.wbgt_risk ? LEVEL_TEXT[w.wbgt_risk] + (S.ov.station.wbgt != null ? ` (WBGT ${S.ov.station.wbgt}°)` : "") : "--";
    $("#dSeen").textContent = ago(w.last_seen, S.ov.now);
    $("#dLoc").textContent = w.lat && w.lng ? `${w.lat.toFixed(5)}, ${w.lng.toFixed(5)}` : "No GPS fix";
    $("#dSos").textContent = w.emergency_count || 0;
    $("#dWalk").textContent = fmtDist(walkedToday(w.ip));
    $("#dCall").disabled = !w.online && !waNumber(w.profile.phone);
    $("#dCsv").href = "/api/export_csv?ip=" + encodeURIComponent(w.ip);
    const ph = (w.profile.phone || "").trim();
    $("#dPhone").hidden = !ph; if (ph) { $("#dPhone").href = "tel:" + ph.replace(/[^\d+]/g, ""); $("#dPhone").textContent = "Phone " + ph; }
  }
  $("#dCall").addEventListener("click", () => S.openIp && callIps([S.openIp]));
  $("#dLocate").addEventListener("click", () => S.openIp && locate(S.openIp));
  function locate(ip) {
    const m = markers[ip];
    closeDrawer();
    goSection("map");                                   // always jump to the site map
    setTimeout(() => map.invalidateSize(), 60);
    if (!m) { toast("No GPS fix for this worker yet: showing the site map"); return; }
    setTimeout(() => { map.setView(m.getLatLng(), 19); m.openTooltip(); }, 450);
  }

  async function loadWorkerHistory() {
    const ip = S.openIp; if (!ip) return;
    const win = $("#dWindow").value;
    let rows = [];
    try { rows = await api(`/api/worker_history?ip=${encodeURIComponent(ip)}&seconds=${win}`); } catch (e) { return; }
    if (ip !== S.openIp) return;
    if (win === "all") { const d = new Date(); d.setHours(0, 0, 0, 0); rows = rows.filter(r => r.t >= d / 1000); }
    workerChart.data.datasets[0].data = downsample(rows, 500);
    workerChart.update("none");
    // time in each level for the window (gaps over 5 s are not counted)
    const tot = { safe: 0, caution: 0, danger: 0 }; let prev = null;
    rows.forEach(r => { const dt = prev == null ? 1 : Math.max(0, Math.min(5, r.t - prev)); prev = r.t; tot[levelOf(r.val)] += dt; });
    const all = tot.safe + tot.caution + tot.danger;
    $("#dSplit").innerHTML = all ? ["safe", "caution", "danger"].filter(k => tot[k]).map(k =>
      `<div class="ts-${k}" style="flex:${tot[k]}" title="${LEVEL_TEXT[k]}: ${dur(tot[k])}">${tot[k] / all > 0.12 ? LEVEL_TEXT[k] + " " + dur(tot[k]) : ""}</div>`).join("")
      : `<div class="muted small" style="color:var(--muted)">No readings in this window.</div>`;
    if (S.drawerTab === "trail") drawTrail(rows);
  }
  $("#dWindow").addEventListener("change", loadWorkerHistory);

  function initTrail() {
    if (trailMap) { setTimeout(() => trailMap.invalidateSize(), 50); return; }
    trailMap = L.map("trailMap", { zoomControl: true }).setView(map.getCenter(), map.getZoom());
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 20, maxNativeZoom: 19, className: "street-tiles", attribution: "© OpenStreetMap" }).addTo(trailMap);
    trailLayer = L.layerGroup().addTo(trailMap);
    setTimeout(() => trailMap.invalidateSize(), 80);
  }
  function drawTrail(rows) {
    if (!trailMap) return;
    trailLayer.clearLayers();
    const pts = rows.filter(r => r.lat && r.lng);
    if (!pts.length) { $("#trailInfo").textContent = "No GPS positions in this window."; return; }
    let seg = [], segLvl = levelOf(pts[0].val);
    const flush = () => { if (seg.length > 1) L.polyline(seg, { color: levelColor(segLvl), weight: 4, opacity: 0.9 }).addTo(trailLayer); };
    pts.forEach(r => {
      const l = levelOf(r.val), p = [r.lat, r.lng];
      if (l !== segLvl) { seg.push(p); flush(); seg = [p]; segLvl = l; } else seg.push(p);
    });
    flush();
    L.circleMarker([pts[0].lat, pts[0].lng], { radius: 6, color: "#fff", weight: 2, fillColor: css("--muted"), fillOpacity: 1 }).bindTooltip("Start " + fmtHM(pts[0].t)).addTo(trailLayer);
    const last = pts[pts.length - 1];
    L.circleMarker([last.lat, last.lng], { radius: 8, color: "#fff", weight: 2, fillColor: levelColor(levelOf(last.val)), fillOpacity: 1 }).bindTooltip("Now " + fmtHM(last.t)).addTo(trailLayer);
    const b = L.latLngBounds(pts.map(r => [r.lat, r.lng]));
    if (!drawTrail._fitFor || drawTrail._fitFor !== S.openIp) { trailMap.fitBounds(b.pad(0.2), { maxZoom: 19 }); drawTrail._fitFor = S.openIp; }
    $("#trailInfo").textContent = `Walked ${fmtDist(walkedMeters(pts))} · ${pts.length} GPS points · ${fmtHM(pts[0].t)} to ${fmtHM(last.t)}` +
      " (indoors GPS drifts, so distance reads a bit high)";
  }

  async function loadWorkerEvents() {
    const ip = S.openIp; if (!ip) return;
    try {
      const evs = await api(`/api/events?ip=${encodeURIComponent(ip)}&limit=200`);
      if (ip !== S.openIp) return;
      $("#dFeed").innerHTML = evs.length ? evs.map(e => evHtml(e, false)).join("") : `<li class="empty">No events for this worker yet.</li>`;
    } catch (e) {}
  }

  // profile form
  let profPic = "";
  async function fillProfile() {
    const ip = S.openIp; if (!ip) return;
    let p = {};
    try { p = await api("/api/profile?ip=" + encodeURIComponent(ip)); } catch (e) {}
    if (ip !== S.openIp) return;
    $("#pName").value = p.name || ""; $("#pId").value = p.worker_id || ""; $("#pTeam").value = p.team || "";
    $("#pPos").value = p.position || ""; $("#pPhone").value = p.phone || ""; $("#pSex").value = p.sex || "Male";
    $("#pAge").value = p.age || ""; $("#pWeight").value = p.weight || "";
    let h = parseFloat(p.height); if (h && h < 3) h = h * 100;   // old profiles stored metres
    $("#pHeight").value = h || ""; $("#pAct").value = p.activity || "1.9";
    profPic = p.pic || ""; showPic(); $("#pMsg").textContent = "";
  }
  function showPic() {
    const w = currentWorker() || { ip: S.openIp, profile: {} };
    $("#pAvatar").innerHTML = profPic ? `<img src="${profPic}" alt="">` : esc(initials(w));
  }
  $("#pFile").addEventListener("change", e => {
    const f = e.target.files[0]; if (!f) return;
    const img = new Image(), rd = new FileReader();
    rd.onload = () => { img.src = rd.result; };
    img.onload = () => {   // shrink to 200 px so profiles stay small
      const s = 200, c = document.createElement("canvas"); c.width = c.height = s;
      const k = Math.max(s / img.width, s / img.height), w = img.width * k, h = img.height * k;
      c.getContext("2d").drawImage(img, (s - w) / 2, (s - h) / 2, w, h);
      profPic = c.toDataURL("image/jpeg", 0.85); showPic();
    };
    rd.readAsDataURL(f); e.target.value = "";
  });
  $("#pRemovePic").addEventListener("click", () => { profPic = ""; showPic(); });
  $("#profileForm").addEventListener("submit", async e => {
    e.preventDefault();
    const profile = {
      name: $("#pName").value.trim(), worker_id: $("#pId").value.trim(), team: $("#pTeam").value.trim(),
      position: $("#pPos").value.trim(), phone: $("#pPhone").value.trim(), sex: $("#pSex").value,
      age: $("#pAge").value, weight: $("#pWeight").value, height: $("#pHeight").value,
      activity: $("#pAct").value, pic: profPic,
    };
    try {
      await postJSON("/api/profile", { ip: S.openIp, profile });
      $("#pMsg").textContent = "Saved. HSI now uses this profile."; renderTeams._k = null; poll();
    } catch (err) { $("#pMsg").textContent = "Could not save the profile."; }
  });
  $("#pDelete").addEventListener("click", async () => {
    if (!confirm("Delete this worker's profile? Their readings stay in the data files.")) return;
    await postJSON("/api/profile", { ip: S.openIp }, "DELETE");
    toast("Profile deleted"); fillProfile(); poll();
  });

  // ------------------------------------------------------------ environment modal
  $("#envCard").addEventListener("click", () => {
    const s = S.ov ? S.ov.station : {};
    $("#mTa").value = s.Ta != null ? s.Ta.toFixed(1) : ""; $("#mRH").value = s.RH != null ? s.RH.toFixed(0) : "";
    $("#mTg").value = s.Tg; $("#mVa").value = s.Va;
    $("#envModalState").textContent = s.sensor_age == null ? "No data from the base-station sensor yet: Ta and RH are default values."
      : s.stale ? `Base station last reported ${dur(s.sensor_age)} ago (stale).` : "Base station is reporting live.";
    $("#envModal").showModal();
  });
  $("#envModal").addEventListener("close", async () => {
    if ($("#envModal").returnValue !== "save") return;
    await postJSON("/api/station", { Tg: $("#mTg").value, Va: $("#mVa").value });
    toast("Environment updated: HSI recalculates on the next readings"); poll();
  });

  // ------------------------------------------------------------ export data
  async function loadExport() {
    try {
      const d = await api("/api/export/days");
      const day = $("#xDay"), wk = $("#xWorker"), dv = day.value, wv = wk.value;
      day.innerHTML = d.days.length ? d.days.map(x => `<option value="${esc(x.date)}">${esc(x.date)}</option>`).join("")
        : `<option value="">Today</option>`;
      if (dv && d.days.some(x => x.date === dv)) day.value = dv;
      wk.innerHTML = `<option value="">All workers</option>` + d.workers.map(w => `<option value="${esc(w.ip)}">${esc(w.name)} (${esc(w.ip)})</option>`).join("");
      wk.value = wv;
      S.exportDays = d.days;
      $("#xProfilesMeta").textContent = d.workers.length + " worker" + (d.workers.length === 1 ? "" : "s");
      updateExportLinks();
    } catch (e) {}
  }
  function updateExportLinks() {
    const day = $("#xDay").value, ip = $("#xWorker").value;
    const q = new URLSearchParams(); if (day) q.set("date", day); if (ip) q.set("ip", ip);
    $("#xReadings").href = "/api/export/readings.csv?" + q;
    $("#xEvents").href = "/api/export/events.csv?" + q;
    $("#xExposure").href = "/api/export/exposure.csv?" + (day ? "date=" + day : "");
    const info = (S.exportDays || []).find(x => x.date === day);
    $("#xReadingsMeta").textContent = info ? `${info.rows.toLocaleString()} readings · ${info.kb} KB (all workers)` : "No readings saved for this day";
  }
  $("#xDay").addEventListener("change", updateExportLinks);
  $("#xWorker").addEventListener("change", updateExportLinks);
  $$(".export-card").forEach(a => a.addEventListener("click", () => toast("Downloading " + a.querySelector("b").textContent + "…")));
  loadExport(); setInterval(loadExport, 60000);

  // ------------------------------------------------------------ polling
  let inFlight = false, failCount = 0;
  async function poll() {
    if (inFlight) return; inFlight = true;
    try {
      S.ov = await api("/api/overview"); failCount = 0; renderAll();
    } catch (e) {
      if (++failCount >= 3) { $("#siteStatus").dataset.level = "idle"; $("#siteStatusText").textContent = "Server not reachable"; }
    } finally { inFlight = false; }
  }
  poll(); loadStats(); loadFleet();
  setInterval(poll, 1500);
  setInterval(loadFleet, 10000);
  setInterval(loadStats, 30000);
  window.addEventListener("resize", () => map.invalidateSize());
})();
