import time
import threading
import json
import os
import csv
import re
import io
import math
import base64
import secrets
import sys
from datetime import datetime
from collections import deque
from functools import wraps
from flask import (Flask, request, jsonify, render_template_string, render_template,
                   Response, session, redirect, url_for)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)  # profiles / data files always live next to server.py

app = Flask(__name__)

# System State Variables
global_max_hsi = 0.0 
current_temp = 25.0 
current_lat = 0.0
current_lng = 0.0
btn_state = 0 

# Base Station Environmental Variables
station_Ta = 30.0  
station_RH = 50.0  
station_Tg = 30.0  
station_Va = 0.5   

# Multi-Device Tracking & Geofencing
active_watches = {} 
calling_watches = {} 
worker_histories = {} 
geofence_polygon = [] 
dismissed_geofence_ips = set() 

# --- PROFILE SYSTEM ---
PROFILES_FILE = "worker_profiles.json"
worker_profiles = {}

def load_profiles():
    global worker_profiles
    if os.path.exists(PROFILES_FILE):
        try:
            with open(PROFILES_FILE, 'r') as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    worker_profiles = loaded
                else:
                    worker_profiles = {}
        except:
            worker_profiles = {}

def save_profiles():
    with open(PROFILES_FILE, 'w') as f:
        json.dump(worker_profiles, f)

load_profiles() 

# --- BELDING-HATCH HSI CALCULATOR ---
VA_MIN = 0.2          # m/s, minimum air speed used in the HSI (still-air value)
VA_SMOOTH_S = 60      # station wind is averaged over ~60 s (cup gusts)


def calculate_hsi(weight, height_cm, age, act_mult, Ta, RH, Tg, Va, sex="Male", Tskin=35.0):
    try:
        # Mifflin-St Jeor BMR (kcal/day): weight in kg, height in cm, age in years.
        # Sex constant: +5 for males, -161 for females.
        sex_const = -161.0 if str(sex).strip().lower().startswith('f') else 5.0
        BMR = (10.0 * weight) + (6.25 * height_cm) - (5.0 * age) + sex_const
        M = (BMR * act_mult * 4184.0) / 86400.0
        
        # Still air is never 0 m/s around a working body (natural convection + body movement).
        # Without this floor, Va = 0 gives Emax = 0 and HSI jumps to 200%.
        Va = max(float(Va), VA_MIN)
        hc = 4.6 * math.pow(Va, 0.6)
        C_per_m2 = hc * (Tskin - Ta)
        BODY_AREA = 1.8
        C = C_per_m2 * BODY_AREA
        
        EPSILON = 0.95
        GLOBE_DIAMETER = 0.04   # our black globe is 4 cm (ISO 7726 MRT formula uses D in metres)
        
        if Va >= 1.0:
            mrt_base = math.pow(Tg + 273.15, 4.0) + ((1.1e8 * math.pow(Va, 0.6)) / (EPSILON * math.pow(GLOBE_DIAMETER, 0.4))) * (Tg - Ta)
            MRT = math.pow(abs(mrt_base), 0.25) - 273.15
        else:
            mrt_base = math.pow(Tg + 273.15, 4.0) + ((0.25e8 / EPSILON) * math.pow(abs(Tg - Ta) / GLOBE_DIAMETER, 0.25) * (Tg - Ta))
            MRT = math.pow(abs(mrt_base), 0.25) - 273.15
            
        HR = 4.4
        R_per_m2 = HR * (Tskin - MRT)
        R = R_per_m2 * BODY_AREA
        
        Pskin_mbar = 6.11 * math.exp((17.27 * Tskin) / (273.3 + Tskin))
        Pskin = Pskin_mbar * 0.1
        
        Psat_mbar = 6.11 * math.exp((17.27 * Ta) / (273.3 + Ta))
        Psat = Psat_mbar * 0.1
        
        Pa = (RH / 100.0) * Psat
        
        he = 70.0 * math.pow(Va, 0.6)
        Emax_per_m2 = he * (Pskin - Pa)
        Emax = Emax_per_m2 * BODY_AREA
        
        Ereq = M - (C + R)
        
        if Emax <= 0:
            return 200.0 
        
        HSI = (Ereq / Emax) * 100.0
        return max(0.0, min(HSI, 250.0)) 
        
    except Exception as e:
        return 0.0

# Global Memory Bank
history_data = deque(maxlen=86400) 

def log_history():
    while True:
        history_data.append({
            "t": int(time.time()),
            "val": global_max_hsi
        })
        time.sleep(1)

threading.Thread(target=log_history, daemon=True).start()

def is_point_in_polygon(lat, lng, poly):
    if len(poly) < 3: return True
    x, y = lat, lng
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i][0], poly[i][1]
        xj, yj = poly[j][0], poly[j][1]
        intersect = ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi)
        if intersect: inside = not inside
        j = i
    return inside


# =====================================================================
# DASHBOARD CORE (research proposal v3, sections 4.3.1, 4.3.2 and 4.8)
# =====================================================================
# Alert levels used by the watch and the dashboard (Table 4: Green / Yellow / Red).
HSI_CAUTION = 90.0     # Yellow from here
HSI_DANGER = 100.0     # Red above this (sweat evaporation can no longer keep up)
ONLINE_TIMEOUT_S = 30  # a watch is "online" if it posted within this time
STATION_STALE_S = 30   # station data older than this is flagged as stale (section 4.3.1)

DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
EVENTS_FILE = os.path.join(DATA_DIR, "events.jsonl")
CONFIG_FILE = os.path.join(BASE_DIR, "dashboard_config.json")

CALL_RING_S = 20           # a dashboard call rings the watch (purple + buzzer) for this long
ALERT_TEST_S = 12          # "Test alert" button: how long the fake HSI is sent to the watch
alert_tests = {}           # ip -> (fake_hsi, until_ts)
zone_tests = {}            # ip -> until_ts: pretend the watch left the safe zone
ZONE_CONFIRM_READINGS = 3  # GPS must be outside (or back inside) this many readings in a row
zone_streak = {}           # ip -> (raw_outside, count, confirmed_outside)
GEOFENCE_FILE = os.path.join(DATA_DIR, "geofence.json")
if os.path.exists(GEOFENCE_FILE):
    try:
        with open(GEOFENCE_FILE, encoding="utf-8") as _f:
            geofence_polygon = json.load(_f)
    except Exception:
        pass

state_lock = threading.RLock()
worker_state = {}          # ip -> live state, kept even when the watch goes offline
event_log = deque(maxlen=2000)
station_sensor_last_seen = 0  # last time the base-station ESP32 posted Ta/RH


def load_config():
    cfg = {"password": "", "site_name": "Work Site", "whatsapp_groups": {}}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    else:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    return cfg


def load_secret_key():
    path = os.path.join(DATA_DIR, "secret.key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


dashboard_config = load_config()
app.secret_key = load_secret_key()


def hsi_level(hsi):
    if hsi > HSI_DANGER:
        return "danger"
    if hsi >= HSI_CAUTION:
        return "caution"
    return "safe"


def work_class(act_mult):
    """Map the profile activity multiplier to the Table 3 workload class."""
    try:
        a = float(act_mult)
    except (TypeError, ValueError):
        a = 1.9
    if a <= 1.375:
        return "light"
    if a <= 1.55:
        return "moderate"
    return "heavy"


def estimate_wbgt(Ta, RH, Tg):
    """Outdoor WBGT = 0.7 Tnw + 0.2 Tg + 0.1 Ta.
    Tnw is approximated by the psychrometric wet-bulb temperature (Stull 2011),
    because the system has no natural wet-bulb sensor. Treat as an estimate."""
    try:
        T, rh = float(Ta), max(1.0, min(99.0, float(RH)))
        Tw = (T * math.atan(0.151977 * math.sqrt(rh + 8.313659)) + math.atan(T + rh)
              - math.atan(rh - 1.676331) + 0.00391838 * rh ** 1.5 * math.atan(0.023101 * rh)
              - 4.686035)
        return round(0.7 * Tw + 0.2 * float(Tg) + 0.1 * T, 1)
    except Exception:
        return None


# Table 3: Combined WBGT / Workload Risk Classification
WBGT_TABLE = [  # (upper WBGT limit, light, moderate, heavy)
    (26.0, "safe", "safe", "safe"),
    (28.0, "safe", "safe", "caution"),
    (29.5, "safe", "caution", "caution"),
    (31.0, "caution", "caution", "danger"),
    (32.5, "caution", "danger", "danger"),
    (999.0, "danger", "danger", "danger"),
]


def wbgt_risk(wbgt, wclass):
    if wbgt is None:
        return None
    col = {"light": 1, "moderate": 2, "heavy": 3}.get(wclass, 3)
    for row in WBGT_TABLE:
        if wbgt <= row[0]:
            return row[col]
    return "danger"


def add_event(ip, kind, text, level=None, ts=None):
    ev = {"t": int(ts or time.time()), "ip": ip, "kind": kind, "text": text, "level": level}
    with state_lock:
        event_log.append(ev)
    try:
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev) + "\n")
    except Exception:
        pass
    return ev


def readings_file(ts=None):
    day = datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d")
    return os.path.join(DATA_DIR, f"readings_{day}.csv")


def save_reading(ip, row):
    path = readings_file(row["t"])
    new = not os.path.exists(path)
    try:
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["t", "ip", "temp", "hsi", "level", "lat", "lng", "btn"])
            w.writerow([row["t"], ip, row.get("temp", 0), round(row.get("val", 0), 2),
                        hsi_level(row.get("val", 0)), row.get("lat", 0), row.get("lng", 0),
                        row.get("btn", 0)])
    except Exception:
        pass


def load_today():
    """Reload today's readings and recent events after a server restart."""
    path = readings_file()
    if os.path.exists(path):
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    ip = r["ip"]
                    worker_histories.setdefault(ip, deque(maxlen=86400)).append({
                        "t": int(r["t"]), "temp": float(r["temp"]), "val": float(r["hsi"]),
                        "lat": float(r["lat"]), "lng": float(r["lng"])})
        except Exception:
            pass
    if os.path.exists(EVENTS_FILE):
        try:
            with open(EVENTS_FILE, encoding="utf-8") as f:
                for line in deque(f, maxlen=2000):
                    event_log.append(json.loads(line))
        except Exception:
            pass


def worker_label(ip):
    p = worker_profiles.get(ip, {}) if isinstance(worker_profiles.get(ip), dict) else {}
    return p.get("name") or p.get("worker_id") or ip


def update_worker_state(ip, temp, lat, lng, btn, hsi, geo, now):
    """Keep live state per worker and log events (section 4.8.2 event log)."""
    level = hsi_level(hsi)
    with state_lock:
        st = worker_state.get(ip)
        was_offline = (st is None) or (now - st.get("last_seen", 0) > ONLINE_TIMEOUT_S)
        if st is None:
            st = worker_state[ip] = {"level": "safe", "btn": 0, "geo": 0,
                                     "first_seen": now, "emergency_count": 0}
        prev_level, prev_btn, prev_geo = st["level"], st["btn"], st["geo"]
        st.update({"temp": temp, "lat": lat, "lng": lng, "btn": btn, "hsi": hsi,
                   "level": level, "geo": geo, "last_seen": now})
    name = worker_label(ip)
    if was_offline:
        add_event(ip, "online", f"{name} connected", ts=now)
    if btn and not prev_btn:
        with state_lock:
            st["emergency_count"] += 1
            st["last_emergency"] = now
        add_event(ip, "emergency", f"{name} pressed the EMERGENCY button", "danger", now)
    if level != prev_level:
        test = " [TEST]" if ip in alert_tests else ""
        add_event(ip, "level", f"{name}: {prev_level.upper()} -> {level.upper()} (HSI {hsi:.0f}%){test}",
                  level, now)
    if geo and not prev_geo:
        test = " [TEST]" if ip in zone_tests else ""
        add_event(ip, "geofence", f"{name} left the safe zone{test}", "caution", now)
    elif prev_geo and not geo:
        test = " [TEST]" if ip in zone_tests else ""
        add_event(ip, "geofence", f"{name} is back inside the safe zone{test}", "safe", now)

