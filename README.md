# HeatGuard: Wearable Heat Stress Monitoring System

A wearable watch and a live web dashboard that monitor **heat stress in outdoor and industrial workers**.
The watch measures temperature and location, the server calculates each worker's **Heat Stress Index (HSI)**,
and supervisors get alerts before a worker is in danger.

> Final-year research project, B.ET (Hons) in Electro Technology, Faculty of Technology, University of Jaffna.
> 🚧 Work in progress: code and documents are updated as the project moves forward.

![HeatGuard supervisor dashboard](docs/images/heatguard_dashboard.png)

---

## Features

**Wearable watch (Seeed XIAO ESP32-C3)**
- Skin / ambient temperature with a 10k NTC thermistor
- GPS location for each worker
- RGB LED + buzzer alerts: Caution, Danger, SOS, outside safe zone, supervisor call
- Emergency (SOS) button
- Keeps up to 60 readings while offline and sends them when the server is back

**Base station (ESP32)**
- Sends site air temperature and humidity to the server

**Server and dashboard (Python Flask)**
- Live HSI per worker, using a personal metabolic rate (Mifflin-St Jeor BMR)
- Site overview: Safe / Caution / Danger / SOS counts, live alert feed, alerts by hour
- Worker profile: live HSI, history graph, GPS trail, event log
- Map with **geofence** (draw a safe zone; leaving it raises an alert)
- Call broadcast: ring a worker's watch and open a WhatsApp call
- Pop-up alarms with sound until the supervisor dismisses them
- CSV export: readings, alerts, exposure summary
- Works on phones (bottom-tab layout) and offline (local fonts and libraries)
- Optional login

## Screenshots

| Supervisor dashboard | Base station page |
|---|---|
| ![Dashboard](docs/images/heatguard_dashboard.png) | ![Base station](docs/images/heatguard_station.png) |

The dashboard shows live worker status (Safe / Caution / Danger / SOS), the environment station (WBGT, air temperature,
humidity, globe temperature, wind), the site map and the live alert feed. The base station page shows the ESP32
readings and lets the supervisor set globe temperature and air velocity by hand.

## How it works

```
 [Watch: XIAO ESP32-C3]  --WiFi-->  [Flask server]  -->  [Web dashboard (PC / phone)]
   thermistor, GPS,                  HSI formula,          alerts, map, history,
   LED, buzzer, SOS     <--alerts--  geofence, logs        export
 [Base station: ESP32]  --Ta / RH-->
```

## Hardware

| Part | XIAO ESP32-C3 pin | Wiring |
|---|---|---|
| Thermistor 10k NTC | D0 | 3.3V → thermistor → D0 → 10k → GND |
| Emergency button | D1 | D1 ↔ GND |
| Buzzer | D3 | + to D3, − to GND |
| RGB LED (common anode) R / G / B | D4 / D5 / D10 | 220 Ω each, common leg to 3.3V |
| GPS module TX / RX | D7 / D6 | VCC 3.3V, GND |
| Spare | D8 / D9 | for a future SIM module |

### Watch LED meanings (highest priority first)

| LED | Meaning |
|---|---|
| Purple blink | Supervisor is calling |
| Blue + double beep | Outside the safe zone |
| Fast red / white | SOS button pressed |
| Red heartbeat + 3 long beeps | HSI above 100% |
| Yellow blink + 3 beeps | HSI 90–100% |
| Cyan blink every 2 s | No answer from the server for 15 s |
| Green breathing | Normal |

## Repository layout

| Folder | Contents |
|---|---|
| `firmware/watch_v2/` | Watch firmware (current) |
| `firmware/station_v1/` | Base station firmware |
| `firmware/archive/` | Earlier test versions |
| `server/` | Flask server, dashboard pages, static files |
| `docs/` | Research report, presentation, HSI method |

## Getting started

1. **Server**
   ```bash
   cd server
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   .venv\Scripts\python server.py
   ```
   Open `http://127.0.0.1:5000/`. (On Windows you can also double-click `run_server.bat` after creating `.venv`.)
2. **Firmware**: open `firmware/watch_v2/watch_v2.ino` in the Arduino IDE, set
   `WIFI_SSID`, `WIFI_PASSWORD` and `SERVER_URL` (your PC's IP), choose board **XIAO_ESP32C3**, and upload.
   Do the same for `firmware/station_v1/`.
3. **Optional login**: copy `dashboard_config.example.json` to `dashboard_config.json` and set a password.

## Heat Stress Index

The server estimates each worker's metabolic heat using the Mifflin-St Jeor BMR
(10 × weight kg + 6.25 × height cm − 5 × age + 5 for men, −161 for women)
and combines it with site temperature, humidity, globe temperature and air speed.
See [`docs/Heat_Stress_Index_Method.pdf`](docs/Heat_Stress_Index_Method.pdf) for the full method.

## Documents

- [Research report](docs/HeatGuard_Research_Report.pdf)
- [Presentation](docs/HeatGuard_Presentation.pdf)

## Tech stack

ESP32-C3 · Arduino C++ · Python · Flask · Chart.js · Leaflet · HTML / CSS / JavaScript

## Author

**Nawod Yohan** · Electronics & Automation
[LinkedIn](https://www.linkedin.com/in/nawod-yohan-mihiranga) · [Instagram](https://www.instagram.com/nawod.yohan/)