# ==========================================
# BASE STATION INTERFACE HTML
# ==========================================
STATION_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <title>HEATGUARD — Base Station Config</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0b1120; color: #eef2ff; margin: 0; padding: 40px 20px; display: flex; justify-content: center; }
    .container { background: #111827; border: 1px solid #263247; border-radius: 16px; padding: 30px; width: 100%; max-width: 500px; box-shadow: 0 10px 35px rgba(0,0,0,0.3); }
    h2 { margin: 0 0 5px; color: #3b82f6; font-weight: 800; }
    p { margin: 0 0 25px; color: #94a3b8; font-size: 14px; }
    .sensor-box { background: #172033; padding: 15px; border-radius: 12px; margin-bottom: 25px; border: 1px solid #263247; display: flex; justify-content: space-between; }
    .sensor-val { text-align: center; width: 50%; }
    .sensor-val h3 { margin: 0; font-size: 28px; color: #10b981; }
    .sensor-val span { font-size: 11px; color: #94a3b8; text-transform: uppercase; font-weight: bold; letter-spacing: 1px; }
    label { display: block; font-size: 12px; font-weight: bold; color: #94a3b8; margin-bottom: 8px; text-transform: uppercase; }
    input { width: 100%; background: #0b1120; border: 1px solid #263247; color: #fff; padding: 12px; border-radius: 8px; margin-bottom: 20px; box-sizing: border-box; font-size: 16px; }
    button { width: 100%; background: #2563eb; color: #fff; border: none; padding: 14px; border-radius: 8px; font-size: 16px; font-weight: bold; cursor: pointer; transition: 0.2s; }
    button:hover { background: #1d4ed8; }
  </style>
</head>
<body>
  <div class="container">
    <h2>Base Station Control</h2>
    <p>Live ESP32 telemetry & Manual environmental overrides</p>
    
    <div class="sensor-box">
      <div class="sensor-val">
        <h3 id="liveTa">--.-°C</h3>
        <span>Air Temp (Ta)</span>
      </div>
      <div style="width: 1px; background: #263247;"></div>
      <div class="sensor-val">
        <h3 id="liveRh">--.-%</h3>
        <span>Rel. Humidity (RH)</span>
      </div>
    </div>

    <label>Globe Temperature Tg (°C)</label>
    <input type="number" id="inputTg" step="0.1" placeholder="e.g. 30.5">
    
    <label>Air Velocity Va (m/s)</label>
    <input type="number" id="inputVa" step="0.1" placeholder="e.g. 0.5">

    <button onclick="updateStation()">Sync Station Data</button>
  </div>

  <script>
    function fetchStation() {
      fetch('/api/station')
        .then(res => res.json())
        .then(data => {
          document.getElementById('liveTa').innerText = data.Ta.toFixed(1) + '°C';
          document.getElementById('liveRh').innerText = data.RH.toFixed(1) + '%';
          if (!document.getElementById('inputTg').value) document.getElementById('inputTg').value = data.Tg;
          if (!document.getElementById('inputVa').value) document.getElementById('inputVa').value = data.Va;
        });
    }
    
    function updateStation() {
      fetch('/api/station', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          Tg: document.getElementById('inputTg').value,
          Va: document.getElementById('inputVa').value
        })
      }).then(() => alert("Station parameters updated!"));
    }
    
    setInterval(fetchStation, 2000);
    fetchStation();
  </script>
</body>
</html>
"""

# ==========================================
# MAIN DASHBOARD INTERFACE HTML
# ==========================================
HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <title>HEATGUARD — Worker Safety Command Center</title>
  
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet.draw/1.0.4/leaflet.draw.css" />
  <script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet.draw/1.0.4/leaflet.draw.js"></script>
  
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/hammerjs@2.0.8"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-plugin-zoom@2.0.1/dist/chartjs-plugin-zoom.min.js"></script>

  <style>

        :root {
          --bg: #f5f7fb;
          --surface: #ffffff;
          --surface-2: #f8fafc;
          --text: #172033;
          --muted: #718096;
          --line: #e5eaf1;
          --primary: #2563eb;
          --primary-2: #1d4ed8;
          --success: #16a34a;
          --warning: #d97706;
          --danger: #dc2626;
          --purple: #7c3aed;
          --shadow: 0 8px 30px rgba(15, 23, 42, .07);
          --shadow-lg: 0 18px 55px rgba(15, 23, 42, .12);
          --radius: 16px;
        }

        * { box-sizing: border-box; }

        html { scroll-behavior: smooth; }

        body {
          margin: 0;
          min-height: 100vh;
          font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
          background:
            radial-gradient(circle at 0% 0%, rgba(37,99,235,.08), transparent 28%),
            var(--bg);
          color: var(--text);
          user-select: none;
          transition: background .25s ease, color .25s ease;
        }

        body.dark-mode {
          --bg: #0b1120;
          --surface: #111827;
          --surface-2: #172033;
          --text: #eef2ff;
          --muted: #94a3b8;
          --line: #263247;
          --shadow: 0 10px 35px rgba(0,0,0,.22);
          --shadow-lg: 0 18px 60px rgba(0,0,0,.35);
        }

        button, input, select { font: inherit; }

        button {
          border: 0;
          cursor: pointer;
          transition: transform .15s ease, box-shadow .15s ease, opacity .15s ease, background .15s ease;
        }

        button:hover { transform: translateY(-1px); }
        button:active { transform: translateY(0); }

        input, select {
          width: 100%;
          border: 1px solid var(--line);
          border-radius: 10px;
          padding: 11px 12px;
          background: var(--surface);
          color: var(--text);
          outline: none;
          transition: border .15s ease, box-shadow .15s ease;
        }

        input:focus, select:focus {
          border-color: rgba(37,99,235,.7);
          box-shadow: 0 0 0 3px rgba(37,99,235,.12);
        }

        .topbar-clock {
          display:flex; align-items:center; gap:7px; color:var(--muted); font-size:11px; font-weight:700;
          padding:8px 11px; border:1px solid var(--line); border-radius:10px; background:var(--surface);
        }
        .topbar-clock strong { color:var(--text); font-variant-numeric:tabular-nums; }
        .dashboard-strip { display:grid; grid-template-columns:1.4fr 1fr 1fr 1fr; gap:14px; margin-bottom:16px; }
        .info-card { background:var(--surface); border:1px solid var(--line); border-radius:14px; padding:14px 16px; box-shadow:var(--shadow); }
        .info-label { color:var(--muted); font-size:10px; font-weight:800; text-transform:uppercase; letter-spacing:.08em; }
        .info-main { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-top:7px; }
        .info-value { font-size:18px; font-weight:850; letter-spacing:-.02em; }
        .info-sub { color:var(--muted); font-size:10px; margin-top:4px; }
        .signal-dot { width:9px; height:9px; border-radius:50%; background:var(--success); box-shadow:0 0 0 4px rgba(22,163,74,.10); }
        .signal-dot.warn { background:var(--warning); box-shadow:0 0 0 4px rgba(217,119,6,.10); }
        .signal-dot.danger { background:var(--danger); box-shadow:0 0 0 4px rgba(220,38,38,.10); }
        .sidebar-tools { display:flex; gap:8px; margin:12px 0; }
        .sidebar-tools input { padding:9px 10px; font-size:11px; }
        .status-legend { display:flex; flex-wrap:wrap; gap:7px; margin-top:12px; }
        .legend-item { display:flex; align-items:center; gap:5px; color:var(--muted); font-size:9px; font-weight:700; }
        .legend-dot { width:7px; height:7px; border-radius:50%; background:var(--success); }
        .legend-dot.yellow { background:var(--warning); } .legend-dot.red { background:var(--danger); } .legend-dot.purple { background:var(--purple); }
        @media (max-width: 1050px) { .dashboard-strip { grid-template-columns:1fr 1fr; } }
        @media (max-width: 650px) { .dashboard-strip { grid-template-columns:1fr; } .topbar-clock { display:none; } }

        .app-shell {
          width: min(1500px, calc(100% - 40px));
          margin: 0 auto;
          padding: 24px 0 40px;
        }

        .topbar {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 20px;
          margin-bottom: 18px;
        }

        .brand {
          display: flex;
          align-items: center;
          gap: 13px;
        }

        .brand-mark {
          width: 48px;
          height: 48px;
          display: grid;
          place-items: center;
          border-radius: 14px;
          color: #fff;
          background: linear-gradient(145deg, #2563eb, #0ea5e9);
          box-shadow: 0 9px 24px rgba(37,99,235,.25);
          flex-shrink: 0;
        }

        .brand-name {
          margin: 0;
          font-size: 19px;
          font-weight: 800;
          letter-spacing: -.02em;
        }

        .brand-subtitle {
          margin: 3px 0 0;
          color: var(--muted);
          font-size: 12px;
          font-weight: 600;
        }

        .topbar-actions {
          display: flex;
          align-items: center;
          gap: 10px;
        }

        .live-pill {
          display: inline-flex;
          align-items: center;
          gap: 7px;
          padding: 8px 11px;
          border: 1px solid rgba(22,163,74,.18);
          border-radius: 999px;
          background: rgba(22,163,74,.08);
          color: var(--success);
          font-size: 12px;
          font-weight: 800;
        }

        .live-dot {
          width: 7px;
          height: 7px;
          border-radius: 50%;
          background: currentColor;
          box-shadow: 0 0 0 4px rgba(22,163,74,.10);
        }

        .theme-switch-wrapper {
          position: static;
          z-index: 1000;
          display: flex;
          align-items: center;
        }

        .theme-switch {
          display: inline-block;
          width: 52px;
          height: 30px;
          position: relative;
        }

        .theme-switch input { display: none; }

        .slider {
          position: absolute;
          inset: 0;
          background: var(--surface-2);
          border: 1px solid var(--line);
          border-radius: 999px;
          cursor: pointer;
          transition: .25s ease;
        }

        .slider:before {
          position: absolute;
          content: "☀";
          font-size: 13px;
          display: grid;
          place-items: center;
          height: 24px;
          width: 24px;
          left: 2px;
          top: 2px;
          color: #f59e0b;
          background: var(--surface);
          border-radius: 50%;
          transition: .25s ease;
          box-shadow: 0 2px 7px rgba(0,0,0,.12);
        }

        input:checked + .slider:before {
          transform: translateX(22px);
          content: "☾";
          color: #93c5fd;
        }

        .unlock-msg {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          margin: 0 0 18px;
          padding: 12px 15px;
          border: 1px solid #fde68a;
          border-radius: 12px;
          background: #fffbeb;
          color: #92400e;
          font-size: 13px;
          font-weight: 700;
          cursor: pointer;
          box-shadow: 0 4px 14px rgba(146,64,14,.05);
        }

        body.dark-mode .unlock-msg {
          background: #2a2110;
          border-color: #5c4814;
          color: #fbbf24;
        }

        .dashboard-wrapper {
          display: grid;
          grid-template-columns: 310px minmax(0, 1fr);
          gap: 18px;
          align-items: start;
        }

        .sidebar {
          position: sticky;
          top: 18px;
          min-height: 620px;
        }

        .main-content {
          min-width: 0;
          display: flex;
          flex-direction: column;
          gap: 18px;
        }

        .grid {
          display: grid;
          grid-template-columns: 1fr; /* Full width for the map */
          gap: 18px;
        }

        .box {
          background: var(--surface);
          border: 1px solid var(--line);
          border-radius: var(--radius);
          box-shadow: var(--shadow);
          position: relative;
          text-align: left;
          transition: background .25s ease, border .25s ease, box-shadow .25s ease;
          overflow: hidden;
        }

        .sidebar.box { padding: 18px; }

        .panel {
          padding: 20px;
        }

        .panel-title {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          margin-bottom: 16px;
        }

        .panel-title h2,
        .panel-title h3 {
          margin: 0;
          font-size: 15px;
          letter-spacing: -.01em;
        }

        .panel-title p {
          margin: 4px 0 0;
          color: var(--muted);
          font-size: 11px;
        }

        .section-icon {
          width: 34px;
          height: 34px;
          display: grid;
          place-items: center;
          border-radius: 10px;
          background: rgba(37,99,235,.09);
          color: var(--primary);
          flex-shrink: 0;
        }

        .stat-grid {
          display: grid;
          grid-template-columns: repeat(3, 1fr);
          gap: 12px;
          margin-bottom: 18px;
        }

        .stat-card {
          padding: 15px;
          background: var(--surface);
          border: 1px solid var(--line);
          border-radius: 14px;
          box-shadow: var(--shadow);
        }

        .stat-label {
          color: var(--muted);
          font-size: 11px;
          font-weight: 700;
          text-transform: uppercase;
          letter-spacing: .06em;
        }

        .stat-value {
          margin-top: 6px;
          font-size: 25px;
          line-height: 1;
          font-weight: 800;
          letter-spacing: -.04em;
        }

        .stat-meta {
          margin-top: 7px;
          color: var(--muted);
          font-size: 11px;
        }

        .stat-value.good { color: var(--success); }
        .stat-value.warn { color: var(--warning); }
        .stat-value.danger { color: var(--danger); }

        .command-layout {
          display: grid;
          grid-template-columns: 1fr;
          gap: 16px;
        }

        .primary-btn {
          flex: 1;
          color: #fff;
          background: linear-gradient(135deg, var(--primary), var(--primary-2));
          border-radius: 10px;
          padding: 11px 14px;
          font-weight: 750;
          box-shadow: 0 7px 16px rgba(37,99,235,.18);
        }

        .secondary-btn {
          color: var(--text);
          background: var(--surface-2);
          border: 1px solid var(--line);
          border-radius: 10px;
          padding: 9px 12px;
          font-size: 12px;
          font-weight: 700;
        }

        .danger-btn { background: #dc2626; color: #fff; border-color: #dc2626; }
        .success-btn { background: #16a34a; color: #fff; border-color: #16a34a; }
        .neutral-btn { background: #64748b; color: #fff; }

        .gps-head {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
        }

        .gps-status {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          color: var(--muted);
          font-size: 11px;
          font-weight: 700;
        }

        #map {
          height: 400px;
          width: 100%;
          border-radius: 12px;
          display: none;
          margin-top: 10px;
          z-index: 1;
          border: 1px solid var(--line);
          overflow: hidden;
        }

        .coords {
          display: flex;
          justify-content: space-between;
          gap: 12px;
          margin-top: 11px;
          color: var(--muted);
          font-size: 11px;
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        }

        .coords strong {
          color: var(--text);
          font-weight: 700;
        }

        .full-width {
          grid-column: 1 / -1;
        }

        .chart-toolbar {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 14px;
          flex-wrap: wrap;
        }

        .toolbar-controls {
          display: flex;
          align-items: center;
          gap: 7px;
          flex-wrap: wrap;
        }

        .toolbar-controls label {
          color: var(--muted);
          font-size: 11px;
          font-weight: 700;
        }

        .toolbar-controls select {
          width: auto;
          min-width: 125px;
          padding: 8px 10px;
          font-size: 12px;
        }

        .chart-hint {
          margin: 0 0 12px;
          color: var(--muted);
          font-size: 11px;
        }

        .chart-container {
          min-height: 285px;
          padding: 6px 0 0;
        }

        #tempChart, #workerChart { max-height: 285px; }

        .sidebar-header {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding-bottom: 14px;
          border-bottom: 1px solid var(--line);
        }

        .sidebar-header h3 { margin: 0; font-size: 15px; }

        .count-badge {
          min-width: 28px;
          height: 25px;
          padding: 0 8px;
          display: grid;
          place-items: center;
          border-radius: 999px;
          background: rgba(37,99,235,.1);
          color: var(--primary);
          font-size: 11px;
          font-weight: 800;
        }

        .sidebar-hint {
          margin: 10px 0 13px;
          color: var(--muted);
          font-size: 10px;
          line-height: 1.5;
        }

        #watchList {
          max-height: 560px;
          overflow-y: auto;
          padding-right: 3px;
        }

        .watch-item {
          padding: 12px;
          margin-bottom: 7px;
          border: 1px solid transparent;
          border-radius: 12px;
          display: flex;
          align-items: center;
          cursor: pointer;
          transition: background .18s ease, border .18s ease, transform .18s ease;
          user-select: none;
        }

        .watch-item:hover {
          background: var(--surface-2);
          border-color: var(--line);
          transform: translateX(2px);
        }

        .watch-avatar-container {
          position: relative;
          margin-right: 11px;
          flex-shrink: 0;
        }

        .watch-avatar {
          width: 43px;
          height: 43px;
          border-radius: 12px;
          object-fit: cover;
          background: var(--surface-2);
          color: var(--muted);
          display: flex;
          align-items: center;
          justify-content: center;
          font-size: 19px;
          border: 1px solid var(--line);
          box-shadow: none;
        }

        .watch-status-dot {
          width: 11px;
          height: 11px;
          border-radius: 50%;
          position: absolute;
          bottom: -2px;
          right: -2px;
          border: 2px solid var(--surface);
          transition: border .25s ease;
        }

        .watch-name {
          font-size: 13px;
          font-weight: 800;
          color: var(--text);
        }

        .watch-meta {
          margin-top: 3px;
          color: var(--muted);
          font-size: 10px;
        }

        .marker-green { border-color: #22c55e; background-color: #22c55e; }
        .marker-yellow { border-color: #f59e0b; background-color: #f59e0b; }
        .marker-red { border-color: #ef4444; background-color: #ef4444; animation: markerBlink .55s infinite alternate; box-shadow: 0 0 16px rgba(239,68,68,.55); }
        .marker-purple { border-color: #8b5cf6; background-color: #8b5cf6; animation: markerBlink .5s infinite alternate; box-shadow: 0 0 16px rgba(139,92,246,.5); }
        .marker-geofence { border-color: #2563eb; background-color: #2563eb; animation: markerBlink .8s infinite alternate; box-shadow: 0 0 16px rgba(37,99,235,.5); }

        @keyframes markerBlink {
          from { opacity: 1; transform: scale(1); }
          to { opacity: .55; transform: scale(1.12); }
        }

        .context-menu {
          display: none;
          position: fixed;
          background: var(--surface);
          border: 1px solid var(--line);
          border-radius: 12px;
          box-shadow: var(--shadow-lg);
          z-index: 2000;
          flex-direction: column;
          overflow: hidden;
          min-width: 205px;
          padding: 5px;
        }

        .context-menu button {
          padding: 10px 12px;
          border: 0;
          background: transparent;
          color: var(--text);
          cursor: pointer;
          text-align: left;
          font-size: 12px;
          margin: 0;
          border-radius: 8px;
          width: 100%;
        }

        .context-menu button:hover {
          background: var(--surface-2);
          color: var(--primary);
        }

        #profileModal {
          display: none;
          position: fixed;
          inset: 0;
          background: rgba(15,23,42,.62);
          backdrop-filter: blur(5px);
          z-index: 3000;
          align-items: center;
          justify-content: center;
          padding: 20px;
        }

        .modal-content {
          background: var(--surface);
          border: 1px solid var(--line);
          padding: 24px;
          border-radius: 18px;
          width: 470px;
          max-width: 100%;
          box-shadow: var(--shadow-lg);
          max-height: 90vh;
          overflow-y: auto;
          text-align: left;
        }

        .modal-content h3 {
          margin: 0 0 18px;
          font-size: 17px;
          padding-bottom: 14px;
          border-bottom: 1px solid var(--line);
        }

        .form-group { margin-bottom: 12px; }
        .form-group label {
          display: block;
          font-size: 10px;
          color: var(--muted);
          margin-bottom: 5px;
          font-weight: 800;
          text-transform: uppercase;
          letter-spacing: .05em;
        }

        .pic-preview {
          width: 92px;
          height: 92px;
          border-radius: 18px;
          border: 1px dashed #cbd5e1;
          margin: 0 auto 10px;
          display: flex;
          align-items: center;
          justify-content: center;
          overflow: hidden;
          background: var(--surface-2);
        }

        .pic-preview img { width: 100%; height: 100%; object-fit: cover; }

        .modal-actions {
          display: flex;
          justify-content: flex-end;
          gap: 8px;
          margin-top: 20px;
          flex-wrap: wrap;
        }

        .modal-actions button {
          padding: 9px 12px;
          font-size: 12px;
          border-radius: 9px;
          font-weight: 750;
        }

        #toast {
          visibility: hidden;
          pointer-events: none;
          width: min(480px, calc(100vw - 30px));
          text-align: center;
          border-radius: 16px;
          padding: 18px;
          position: fixed;
          z-index: 4000;
          left: 50%;
          top: 22px;
          transform: translateX(-50%) translateY(-15px);
          font-size: 14px;
          font-weight: 800;
          box-shadow: var(--shadow-lg);
          opacity: 0;
          transition: opacity .25s ease, transform .25s ease;
          border: 1px solid rgba(255,255,255,.22);
        }

        #toast.show {
          visibility: visible;
          pointer-events: auto;
          transform: translateX(-50%) translateY(0);
          opacity: 1;
        }

        #toast.show.warning { color: #fff; background: #d97706; }
        #toast.show.critical { color: #fff; background: #dc2626; border-color: #fecaca; }
        #toast.show.geofence { color: #fff; background: #2563eb; border-color: #bfdbfe; }

        .toast-btn {
          margin: 5px 4px 0;
          padding: 8px 13px;
          border-radius: 9px;
          font-size: 11px;
          font-weight: 800;
        }

        .btn-allow { background: #16a34a; color: #fff; border: none; }
        .btn-dismiss { background: rgba(255,255,255,.92); color: #172033; border: none;}
        .btn-call { background: #7c3aed; color: #fff; border: none;}

        .map-marker {
          width: 42px;
          height: 42px;
          border-radius: 50%;
          border: 3px solid #fff;
          box-shadow: 0 5px 16px rgba(15,23,42,.25);
          display: flex;
          align-items: center;
          justify-content: center;
          overflow: hidden;
          background: #fff;
          cursor: pointer;
        }

        .leaflet-control-zoom a {
          background: var(--surface) !important;
          color: var(--text) !important;
          border-color: var(--line) !important;
        }

        body.dark-mode .leaflet-layer { filter: invert(90%) hue-rotate(180deg) brightness(88%) contrast(90%); }
        body.dark-mode .leaflet-control-zoom a { background: #111827 !important; color: #eef2ff !important; }

        #routeMapWrapper {
          padding-top: 15px;
          border-top: 1px solid var(--line);
        }

        #routeMap {
          height: 350px;
          width: 100%;
          border-radius: 12px;
          border: 1px solid var(--line);
          z-index: 1;
          overflow: hidden;
        }

        @media (max-width: 1100px) {
          .dashboard-wrapper { grid-template-columns: 260px minmax(0, 1fr); }
          .stat-grid { grid-template-columns: repeat(3, 1fr); }
        }

        @media (max-width: 900px) {
          .app-shell { width: min(100% - 24px, 760px); padding-top: 14px; }
          .dashboard-wrapper { grid-template-columns: 1fr; }
          .sidebar { position: static; min-height: auto; }
          #watchList { max-height: 300px; }
          .grid { grid-template-columns: 1fr; }
          .full-width { grid-column: auto; }
        }

        @media (max-width: 620px) {
          .topbar { align-items: flex-start; }
          .brand-name { font-size: 17px; }
          .brand-mark { width: 42px; height: 42px; }
          .live-pill { display: none; }
          .stat-grid { grid-template-columns: 1fr; }
          .chart-toolbar { align-items: flex-start; }
          .coords { flex-direction: column; gap: 5px; }
        }
  </style>
</head>
<body>

  <div class="app-shell">

    <header class="topbar">
      <div class="brand">
        <div class="brand-mark" aria-label="HeatGuard logo">
          <svg width="29" height="29" viewBox="0 0 64 64" fill="none" aria-hidden="true">
            <path d="M32 6L53 14V29C53 43 44.5 54 32 58C19.5 54 11 43 11 29V14L32 6Z" stroke="white" stroke-width="5" stroke-linejoin="round"/>
            <path d="M32 18V39" stroke="white" stroke-width="5" stroke-linecap="round"/>
            <circle cx="32" cy="46" r="4" fill="white"/>
            <path d="M25 25H39" stroke="white" stroke-width="5" stroke-linecap="round"/>
          </svg>
        </div>
        <div>
          <h1 class="brand-name">HEATGUARD</h1>
          <p class="brand-subtitle">Worker Safety Command Center</p>
        </div>
      </div>

      <div class="topbar-actions">
        <div class="topbar-clock">◷ <strong id="liveClock">--:--:--</strong></div>
        <span class="live-pill"><span class="live-dot"></span> LIVE MONITORING</span>
        <div class="theme-switch-wrapper">
          <label class="theme-switch" for="themeCheckbox" title="Toggle dark mode">
            <input type="checkbox" id="themeCheckbox" onchange="toggleTheme(this)" />
            <div class="slider"></div>
          </label>
        </div>
      </div>
    </header>

    <div class="unlock-msg" id="authWarning" onclick="initSystem()">
      <span>⚡ Click to enable audio alerts & desktop notifications</span>
      <span>Enable alerts →</span>
    </div>

    <section class="stat-grid">
      <div class="stat-card">
        <div class="stat-label">Connected Devices</div>
        <div class="stat-value good" id="activeWatchCount">0</div>
        <div class="stat-meta">Devices reporting within 30 seconds</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Max Watch Temperature</div>
        <div class="stat-value" id="topTempDisplay">--°</div>
        <div class="stat-meta">Highest wearable temperature</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">System Status</div>
        <div class="stat-value good" id="systemStatus">NORMAL</div>
        <div class="stat-meta">Live safety state</div>
      </div>
    </section>

    <section class="dashboard-strip">
      <div class="info-card">
        <div class="info-label">Telemetry Link</div>
        <div class="info-main"><div class="info-value" id="telemetryState">Waiting for data</div><span class="signal-dot" id="telemetryDot"></span></div>
        <div class="info-sub" id="lastUpdateText">No telemetry received yet</div>
      </div>
      <div class="info-card">
        <div class="info-label">Max Heat Index (HSI)</div>
        <div class="info-main"><div class="info-value" id="loadIndexDisplay">--%</div></div>
        <div class="info-sub">Highest stress among active workers</div>
      </div>
      <div class="info-card">
        <div class="info-label">GPS Fix</div>
        <div class="info-main"><div class="info-value" id="gpsState">NO FIX</div><span class="signal-dot warn" id="gpsDot"></span></div>
        <div class="info-sub" id="gpsSummary">Waiting for coordinates</div>
      </div>
      <div class="info-card">
        <div class="info-label">Active Alerts</div>
        <div class="info-main"><div class="info-value" id="alertCount">0</div></div>
        <div class="info-sub">Safety conditions requiring attention</div>
      </div>
    </section>

    <div class="dashboard-wrapper">

      <aside class="sidebar box">
        <div class="sidebar-header">
          <div>
            <h3>Connected Watches</h3>
            <p style="margin:4px 0 0;color:var(--muted);font-size:10px;">Active worker devices</p>
          </div>
          <span class="count-badge" id="watchCountBadge">0</span>
        </div>

        <p class="sidebar-hint">Click a worker to locate them. Press and hold for worker data, area coverage, profile, or call controls.</p>
        <div class="sidebar-tools"><input id="workerSearch" type="search" placeholder="Search worker / device…" oninput="filterWorkers(this.value)"></div>
        <div class="status-legend"><span class="legend-item"><i class="legend-dot"></i>Normal</span><span class="legend-item"><i class="legend-dot yellow"></i>Attention</span><span class="legend-item"><i class="legend-dot red"></i>Alert</span><span class="legend-item"><i class="legend-dot purple"></i>Calling</span></div>

        <div id="watchList">
          <p style="color:var(--muted);font-size:12px;text-align:center;margin-top:50px;">Waiting for connections…</p>
        </div>
      </aside>

      <main class="main-content">

        <div class="grid">

          <section class="box panel full-width">
            <div class="panel-title">
              <div>
                <h2>Live GPS Tracking</h2>
                <p>Monitor worker location and configure a safe zone</p>
              </div>
              <div class="section-icon">⌖</div>
            </div>

            <div class="gps-head">
              <span class="gps-status" id="mapStatus">● Waiting for GPS lock…</span>
              <span style="color:var(--muted);font-size:10px;">Draw polygon = Safe Zone</span>
            </div>

            <div id="map"></div>

            <div class="coords">
              <span>LAT <strong id="latDisplay">0.000000</strong></span>
              <span>LNG <strong id="lngDisplay">0.000000</strong></span>
            </div>
          </section>

        </div>

        <section class="box panel full-width">
          <div class="chart-toolbar">
            <div class="panel-title" style="margin:0;">
              <div>
                <h2 id="graphTitle">Max Fleet HSI History</h2>
                <p>Real-time history with zoom and pan controls</p>
              </div>
              <div class="section-icon">⌁</div>
            </div>

            <div class="toolbar-controls">
              <label for="timeWindow">TIMEFRAME</label>
              <select id="timeWindow" onchange="updateActiveGraphImmediately()">
                <option value="all">All Time</option>
                <option value="60">Last 1 Minute</option>
                <option value="300">Last 5 Minutes</option>
                <option value="1800">Last 30 Minutes</option>
              </select>
              <button class="secondary-btn" onclick="resetGraphZoom()">Reset Zoom</button>
              
              <!-- EXPORT CSV BUTTON -->
              <button class="secondary-btn success-btn" id="exportCsvBtn" onclick="exportWorkerCSV()" style="display:none;">📥 Export CSV</button>
              
              <button class="secondary-btn danger-btn" id="closeGraphBtn" onclick="closeWorkerData()" style="display:none;">Close Worker Data</button>
            </div>
          </div>

          <p class="chart-hint">Use the mouse wheel to zoom. Click and drag to pan horizontally.</p>

          <div id="commandGraphWrapper" class="chart-container">
            <canvas id="tempChart" style="height:285px;"></canvas>
          </div>

          <div id="workerGraphWrapper" class="chart-container" style="display:none;">
            <canvas id="workerChart" style="height:285px;"></canvas>
          </div>

          <div id="routeMapWrapper" style="display:none;">
            <h4 style="margin:0 0 10px;color:var(--muted);font-size:12px;">Worker Area Coverage / Travel Route</h4>
            <div id="routeMap"></div>
          </div>
        </section>

      </main>
    </div>
  </div>

  <div id="workerContextMenu" class="context-menu">
    <button onclick="actionShowData()">📊 Show Worker Data</button>
    <button onclick="actionAreaCover()">🗺️ Area Cover</button>
    <button onclick="actionEditProfile()">👤 Edit Profile</button>
    <button onclick="actionCallWorker()">📞 Call the Worker</button>
  </div>

  <div id="profileModal">
    <div class="modal-content">
      <h3>Worker Profile Configuration</h3>

      <div style="text-align:center;">
        <div class="pic-preview" id="picPreviewBox">
          <span id="picPlaceholder" style="font-size:27px;color:var(--muted);">📷</span>
          <img id="profImg" style="display:none;" />
        </div>
        <input type="file" id="profFile" accept="image/*" style="display:none;" onchange="handleImageUpload(event)">
        <button onclick="document.getElementById('profFile').click()" class="secondary-btn" style="margin-right:5px;">Upload Picture</button>
        <button onclick="removeImage()" class="secondary-btn danger-btn">Remove</button>
      </div>

      <div style="height:15px;"></div>

      <div class="form-group"><label>Worker ID</label><input type="text" id="profId" placeholder="e.g. EMP-104"></div>
      <div class="form-group"><label>Position</label><input type="text" id="profPos" placeholder="e.g. Welder"></div>
      <div class="form-group"><label>Phone Number</label><input type="tel" id="profPhone" placeholder="e.g. +94 77 123 4567"></div>

      <div class="grid" style="grid-template-columns:1fr 1fr;gap:10px;">
        <div class="form-group"><label>Age (Years)</label><input type="number" id="profAge"></div>
        <div class="form-group"><label>Sex</label>
          <select id="profSex">
            <option value="Male">Male</option>
            <option value="Female">Female</option>
          </select>
        </div>
      </div>

      <div class="grid" style="grid-template-columns:1fr 1fr;gap:10px;">
        <div class="form-group"><label>Weight (kg)</label><input type="number" id="profWeight" step="0.1"></div>
        <div class="form-group"><label>Height (cm)</label><input type="number" id="profHeight" step="0.1"></div>
      </div>

      <div class="form-group"><label>Activity Multiplier</label>
        <select id="profActivity">
          <option value="1.2">Standing (1.2)</option>
          <option value="1.375">Light Work (1.375)</option>
          <option value="1.55">Moderate Work (1.55)</option>
          <option value="1.9">Heavy Work / Mining (1.9)</option>
        </select>
      </div>

      <div class="modal-actions">
        <button onclick="saveProfile()" class="secondary-btn success-btn">Save Changes</button>
        <button onclick="deleteProfile()" class="secondary-btn danger-btn">Delete Record</button>
        <button onclick="closeProfileModal()" class="secondary-btn neutral-btn">Cancel</button>
      </div>
    </div>
  </div>

  <div id="toast">
    <div id="toastMsg" style="margin-bottom:10px;"></div>
    <div>
      <button class="toast-btn btn-call" id="toastCallBtn" style="display:none;">Call</button>
      <button class="toast-btn btn-allow" id="toastAllowBtn" onclick="resetAlarm()">Allow</button>
      <button class="toast-btn btn-dismiss" id="toastDismissBtn" onclick="resetAlarm()">Dismiss</button>
    </div>
  </div>

  <script>
    let map = null;
    let mapMarkers = {}; 
    let drawnItems = null;
    
    let routeMap = null;
    let routePolyline = null;
    let shouldFitRouteBounds = false;

    let audioCtx = null;
    let currentAlertState = 0; 
    let workerDistressLatched = false; 

    let holdTimer = null;
    let isHold = false;
    let selectedWorkerIP = null;
    let activeWorkerGraphIP = null;
    
    let geofenceCoords = [];
    let dismissedBreaches = {}; 
    let base64ProfileImage = "";

    let latestWorkerHTML = "";

    function updateLiveClock() {
        const el = document.getElementById('liveClock');
        if (el) el.innerText = new Date().toLocaleTimeString([], {hour12:false});
    }
    setInterval(updateLiveClock, 1000); updateLiveClock();

    function filterWorkers(query) {
        const q = (query || '').toLowerCase().trim();
        document.querySelectorAll('#watchList .watch-item').forEach(item => {
            item.style.display = (!q || item.innerText.toLowerCase().includes(q)) ? 'flex' : 'none';
        });
    }

    // --- DARK MODE LOGIC ---
    function toggleTheme(el) {
        if (el.checked) {
            document.body.classList.add('dark-mode');
            localStorage.setItem('theme', 'dark');
            applyChartTheme('#ccc');
        } else {
            document.body.classList.remove('dark-mode');
            localStorage.setItem('theme', 'light');
            applyChartTheme('#666');
        }
    }

    function applyChartTheme(colorCode) {
        Chart.defaults.color = colorCode;
        if(tempChart.options.scales.x) tempChart.options.scales.x.ticks.color = colorCode;
        if(tempChart.options.scales.y) tempChart.options.scales.y.ticks.color = colorCode;
        if(workerChart.options.scales.x) workerChart.options.scales.x.ticks.color = colorCode;
        if(workerChart.options.scales.y) workerChart.options.scales.y.ticks.color = colorCode;
        tempChart.update('none');
        workerChart.update('none');
    }

    // --- CHARTS ---
    const chartOptions = {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { intersect: false, mode: 'index' },
      scales: {
        x: { display: true, grid: { color: 'rgba(148,163,184,.10)' }, ticks: { maxTicksLimit: 8 } },
        y: { suggestedMin: 0, suggestedMax: 150, grid: { color: 'rgba(148,163,184,.12)' }, ticks: { maxTicksLimit: 6 } }
      },
      plugins: {
        legend: { display: false },
        zoom: { pan: { enabled: true, mode: 'x' }, zoom: { wheel: { enabled: true }, pinch: { enabled: true }, mode: 'x' } }
      }
    };
    
    // Graph Colors now reflect exact HSI limits (>= 90 Yellow, > 100 Red)
    const chartSegment = {
        borderColor: ctx => { const maxVal = Math.max(ctx.p0.parsed.y, ctx.p1.parsed.y); if (maxVal > 100) return '#ff0000'; if (maxVal >= 90) return '#f1c40f'; return '#007bff'; },
        backgroundColor: ctx => { const maxVal = Math.max(ctx.p0.parsed.y, ctx.p1.parsed.y); if (maxVal > 100) return 'rgba(255, 0, 0, 0.4)'; if (maxVal >= 90) return 'rgba(241, 196, 15, 0.4)'; return 'rgba(0, 123, 255, 0.2)'; }
    };
    const ptColor = ctx => { if (ctx.raw > 100) return '#ff0000'; if (ctx.raw >= 90) return '#f1c40f'; return '#007bff'; };

    const ctxChart = document.getElementById('tempChart').getContext('2d');
    const tempChart = new Chart(ctxChart, { type: 'line', data: { labels: [], datasets: [{ label: 'Max Fleet HSI %', data: [], borderWidth: 2, fill: true, pointRadius: 2, tension: 0.1, segment: chartSegment, pointBackgroundColor: ptColor, pointBorderColor: ptColor }]}, options: chartOptions });

    const ctxW = document.getElementById('workerChart').getContext('2d');
    const workerChart = new Chart(ctxW, { type: 'line', data: { labels: [], datasets: [{ label: 'Personalized HSI %', data: [], borderWidth: 2, fill: true, pointRadius: 2, tension: 0.1, segment: chartSegment, pointBackgroundColor: ptColor, pointBorderColor: ptColor }]}, options: chartOptions });

    if (localStorage.getItem('theme') === 'dark') {
        document.body.classList.add('dark-mode');
        document.getElementById('themeCheckbox').checked = true;
        applyChartTheme('#ccc');
    } else {
        applyChartTheme('#666');
    }

    function resetGraphZoom() {
        if (activeWorkerGraphIP) workerChart.resetZoom();
        else tempChart.resetZoom();
    }

    function initSystem() {
        if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
        if (Notification.permission !== "denied") Notification.requestPermission();
        document.getElementById("authWarning").innerText = "✅ AUDIO & SYSTEM POPUPS ACTIVE";
        document.getElementById("authWarning").style.background = "#d4edda";
        document.getElementById("authWarning").style.color = "#155724";
        document.getElementById("authWarning").style.borderColor = "#c3e6cb";
    }

    function playBeep(frequency, duration) {
        if(!audioCtx) return;
        if(audioCtx.state === 'suspended') audioCtx.resume();
        const oscillator = audioCtx.createOscillator();
        const gainNode = audioCtx.createGain();
        oscillator.type = 'sine';
        oscillator.frequency.setValueAtTime(frequency, audioCtx.currentTime); 
        gainNode.gain.setValueAtTime(1, audioCtx.currentTime);
        gainNode.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + duration);
        oscillator.connect(gainNode);
        gainNode.connect(audioCtx.destination);
        oscillator.start();
        oscillator.stop(audioCtx.currentTime + duration);
    }
    
    function showDesktopPopup(title, bodyText) {
        if (Notification.permission === "granted") {
            try { new Notification(title, { body: bodyText, requireInteraction: true }); } catch(e) {}
        }
    }

    function resetAlarm() {
        workerDistressLatched = false;
        document.getElementById("toast").className = "";
    }
    
    function dismissGeofence(ip) {
        document.getElementById("toast").className = "";
        currentAlertState = 0;
        fetch('/api/dismiss_geofence', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ ip: ip }) });
    }

    function startHold(e, ip, lat, lng) {
        cancelHold();
        isHold = false;
        selectedWorkerIP = ip;
        
        let evt = e.originalEvent || e;
        let x = evt.clientX || (evt.touches && evt.touches[0].clientX);
        let y = evt.clientY || (evt.touches && evt.touches[0].clientY);

        holdTimer = setTimeout(() => {
            isHold = true;
            const menu = document.getElementById("workerContextMenu");
            menu.style.display = "flex";
            menu.style.left = x + "px";
            menu.style.top = y + "px";
        }, 500); 
    }

    function endHold(ip, lat, lng) {
        if (holdTimer) clearTimeout(holdTimer);
        if (!isHold && lat !== 0 && lng !== 0 && map !== null) {
            map.setView([lat, lng], 19, { animate: true, duration: 1.0 });
        }
    }

    function cancelHold() {
        if (holdTimer) clearTimeout(holdTimer);
    }

    document.addEventListener("click", function(e) {
        if (!e.target.closest(".context-menu") && !e.target.closest(".watch-item") && !e.target.closest(".leaflet-marker-icon")) {
            document.getElementById("workerContextMenu").style.display = "none";
        }
    });

    function actionEditProfile() {
        document.getElementById("workerContextMenu").style.display = "none";
        
        fetch('/api/profile?ip=' + selectedWorkerIP)
            .then(res => res.json())
            .then(data => {
                document.getElementById('profId').value = data.worker_id || "";
                document.getElementById('profPos').value = data.position || "";
                document.getElementById('profPhone').value = data.phone || "";
                document.getElementById('profAge').value = data.age || "";
                document.getElementById('profWeight').value = data.weight || "";
                document.getElementById('profHeight').value = data.height || "";
                document.getElementById('profSex').value = data.sex || "Male";
                document.getElementById('profActivity').value = data.activity || "1.2";
                
                if(data.pic) {
                    base64ProfileImage = data.pic;
                    document.getElementById('profImg').src = data.pic;
                    document.getElementById('profImg').style.display = 'block';
                    document.getElementById('picPlaceholder').style.display = 'none';
                } else {
                    removeImage();
                }
                
                document.getElementById('profileModal').style.display = 'flex';
            });
    }

    function handleImageUpload(event) {
        const file = event.target.files[0];
        if (file) {
            const reader = new FileReader();
            reader.onload = function(e) {
                const img = new Image();
                img.onload = function() {
                    const canvas = document.createElement("canvas");
                    const ctx = canvas.getContext("2d");
                    canvas.width = 150; 
                    canvas.height = 150;
                    
                    const minSize = Math.min(img.width, img.height);
                    const sx = (img.width - minSize) / 2;
                    const sy = (img.height - minSize) / 2;
                    
                    ctx.drawImage(img, sx, sy, minSize, minSize, 0, 0, 150, 150);
                    base64ProfileImage = canvas.toDataURL("image/jpeg", 0.7); 
                    
                    document.getElementById('profImg').src = base64ProfileImage;
                    document.getElementById('profImg').style.display = 'block';
                    document.getElementById('picPlaceholder').style.display = 'none';
                };
                img.src = e.target.result;
            }
            reader.readAsDataURL(file);
        }
    }

    function removeImage() {
        base64ProfileImage = "";
        document.getElementById('profImg').style.display = 'none';
        document.getElementById('picPlaceholder').style.display = 'inline';
        document.getElementById('profFile').value = "";
    }

    function saveProfile() {
        let workerId = document.getElementById('profId').value.trim();
        let position = document.getElementById('profPos').value.trim();
        let phoneText = document.getElementById('profPhone').value.trim();
        let age = parseInt(document.getElementById('profAge').value);
        let weight = parseFloat(document.getElementById('profWeight').value);
        let height = parseFloat(document.getElementById('profHeight').value);
        
        let digitCount = phoneText.replace(/\\D/g, '').length;
        
        if (!workerId) { alert("Error: Worker ID cannot be blank."); return; }
        if (!position) { alert("Error: Position cannot be blank."); return; }
        if (digitCount > 0 && (digitCount < 10 || digitCount > 15)) { alert("Error: Phone number is invalid. It must be between 10 and 15 digits."); return; }
        if (isNaN(age) || age < 16 || age > 100) { alert("Error: Invalid Age. Must be between 16 and 100."); return; }
        if (isNaN(weight) || weight < 20 || weight > 250) { alert("Error: Invalid biological Weight limit (20 - 250 kg)."); return; }
        if (isNaN(height) || height < 100 || height > 250) { alert("Error: Invalid biological Height limit (100 - 250 cm)."); return; }

        const profileData = {
            ip: selectedWorkerIP,
            profile: {
                pic: base64ProfileImage,
                worker_id: workerId,
                position: position,
                phone: phoneText,
                age: age,
                weight: weight,
                height: height,
                sex: document.getElementById('profSex').value,
                activity: document.getElementById('profActivity').value
            }
        };

        fetch('/api/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(profileData) }).then(() => {
            closeProfileModal();
        });
    }

    function deleteProfile() {
        if(confirm("Are you sure you want to remove this worker's profile?")) {
            fetch('/api/profile', { method: 'DELETE', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ip: selectedWorkerIP }) }).then(() => {
                closeProfileModal();
            });
        }
    }

    function closeProfileModal() {
        document.getElementById('profileModal').style.display = 'none';
    }

    // --- CSV EXPORT FUNCTION ---
    function exportWorkerCSV() {
        if (!activeWorkerGraphIP) return;
        window.location.href = '/api/export_csv?ip=' + activeWorkerGraphIP;
    }

    function actionShowData() {
        document.getElementById("workerContextMenu").style.display = "none";
        activeWorkerGraphIP = selectedWorkerIP;
        
        fetch('/api/profile?ip=' + selectedWorkerIP)
            .then(res => res.json())
            .then(data => {
                if (data.worker_id && data.position) {
                    document.getElementById("graphTitle").innerText = "Worker Data: " + data.worker_id + " (" + data.position + ")";
                } else if (data.worker_id) {
                    document.getElementById("graphTitle").innerText = "Worker Data: " + data.worker_id;
                } else {
                    document.getElementById("graphTitle").innerText = "Worker Data: " + activeWorkerGraphIP;
                }
            })
            .catch(() => {
                document.getElementById("graphTitle").innerText = "Worker Data: " + activeWorkerGraphIP;
            });

        document.getElementById("closeGraphBtn").style.display = "inline-block";
        document.getElementById("exportCsvBtn").style.display = "inline-block"; 
        document.getElementById("commandGraphWrapper").style.display = "none";
        document.getElementById("routeMapWrapper").style.display = "none"; 
        document.getElementById("workerGraphWrapper").style.display = "block";
        
        fetchWorkerHistoryData();
    }

    function actionAreaCover() {
        document.getElementById("workerContextMenu").style.display = "none";
        activeWorkerGraphIP = selectedWorkerIP;

        fetch('/api/profile?ip=' + selectedWorkerIP)
            .then(res => res.json())
            .then(data => {
                let title = "Worker Area Cover: ";
                if (data.worker_id && data.position) {
                    document.getElementById("graphTitle").innerText = title + data.worker_id + " (" + data.position + ")";
                } else if (data.worker_id) {
                    document.getElementById("graphTitle").innerText = title + data.worker_id;
                } else {
                    document.getElementById("graphTitle").innerText = title + activeWorkerGraphIP;
                }
            })
            .catch(() => {
                document.getElementById("graphTitle").innerText = "Worker Area Cover: " + activeWorkerGraphIP;
            });

        document.getElementById("closeGraphBtn").style.display = "inline-block";
        document.getElementById("exportCsvBtn").style.display = "inline-block"; 
        document.getElementById("commandGraphWrapper").style.display = "none";
        document.getElementById("workerGraphWrapper").style.display = "block";
        document.getElementById("routeMapWrapper").style.display = "block";

        shouldFitRouteBounds = true;

        setTimeout(() => {
            if(routeMap) {
                routeMap.invalidateSize();
                if(routePolyline && routePolyline.getLatLngs().length > 0) {
                    routeMap.fitBounds(routePolyline.getBounds(), {padding: [20,20], maxZoom: 19});
                }
            }
        }, 200);

        fetchWorkerHistoryData();
    }

    function closeWorkerData() {
        activeWorkerGraphIP = null;
        document.getElementById("graphTitle").innerText = "Max Fleet HSI History";
        document.getElementById("closeGraphBtn").style.display = "none";
        document.getElementById("exportCsvBtn").style.display = "none"; 
        document.getElementById("workerGraphWrapper").style.display = "none";
        document.getElementById("routeMapWrapper").style.display = "none"; 
        document.getElementById("commandGraphWrapper").style.display = "block";
        fetchHistoryData();
    }

    function actionCallWorkerIP(ip) {
        document.getElementById("workerContextMenu").style.display = "none";
        fetch('/api/call_worker', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ ip: ip }) });
    }

    function actionCallWorker() {
        actionCallWorkerIP(selectedWorkerIP);
    }

    function getMapIcon(stateLevel, isCalling, picSrc) {
        let colorClass = "marker-green"; 
        if (isCalling) colorClass = "marker-purple";
        else if (stateLevel === 3) colorClass = "marker-geofence"; 
        else if (stateLevel === 1) colorClass = "marker-yellow"; 
        else if (stateLevel >= 2) colorClass = "marker-red"; 
        
        let imgHtml = picSrc ? `<img src="${picSrc}" style="width:100%; height:100%; object-fit:cover; border-radius:50%;">` : `<div style="font-size:24px; text-align:center; line-height:36px;">👤</div>`;
        return L.divIcon({ className: 'custom-div-icon', html: `<div class='map-marker ${colorClass}'>${imgHtml}</div>`, iconSize: [44, 44], iconAnchor: [22, 22] });
    }

    function updateActiveGraphImmediately() { 
        if (activeWorkerGraphIP) fetchWorkerHistoryData();
        else fetchHistoryData(); 
    }

    function fetchHistoryData() {
        const seconds = document.getElementById('timeWindow').value;
        fetch('/api/history?seconds=' + seconds)
            .then(res => res.json())
            .then(data => {
                const labels = [];
                const vals = [];
                data.forEach(point => {
                    const date = new Date(point.t * 1000);
                    labels.push(date.toLocaleTimeString()); 
                    vals.push(point.val); 
                });
                tempChart.data.labels = labels;
                tempChart.data.datasets[0].data = vals;
                tempChart.update('none'); 
            });
    }

    function fetchWorkerHistoryData() {
        if (!activeWorkerGraphIP) return;
        const seconds = document.getElementById('timeWindow').value;
        fetch('/api/worker_history?ip=' + activeWorkerGraphIP + '&seconds=' + seconds)
            .then(res => res.json())
            .then(data => {
                const labels = [];
                const vals = [];
                const latlngs = []; 
                
                data.forEach(point => {
                    const date = new Date(point.t * 1000);
                    labels.push(date.toLocaleTimeString()); 
                    vals.push(point.val); 
                    
                    if (point.lat !== undefined && point.lng !== undefined && point.lat !== 0.0 && point.lng !== 0.0) {
                        latlngs.push([point.lat, point.lng]);
                    }
                });
                
                workerChart.data.labels = labels;
                workerChart.data.datasets[0].data = vals;
                workerChart.update('none'); 
                
                if (document.getElementById("routeMapWrapper").style.display === "block") {
                    if (routeMap === null) {
                        let startCenter = latlngs.length > 0 ? latlngs[latlngs.length-1] : [0,0];
                        routeMap = L.map('routeMap').setView(startCenter, 16);
                        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19 }).addTo(routeMap);
                        routePolyline = L.polyline(latlngs, {color: '#007bff', weight: 4, opacity: 0.8}).addTo(routeMap);
                    } else {
                        routePolyline.setLatLngs(latlngs);
                    }
                    
                    if (shouldFitRouteBounds && latlngs.length > 0) {
                        shouldFitRouteBounds = false;
                        setTimeout(() => {
                            routeMap.invalidateSize();
                            routeMap.fitBounds(routePolyline.getBounds(), {padding: [20,20], maxZoom: 19});
                        }, 100);
                    }
                }
            });
    }

    setInterval(() => {
      fetch('/api/data')
        .then(res => res.json())
        .then(data => {
          document.getElementById('latDisplay').innerText = data.lat.toFixed(6);
          document.getElementById('lngDisplay').innerText = data.lng.toFixed(6);
          
          if (data.btn === 1 && !workerDistressLatched) workerDistressLatched = true;
          
          let geofenceBreachIP = null;
          let isAnyCalling = false;
          let watchHTML = "";
          let now = Math.floor(Date.now() / 1000);
          let watchCount = 0;

          document.getElementById('topTempDisplay').innerText = data.temp.toFixed(1) + '°';
          document.getElementById('activeWatchCount').innerText = Object.keys(data.watches || {}).length;
          document.getElementById('watchCountBadge').innerText = Object.keys(data.watches || {}).length;
          const activeCount = Object.keys(data.watches || {}).length;
          
          // Show Max HSI on global dash
          document.getElementById('loadIndexDisplay').innerText = Number(data.value || 0).toFixed(1) + '%';
          document.getElementById('lastUpdateText').innerText = 'Updated ' + new Date().toLocaleTimeString([], {hour12:false});
          document.getElementById('telemetryState').innerText = activeCount > 0 ? 'Connected' : 'No devices';
          document.getElementById('telemetryDot').className = 'signal-dot ' + (activeCount > 0 ? '' : 'warn');
          const gpsOk = data.lat !== 0.0 && data.lng !== 0.0;
          document.getElementById('gpsState').innerText = gpsOk ? 'LOCKED' : 'NO FIX';
          document.getElementById('gpsDot').className = 'signal-dot ' + (gpsOk ? '' : 'warn');
          document.getElementById('gpsSummary').innerText = gpsOk ? Number(data.lat).toFixed(5) + ', ' + Number(data.lng).toFixed(5) : 'Waiting for coordinates';
          
          if(data.geofence_dismissed) {
              for (let key in dismissedBreaches) {
                  if(!data.geofence_dismissed.includes(key)) {
                      delete dismissedBreaches[key];
                  }
              }
          }
          
          if (map === null && data.lat !== 0.0 && data.lng !== 0.0) {
              document.getElementById('mapStatus').style.display = 'none';
              document.getElementById('map').style.display = 'block';
              
              map = L.map('map').setView([data.lat, data.lng], 16);
              L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19 }).addTo(map);
              
              drawnItems = new L.FeatureGroup();
              map.addLayer(drawnItems);
              
              let drawControl = new L.Control.Draw({
                  draw: { polyline: false, rectangle: false, circle: false, marker: false, circlemarker: false, polygon: { shapeOptions: { color: '#0055ff' } } },
                  edit: { featureGroup: drawnItems, remove: true }
              });
              map.addControl(drawControl);

              map.on('draw:created', function (e) {
                  drawnItems.clearLayers();
                  var layer = e.layer;
                  drawnItems.addLayer(layer);
                  var latlngs = layer.getLatLngs()[0];
                  geofenceCoords = latlngs.map(ll => [ll.lat, ll.lng]);
                  fetch('/api/geofence', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({polygon: geofenceCoords}) });
              });
              
              map.on('draw:edited', function (e) {
                  e.layers.eachLayer(function (layer) {
                      var latlngs = layer.getLatLngs()[0];
                      geofenceCoords = latlngs.map(ll => [ll.lat, ll.lng]);
                      fetch('/api/geofence', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({polygon: geofenceCoords}) });
                  });
              });

              map.on('draw:deleted', function (e) {
                  geofenceCoords = [];
                  fetch('/api/geofence', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({polygon: []}) });
              });

              fetch('/api/geofence').then(res => res.json()).then(gdata => {
                  if (gdata && gdata.length > 2) {
                      geofenceCoords = gdata;
                      L.polygon(gdata, { color: '#0055ff' }).addTo(drawnItems);
                  }
              });
          }
          
          for (let ip in data.watches) {
              watchCount++;
              let w = data.watches[ip];
              let secondsAgo = now - w.last_seen;
              
              if (w.geo_breach === 1) geofenceBreachIP = ip; 
              
              let wState = 0;
              if (w.btn === 1) wState = 5;
              else if (w.hsi > 100) wState = 4;
              else if (w.geo_breach === 1) wState = 3;
              else if (w.hsi >= 90) wState = 1;
              
              let dotClass = "marker-green";
              if (w.is_calling) { dotClass = "marker-purple"; isAnyCalling = true; }
              else if (wState === 4 || wState === 5) dotClass = "marker-red";
              else if (wState === 3) dotClass = "marker-geofence"; 
              else if (wState === 1) dotClass = "marker-yellow";
              
              let workerIdentity = "Worker Device";
              let picSrc = "";
              if(data.profiles && data.profiles[ip]) {
                  if(data.profiles[ip].worker_id) workerIdentity = data.profiles[ip].worker_id;
                  if(data.profiles[ip].pic) picSrc = data.profiles[ip].pic;
              }
              
              let avatarHtml = picSrc ? `<img src="${picSrc}" class="watch-avatar">` : `<div class="watch-avatar">👤</div>`;
              
              watchHTML += `
                <div class="watch-item" data-search="${workerIdentity} ${ip}"
                     onmousedown="startHold(event, '${ip}', ${w.lat || 0}, ${w.lng || 0})" 
                     onmouseup="endHold('${ip}', ${w.lat || 0}, ${w.lng || 0})" 
                     onmouseleave="cancelHold()"
                     ontouchstart="startHold(event, '${ip}', ${w.lat || 0}, ${w.lng || 0})" 
                     ontouchend="endHold('${ip}', ${w.lat || 0}, ${w.lng || 0})">
                    <div class="watch-avatar-container">
                        ${avatarHtml}
                        <div class="watch-status-dot ${dotClass}"></div>
                    </div>
                    <div style="min-width:0;">
                        <div class="watch-name">${workerIdentity}</div>
                        <div class="watch-meta">HSI: ${Number(w.hsi).toFixed(1)}% · ${secondsAgo}s ago${w.lat ? ' · GPS' : ''}</div>
                    </div>
                </div>`;
                
              if (map !== null && w.lat !== 0.0 && w.lng !== 0.0) {
                  let currentIcon = getMapIcon(wState, w.is_calling, picSrc);
                  
                  if (!mapMarkers[ip]) {
                      mapMarkers[ip] = L.marker([w.lat, w.lng], { icon: currentIcon }).addTo(map);
                      mapMarkers[ip].on('mousedown', function(e) { startHold(e, ip, w.lat, w.lng); });
                      mapMarkers[ip].on('mouseup', function(e) { endHold(ip, w.lat, w.lng); });
                      mapMarkers[ip].on('mouseout', function(e) { cancelHold(); });
                      mapMarkers[ip].on('touchstart', function(e) { startHold(e, ip, w.lat, w.lng); });
                      mapMarkers[ip].on('touchend', function(e) { endHold(ip, w.lat, w.lng); });
                  } else {
                      mapMarkers[ip].setLatLng([w.lat, w.lng]);
                      mapMarkers[ip].setIcon(currentIcon);
                  }
              }
          }
          
          for (let ip in mapMarkers) {
              if (!data.watches[ip]) {
                  map.removeLayer(mapMarkers[ip]);
                  delete mapMarkers[ip];
              }
          }
          
          if(watchCount === 0) watchHTML = "<p style='color: var(--muted); font-size: 14px; text-align: center; margin-top: 50px;'>No active watches found.</p>";
          document.getElementById('watchList').innerHTML = watchHTML;
          filterWorkers(document.getElementById('workerSearch')?.value || '');

          let localNewState = 0;
          if (workerDistressLatched) localNewState = 5;
          else if (data.value > 100) localNewState = 4;
          else if (geofenceBreachIP !== null) localNewState = 3; 
          else if (data.value >= 90) localNewState = 1;

          document.getElementById('alertCount').innerText = localNewState > 0 ? '1+' : '0';
          const systemStatusEl = document.getElementById('systemStatus');
          
          systemStatusEl.className = 'stat-value ' + (localNewState >= 4 ? 'danger' : (localNewState >= 1 ? 'warn' : 'good'));
          systemStatusEl.innerText = localNewState >= 5 ? 'EMERGENCY' : (localNewState >= 4 ? 'DANGER' : (localNewState >= 3 ? 'GEOFENCE' : (localNewState >= 1 ? 'ATTENTION' : 'NORMAL')));
          
          let stateChanged = false;
          if (localNewState !== currentAlertState) {
              currentAlertState = localNewState;
              stateChanged = true;
          }

          const toast = document.getElementById("toast");
          const msg = document.getElementById("toastMsg");

          if (currentAlertState !== 0) {
              document.getElementById("toastCallBtn").style.display = "none";
              document.getElementById("toastAllowBtn").style.display = "inline-block";
              document.getElementById("toastDismissBtn").onclick = resetAlarm;
              
              if (currentAlertState === 5) {
                  msg.innerText = "Worker : Emergency button pressed";
                  toast.className = "show critical";
                  playBeep(1200, 1.0);
                  if (stateChanged) showDesktopPopup("🚨 CRITICAL", "Worker Emergency Button Pressed!");
              } else if (currentAlertState === 4) {
                  msg.innerText = "Worker : Over stressed (HSI > 100%)";
                  toast.className = "show critical";
                  playBeep(1200, 1.0);
                  if (stateChanged) showDesktopPopup("🚨 DANGER", "Worker Heat Stress Exceeded!");
              } else if (currentAlertState === 3) {
                  msg.innerText = "Worker : Area across";
                  toast.className = "show geofence";
                  playBeep(1000, 0.8);
                  if (stateChanged) showDesktopPopup("⚠ GEOFENCE", "Worker Left Safe Zone!");
                  
                  document.getElementById("toastAllowBtn").style.display = "none";
                  document.getElementById("toastCallBtn").style.display = "inline-block";
                  document.getElementById("toastCallBtn").onclick = function() { actionCallWorkerIP(geofenceBreachIP); dismissGeofence(geofenceBreachIP); };
                  document.getElementById("toastDismissBtn").onclick = function() { dismissGeofence(geofenceBreachIP); };
                  
                  if (stateChanged && map !== null && data.watches[geofenceBreachIP]) map.setView([data.watches[geofenceBreachIP].lat, data.watches[geofenceBreachIP].lng], 19, { animate: true, duration: 1.5 });
              } else if (currentAlertState === 1) {
                  msg.innerText = "Worker : Attention (HSI >= 90%)";
                  toast.className = "show warning";
                  playBeep(800, 0.5);
              }
              
              if (stateChanged && currentAlertState !== 3 && map !== null && data.lat !== 0.0) map.setView([data.lat, data.lng], 19, { animate: true, duration: 1.5 });
          } else {
              toast.className = "";
          }

        });
        
      if (activeWorkerGraphIP) fetchWorkerHistoryData();
      else fetchHistoryData();
      
    }, 1000);
  </script>
</body>
</html>
"""

# ==========================================
# SERVER ROUTES
# ==========================================

load_today()


# ---------- Access control (section 4.8.5) ----------
# Set "password" in dashboard_config.json to require a login for the dashboard.
# Device endpoints (/api/data POST from watches, /api/station POST from the base station)
# never need a login.
def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if dashboard_config.get("password") and not session.get("auth"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "login required"}), 401
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = ""
    if request.method == 'POST':
        if secrets.compare_digest(request.form.get("password", ""), dashboard_config.get("password", "")):
            session["auth"] = True
            session.permanent = True
            nxt = request.args.get("next") or "/"
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = "/"  # only allow paths on this server
            return redirect(nxt)
        error = "Wrong password"
    return render_template("login.html", error=error,
                           site_name=dashboard_config.get("site_name", "Work Site"))


@app.route('/logout')
def logout():
    session.clear()
    return redirect("/login" if dashboard_config.get("password") else "/")


@app.route('/')
@login_required
def index():
    return render_template("dashboard.html",
                           site_name=dashboard_config.get("site_name", "Work Site"),
                           login_enabled=bool(dashboard_config.get("password")),
                           caution=HSI_CAUTION, danger=HSI_DANGER)

@app.route('/classic')
@login_required
def classic_dashboard():
    return render_template_string(HTML_PAGE)

@app.route('/station')
@login_required
def station_ui():
    return render_template_string(STATION_PAGE)


# ---------- New dashboard API ----------
def _profile(ip):
    p = worker_profiles.get(ip)
    return p if isinstance(p, dict) else {}


def _station_info(now):
    wbgt = estimate_wbgt(station_Ta, station_RH, station_Tg)
    age = (now - station_sensor_last_seen) if station_sensor_last_seen else None
    return {"Ta": station_Ta, "RH": station_RH, "Tg": station_Tg, "Va": station_Va,
            "wbgt": wbgt, "sensor_age": age,
            "stale": (age is None) or (age > STATION_STALE_S)}


@app.route('/api/overview')
@login_required
def api_overview():
    now = int(time.time())
    station = _station_info(now)
    workers = []
    with state_lock:
        ips = set(worker_state) | set(worker_profiles)
        for ip in ips:
            st = worker_state.get(ip, {})
            p = _profile(ip)
            last_seen = st.get("last_seen", 0)
            online = bool(last_seen) and (now - last_seen) <= ONLINE_TIMEOUT_S
            wclass = work_class(p.get("activity"))
            calling = ip in calling_watches and now - calling_watches[ip] <= CALL_RING_S
            workers.append({
                "ip": ip, "online": online, "last_seen": last_seen,
                "hsi": round(st.get("hsi", 0.0), 1), "level": st.get("level", "safe") if online else "offline",
                "temp": st.get("temp"), "lat": st.get("lat", 0.0), "lng": st.get("lng", 0.0),
                "btn": st.get("btn", 0) if online else 0, "geo": st.get("geo", 0) if online else 0,
                "calling": calling, "emergency_count": st.get("emergency_count", 0),
                "last_emergency": st.get("last_emergency", 0),
                "work_class": wclass, "wbgt_risk": wbgt_risk(station["wbgt"], wclass),
                "has_pic": bool(p.get("pic")), "pic_v": len(p.get("pic", "")),
                "profile": {k: p.get(k, "") for k in
                            ("worker_id", "name", "team", "position", "phone", "age",
                             "weight", "height", "sex", "activity")},
            })
        recent = list(event_log)[-40:]
    order = {"danger": 0, "caution": 1, "safe": 2, "offline": 3}
    workers.sort(key=lambda w: (0 if w["btn"] else 1, order.get(w["level"], 4), -w["hsi"]))
    online_w = [w for w in workers if w["online"]]
    counts = {
        "online": len(online_w),
        "total": len(workers),
        "safe": sum(1 for w in online_w if w["level"] == "safe"),
        "caution": sum(1 for w in online_w if w["level"] == "caution"),
        "danger": sum(1 for w in online_w if w["level"] == "danger"),
        "emergency": sum(1 for w in online_w if w["btn"]),
        "geofence": sum(1 for w in online_w if w["geo"]),
    }
    return jsonify({"now": now, "station": station, "workers": workers, "counts": counts,
                    "geofence": geofence_polygon, "events": recent[::-1],
                    "thresholds": {"caution": HSI_CAUTION, "danger": HSI_DANGER}})


@app.route('/api/events')
@login_required
def api_events():
    ip = request.args.get("ip")
    limit = min(int(request.args.get("limit", 100)), 1000)
    with state_lock:
        evs = [e for e in event_log if not ip or e.get("ip") == ip]
    return jsonify(evs[-limit:][::-1])


@app.route('/api/worker_pic')
@login_required
def worker_pic():
    pic = _profile(request.args.get("ip")).get("pic", "")
    if not pic.startswith("data:image"):
        return "", 404
    header, b64 = pic.split(",", 1)
    mime = header.split(";")[0][5:]
    resp = Response(base64.b64decode(b64), mimetype=mime)
    resp.headers["Cache-Control"] = "max-age=86400"
    return resp


@app.route('/api/broadcast', methods=['POST'])
@login_required
def api_broadcast():
    """Section 4.8.4: call one worker, a team, or all connected devices.
    The watch rings (purple blink + buzzer) for CALL_RING_S seconds; the dashboard
    opens WhatsApp for the voice call."""
    data = request.get_json(silent=True) or {}
    mode = data.get("mode", "selected")
    now = int(time.time())
    with state_lock:
        online = [ip for ip, st in worker_state.items() if now - st.get("last_seen", 0) <= ONLINE_TIMEOUT_S]
    if mode == "all":
        targets = online
    elif mode == "team":
        team = (data.get("team") or "").strip().lower()
        targets = [ip for ip in online if str(_profile(ip).get("team", "")).strip().lower() == team]
    else:
        targets = [ip for ip in data.get("ips", []) if ip in online]
    msg = (data.get("message") or "").strip()[:120]
    if data.get("cancel"):
        for ip in targets:
            calling_watches.pop(ip, None)
        return jsonify({"sent": 0, "cancelled": len(targets), "targets": targets})
    for ip in targets:
        calling_watches[ip] = now
        add_event(ip, "call", f"Call sent to {worker_label(ip)}" + (f": \"{msg}\"" if msg else ""), ts=now)
    return jsonify({"sent": len(targets), "targets": targets})


@app.route('/api/test_alert', methods=['POST'])
@login_required
def api_test_alert():
    """Check a watch's LED and buzzer from the dashboard: sends a fake HSI
    (caution 95 / danger 110) for ALERT_TEST_S seconds, or rings it like a call."""
    data = request.get_json(silent=True) or {}
    ip, kind = data.get("ip", ""), data.get("kind", "")
    now = int(time.time())
    if kind == "caution":
        alert_tests[ip] = (95.0, now + ALERT_TEST_S)
    elif kind == "danger":
        alert_tests[ip] = (110.0, now + ALERT_TEST_S)
    elif kind == "call":
        calling_watches[ip] = now
    elif kind == "zone":
        zone_tests[ip] = now + ALERT_TEST_S
    elif kind == "stop":
        if ip in alert_tests:
            alert_tests[ip] = (0.0, 0)          # expired: next reading goes back to real HSI, logged as [TEST]
        if ip in zone_tests:
            zone_tests[ip] = 0                  # expired (keeps the [TEST] tag on the "back inside" event)
        calling_watches.pop(ip, None)
    else:
        return jsonify({"ok": False, "error": "kind must be caution, danger, zone, call or stop"}), 400
    return jsonify({"ok": True, "seconds": CALL_RING_S if kind == "call" else ALERT_TEST_S})


@app.route('/api/whatsapp_groups', methods=['GET', 'POST'])
@login_required
def api_whatsapp_groups():
    """WhatsApp group links per team ("__all__" = whole site), kept in dashboard_config.json."""
    groups = dashboard_config.setdefault("whatsapp_groups", {})
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        key = str(data.get("team", "")).strip() or "__all__"
        link = str(data.get("link", "")).strip()
        if link and not link.startswith("https://chat.whatsapp.com/") and not link.startswith("https://call.whatsapp.com/"):
            return jsonify({"ok": False, "error": "Paste a WhatsApp group link (https://chat.whatsapp.com/...)"}), 400
        if link:
            groups[key] = link
        else:
            groups.pop(key, None)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(dashboard_config, f, indent=2)
    return jsonify(groups)


WALK_MIN_STEP_M = 5.0      # GPS jitter: a move only counts once it is 5 m from the last counted point
WALK_MAX_SPEED = 7.0       # m/s; faster jumps are GPS glitches (or a vehicle) and are not counted
WALK_SMOOTH_N = 10         # average the last 10 GPS fixes first (tested: 100 m walk with 4 m noise -> 100 m)


def haversine_m(lat1, lng1, lat2, lng2):
    R_E = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_E * math.asin(math.sqrt(a))


def walked_distance_m(points):
    """Distance walked from a list of (t, lat, lng), with GPS jitter filtered out."""
    total, last, win = 0.0, None, deque(maxlen=WALK_SMOOTH_N)
    for t, lat, lng in points:
        if not lat or not lng:
            continue
        win.append((lat, lng))
        lat = sum(p[0] for p in win) / len(win)
        lng = sum(p[1] for p in win) / len(win)
        if last is None:
            last = (t, lat, lng)
            continue
        d = haversine_m(last[1], last[2], lat, lng)
        if d < WALK_MIN_STEP_M:
            continue                              # still within jitter of the last point
        if d / max(1, t - last[0]) <= WALK_MAX_SPEED:
            total += d
        last = (t, lat, lng)
    return total


@app.route('/api/stats')
@login_required
def api_stats():
    """Section 4.8.3 aggregated view: time spent in Caution / Danger today,
    alert minutes per hour, and where on site the alerts happened."""
    day_start = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    per_worker, per_hour, hotspots = {}, {h: {"caution": 0.0, "danger": 0.0} for h in range(24)}, []
    with state_lock:
        items = [(ip, list(h)) for ip, h in worker_histories.items()]
    for ip, hist in items:
        pw = {"ip": ip, "name": worker_label(ip), "team": _profile(ip).get("team", ""),
              "safe_s": 0, "caution_s": 0, "danger_s": 0, "max_hsi": 0.0, "samples": 0}
        prev_t = None
        pw["distance_m"] = round(walked_distance_m(
            (r["t"], r.get("lat"), r.get("lng")) for r in hist if r["t"] >= day_start))
        for r in hist:
            t = r["t"]
            if t < day_start:
                prev_t = None
                continue
            dt = 1 if prev_t is None else max(0, min(5, t - prev_t))  # gaps > 5 s are not counted
            prev_t = t
            lvl = hsi_level(r["val"])
            pw[lvl + "_s"] += dt
            pw["max_hsi"] = max(pw["max_hsi"], r["val"])
            pw["samples"] += 1
            if lvl != "safe":
                per_hour[datetime.fromtimestamp(t).hour][lvl] += dt / 60.0
                if r.get("lat") and r.get("lng") and len(hotspots) < 5000:
                    hotspots.append([round(r["lat"], 5), round(r["lng"], 5), lvl])
        if pw["samples"]:
            pw["max_hsi"] = round(pw["max_hsi"], 1)
            per_worker[ip] = pw
    if len(hotspots) > 400:                       # thin out for the map
        step = len(hotspots) // 400 + 1
        hotspots = hotspots[::step]
    return jsonify({"workers": sorted(per_worker.values(), key=lambda w: -(w["danger_s"] * 10 + w["caution_s"])),
                    "per_hour": [{"hour": h, "caution_min": round(v["caution"], 1),
                                  "danger_min": round(v["danger"], 1)} for h, v in per_hour.items()],
                    "hotspots": hotspots})


@app.route('/api/station', methods=['GET', 'POST'])
def api_station():
    global station_Ta, station_RH, station_Tg, station_Va, station_sensor_last_seen
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        if 'Ta' in data: station_Ta = float(data['Ta'])
        if 'RH' in data: station_RH = float(data['RH'])
        if 'Tg' in data and str(data['Tg']).strip() != '': station_Tg = float(data['Tg'])
        if 'Va' in data and str(data['Va']).strip() != '':
            v = max(0.0, float(data['Va']))
            if 'Ta' in data:                      # from the station: smooth gusts (5 s posts, ~60 s average)
                k = 5.0 / VA_SMOOTH_S
                station_Va = round(station_Va + k * (v - station_Va), 3) if station_Va is not None else v
            else:                                 # typed on the dashboard: use as is
                station_Va = v
        if 'Ta' in data or 'RH' in data:      # only the base-station sensor sends Ta/RH
            station_sensor_last_seen = int(time.time())
        return jsonify({"status": "ok"})
    return jsonify({
        "Ta": station_Ta, "RH": station_RH, 
        "Tg": station_Tg, "Va": station_Va
    })

@app.route('/api/profile', methods=['GET', 'POST', 'DELETE'])
@login_required
def manage_profile():
    if request.method == 'GET':
        ip = request.args.get('ip')
        return jsonify(worker_profiles.get(ip, {}))
        
    elif request.method == 'POST':
        data = request.get_json(silent=True) or {}
        ip = data.get('ip')
        if ip:
            worker_profiles[ip] = data.get('profile', {})
            save_profiles()
        return jsonify({"status": "saved"})
        
    elif request.method == 'DELETE':
        data = request.get_json(silent=True) or {}
        ip = data.get('ip')
        if ip in worker_profiles:
            del worker_profiles[ip]
            save_profiles()
        return jsonify({"status": "deleted"})

@app.route('/api/geofence', methods=['GET', 'POST'])
@login_required
def api_geofence():
    global geofence_polygon, dismissed_geofence_ips
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        geofence_polygon = data.get('polygon', [])
        print(f"Safe zone saved: {len(geofence_polygon)} corners" if geofence_polygon else "Safe zone deleted", flush=True)
        dismissed_geofence_ips.clear()
        zone_streak.clear()
        try:   # keep the safe zone after a server restart
            with open(GEOFENCE_FILE, "w", encoding="utf-8") as f:
                json.dump(geofence_polygon, f)
        except Exception as e:
            print("Could not save safe zone:", e)
        return jsonify({"status": "saved"})
    return jsonify(geofence_polygon)

@app.route('/api/dismiss_geofence', methods=['POST'])
@login_required
def dismiss_geo():
    data = request.get_json(silent=True) or {}
    if 'ip' in data:
        dismissed_geofence_ips.add(data['ip'])
    return jsonify({"status": "dismissed"})

@app.route('/api/call_worker', methods=['POST'])
@login_required
def call_worker():
    data = request.get_json(silent=True) or {}
    if 'ip' in data:
        calling_watches[data['ip']] = int(time.time())
        add_event(data['ip'], "call", f"Call sent to {worker_label(data['ip'])}")
    return jsonify({"status": "calling"})

@app.route('/api/worker_history', methods=['GET'])
@login_required
def worker_history():
    ip = request.args.get('ip')
    if not ip or ip not in worker_histories:
        return jsonify([])
        
    req_sec = request.args.get('seconds', 'all')
    if req_sec == 'all':
        return jsonify(list(worker_histories[ip]))
        
    try:
        seconds = int(req_sec)
    except ValueError:
        seconds = 60
        
    current_time = int(time.time())
    filtered_data = [d for d in worker_histories[ip] if (current_time - d['t']) <= seconds]
    
    return jsonify(filtered_data)

@app.route('/api/history', methods=['GET'])
@login_required
def api_history():
    req_sec = request.args.get('seconds', 'all')
    if req_sec == 'all':
        return jsonify(list(history_data))
        
    try:
        seconds = int(req_sec)
    except ValueError:
        seconds = 60
        
    current_time = int(time.time())
    filtered_data = [d for d in history_data if (current_time - d['t']) <= seconds]
    
    return jsonify(filtered_data)

@app.route('/api/export_csv', methods=['GET'])
@login_required
def export_csv():
    ip = request.args.get('ip')
    if not ip or ip not in worker_histories:
        return "No data found for this IP.", 404

    si = io.StringIO()
    cw = csv.writer(si)
    cw.writerow(['Unix Timestamp', 'Local Time', 'Temp (C)', 'Personalized HSI (%)', 'Latitude', 'Longitude'])

    for row in worker_histories[ip]:
        time_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row['t']))
        cw.writerow([row['t'], time_str, row['temp'], row['val'], row.get('lat', 0.0), row.get('lng', 0.0)])

    return Response(si.getvalue(),
                    mimetype="text/csv",
                    headers={"Content-disposition": f"attachment; filename=worker_{ip}_data.csv"})

# ---------------- Export data (dashboard "Export data" section) ----------------
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _export_day(arg):
    d = (arg or datetime.now().strftime("%Y-%m-%d")).strip()
    return d if _DAY_RE.match(d) else None


def _csv_response(rows, header, name):
    si = io.StringIO()
    cw = csv.writer(si)
    cw.writerow(header)
    cw.writerows(rows)
    return Response("﻿" + si.getvalue(), mimetype="text/csv",       # BOM so Excel reads it right
                    headers={"Content-Disposition": f"attachment; filename={name}"})


def _day_readings(day):
    path = os.path.join(DATA_DIR, f"readings_{day}.csv")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@app.route('/api/export/days')
@login_required
def export_days():
    out = []
    for fn in sorted(os.listdir(DATA_DIR), reverse=True):
        m = re.match(r"^readings_(\d{4}-\d{2}-\d{2})\.csv$", fn)
        if m:
            path = os.path.join(DATA_DIR, fn)
            with open(path, encoding="utf-8") as f:
                rows = max(0, sum(1 for _ in f) - 1)
            out.append({"date": m.group(1), "rows": rows, "kb": round(os.path.getsize(path) / 1024, 1)})
    workers = [{"ip": ip, "name": worker_label(ip)} for ip in sorted(set(worker_profiles) | set(worker_histories))]
    return jsonify({"days": out, "workers": workers})


@app.route('/api/export/readings.csv')
@login_required
def export_readings():
    day, ip = _export_day(request.args.get("date")), request.args.get("ip") or ""
    if not day:
        return "Bad date", 400
    rows = []
    for r in _day_readings(day):
        if ip and r.get("ip") != ip:
            continue
        t = int(float(r.get("t") or 0))
        rows.append([time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t)), t, worker_label(r.get("ip")), r.get("ip"),
                     r.get("temp"), r.get("hsi"), r.get("level"), r.get("lat"), r.get("lng"), r.get("btn")])
    if not rows:
        return "No readings for that day / worker.", 404
    tag = ("_" + ip.replace(".", "-")) if ip else ""
    return _csv_response(rows, ["Local time", "Unix time", "Worker", "IP", "Watch temp (C)", "HSI (%)", "Level",
                                "Latitude", "Longitude", "SOS button"], f"heatguard_readings_{day}{tag}.csv")


@app.route('/api/export/events.csv')
@login_required
def export_events():
    day, ip = _export_day(request.args.get("date")), request.args.get("ip") or ""
    if not day:
        return "Bad date", 400
    with state_lock:
        evs = list(event_log)
    if os.path.exists(EVENTS_FILE):                     # older days are only on disk
        try:
            with open(EVENTS_FILE, encoding="utf-8") as f:
                disk = [json.loads(line) for line in f if line.strip()]
            seen = {(e.get("t"), e.get("ip"), e.get("text")) for e in evs}
            evs = [e for e in disk if (e.get("t"), e.get("ip"), e.get("text")) not in seen] + evs
        except Exception:
            pass
    rows = []
    for e in sorted(evs, key=lambda e: e.get("t", 0)):
        t = int(e.get("t") or 0)
        if time.strftime('%Y-%m-%d', time.localtime(t)) != day or (ip and e.get("ip") != ip):
            continue
        rows.append([time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t)), worker_label(e.get("ip")), e.get("ip"),
                     e.get("kind"), e.get("level") or "", e.get("text")])
    if not rows:
        return "No alerts for that day.", 404
    return _csv_response(rows, ["Local time", "Worker", "IP", "Type", "Level", "Message"], f"heatguard_alerts_{day}.csv")


@app.route('/api/export/exposure.csv')
@login_required
def export_exposure():
    day = _export_day(request.args.get("date"))
    if not day:
        return "Bad date", 400
    per = {}
    for r in _day_readings(day):
        ip = r.get("ip")
        try:
            t, h = int(float(r["t"])), float(r["hsi"])
            lat, lng = float(r.get("lat") or 0), float(r.get("lng") or 0)
        except (KeyError, ValueError):
            continue
        w = per.setdefault(ip, {"prev": None, "safe": 0, "caution": 0, "danger": 0, "max": 0.0, "n": 0, "sum": 0.0,
                                "first": t, "last": t, "pts": [], "sos": 0})
        dt = 1 if w["prev"] is None else max(0, min(5, t - w["prev"]))
        w["prev"] = t
        w[hsi_level(h)] += dt
        w["max"] = max(w["max"], h); w["n"] += 1; w["sum"] += h; w["last"] = t
        w["pts"].append((t, lat, lng))
        if str(r.get("btn")) == "1":
            w["sos"] += 1
    if not per:
        return "No readings for that day.", 404
    m = lambda s: round(s / 60.0, 1)
    rows = [[worker_label(ip), ip, _profile(ip).get("team", ""),
             time.strftime('%H:%M', time.localtime(w["first"])), time.strftime('%H:%M', time.localtime(w["last"])),
             m(w["safe"]), m(w["caution"]), m(w["danger"]), round(w["max"], 1), round(w["sum"] / w["n"], 1),
             round(walked_distance_m(w["pts"])), w["sos"]] for ip, w in sorted(per.items())]
    return _csv_response(rows, ["Worker", "IP", "Team", "First reading", "Last reading", "Safe (min)",
                                "Caution (min)", "Danger (min)", "Max HSI (%)", "Average HSI (%)",
                                "Walked (m, GPS)", "SOS readings"], f"heatguard_exposure_{day}.csv")


@app.route('/api/export/profiles.csv')
@login_required
def export_profiles():
    keys = ["name", "worker_id", "team", "position", "phone", "sex", "age", "weight", "height", "activity"]
    rows = [[ip] + [_profile(ip).get(k, "") for k in keys] for ip in sorted(worker_profiles)]
    return _csv_response(rows, ["IP", "Name", "Worker ID", "Team", "Position", "Phone", "Sex", "Age",
                                "Weight (kg)", "Height (cm)", "Activity factor"], "heatguard_workers.csv")


@app.route('/api/data', methods=['POST', 'GET'])
def api_data():
    global global_max_hsi, current_temp, current_lat, current_lng, btn_state, active_watches, calling_watches, worker_histories, dismissed_geofence_ips
    
    current_time = int(time.time())
    ip_addr = request.remote_addr 
    is_post_request = (request.method == 'POST')
    
    worker_hsi = 0.0 

    if is_post_request:
        data = request.get_json(silent=True) or {}
            
        if 'temp' in data: 
            current_temp = float(data.get('temp', 25.0))
            current_lat = float(data.get('lat', 0.0))
            current_lng = float(data.get('lng', 0.0))
            btn_state = int(data.get('btn', 0))
            
            # --- PERSONALIZED HSI CALCULATION ---
            prof = worker_profiles.get(ip_addr, {})
            p_age = float(prof.get('age') or 35.0)
            p_weight = float(prof.get('weight') or 70.0)
            p_height = float(prof.get('height') or 170.0)
            if p_height < 3.0: p_height = p_height * 100.0  # entered in metres -> cm
            p_act = float(prof.get('activity') or 1.9)
            p_sex = prof.get('sex') or "Male"

            worker_hsi = calculate_hsi(
                weight=p_weight, height_cm=p_height, age=p_age, act_mult=p_act,
                Ta=station_Ta, RH=station_RH, Tg=station_Tg, Va=station_Va,
                sex=p_sex, Tskin=35.0
            )
            
            is_breached = 0
            if current_lat != 0.0 and current_lng != 0.0 and len(geofence_polygon) > 2:
                raw_out = not is_point_in_polygon(current_lat, current_lng, geofence_polygon)
                # GPS jumps a few metres near the edge: only change state after
                # ZONE_CONFIRM_READINGS readings in a row agree
                last_raw, cnt, confirmed = zone_streak.get(ip_addr, (False, 0, False))
                cnt = cnt + 1 if raw_out == last_raw else 1
                if cnt >= ZONE_CONFIRM_READINGS:
                    confirmed = raw_out
                zone_streak[ip_addr] = (raw_out, cnt, confirmed)
                if confirmed:
                    if ip_addr not in dismissed_geofence_ips:
                        is_breached = 1
                else:
                    if ip_addr in dismissed_geofence_ips:
                        dismissed_geofence_ips.remove(ip_addr)
            if current_time < zone_tests.get(ip_addr, 0):
                is_breached = 1                          # dashboard "Zone" test
            
            active_watches[ip_addr] = {
                "temp": current_temp,
                "lat": current_lat,
                "lng": current_lng,
                "btn": btn_state,
                "last_seen": current_time,
                "is_calling": False,
                "geo_breach": is_breached,
                "hsi": worker_hsi 
            }
            
            # Recalculate max global HSI across all connected watches
            active_hsis = [w.get('hsi', 0) for w in active_watches.values()]
            global_max_hsi = max(active_hsis) if active_hsis else 0.0
            
            if ip_addr not in worker_histories:
                worker_histories[ip_addr] = deque(maxlen=86400)
                
            if 'offline_batch' in data:
                batch = data['offline_batch']
                for i, item in enumerate(reversed(batch)):
                    row = {
                        "t": current_time - (i + 1),
                        "temp": float(item.get('temp', 25.0)),
                        "val": worker_hsi,
                        "lat": float(item.get('lat', 0.0)),
                        "lng": float(item.get('lng', 0.0))
                    }
                    worker_histories[ip_addr].append(row)
                    save_reading(ip_addr, row)
                worker_histories[ip_addr] = deque(sorted(worker_histories[ip_addr], key=lambda x: x['t']), maxlen=86400)

            row = {
                "t": current_time,
                "temp": current_temp,
                "val": worker_hsi,
                "lat": current_lat,
                "lng": current_lng
            }
            worker_histories[ip_addr].append(row)
            save_reading(ip_addr, dict(row, btn=btn_state))
            # dashboard "Test alert": the live view uses the fake HSI too (saved readings stay real)
            test = alert_tests.get(ip_addr)
            live_hsi = test[0] if test and current_time < test[1] else worker_hsi
            update_worker_state(ip_addr, current_temp, current_lat, current_lng,
                                btn_state, live_hsi, is_breached, current_time)
    
    active_watches = {ip: w for ip, w in active_watches.items() if current_time - w['last_seen'] < 30}
    
    # Clean up global Max HSI if workers disconnected
    if not active_watches: global_max_hsi = 0.0
    
    is_calling = 1 if (ip_addr in calling_watches and current_time - calling_watches.get(ip_addr, 0) <= CALL_RING_S) else 0
    expired_calls = [ip for ip, ts in calling_watches.items() if current_time - ts > CALL_RING_S]
    for ip in expired_calls: del calling_watches[ip]
    for ip in active_watches: active_watches[ip]['is_calling'] = (ip in calling_watches)
        
    watch_geo = active_watches.get(ip_addr, {}).get("geo_breach", 0)

    # When the watch posts data, we feed it back its exact personalized HSI
    if is_post_request:
        test = alert_tests.get(ip_addr)
        if test and current_time < test[1]:
            worker_hsi_reply = test[0]          # dashboard "Test alert": fake HSI for a few seconds
        else:
            alert_tests.pop(ip_addr, None)
            worker_hsi_reply = worker_hsi
        return jsonify({
            'value': worker_hsi_reply,
            'call': is_calling,
            'geo': 1 if current_time < zone_tests.get(ip_addr, 0) else watch_geo
        })

    current_profiles = {}
    for ip, p in worker_profiles.items():
        if isinstance(p, dict):
            current_profiles[ip] = { "worker_id": p.get("worker_id", ""), "pic": p.get("pic", "") }
    
    # Highest Temp Display logic
    max_temp = max([w.get('temp', 0) for w in active_watches.values()]) if active_watches else 0.0

    return jsonify({
        'value': global_max_hsi, 
        'temp': max_temp,
        'lat': current_lat, 
        'lng': current_lng,
        'btn': btn_state,
        'watches': active_watches,
        'call': is_calling,
        'geo': watch_geo,
        'geofence_dismissed': list(dismissed_geofence_ips),
        'profiles': current_profiles 
    })

def port_in_use(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


if __name__ == '__main__':
    # Windows lets two servers listen on the same port; the watch's posts then get split
    # between them and it looks like the watch keeps disconnecting. Refuse to start twice.
    if port_in_use(5000):
        print("HEATGUARD server is ALREADY RUNNING on port 5000. Close the other server window first.")
        sys.exit(1)
    app.run(host='0.0.0.0', port=5000, threaded=True)