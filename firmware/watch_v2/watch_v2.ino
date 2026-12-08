/*
  HEATGUARD Watch - v2
  Board  : Seeed Studio XIAO ESP32-C3   (Arduino: Tools > Board > XIAO_ESP32C3)
  Server : Flask HEATGUARD server, POST /api/data every 1 s

  Pins (XIAO "D" labels, same as the HEATGUARD technical documentation):
    D0  (GPIO2)  Thermistor 10k NTC   wiring: 3.3V -- NTC -- D0 -- 10k -- GND
    D1  (GPIO3)  Emergency button     other leg to GND (internal pull-up)
    D3  (GPIO5)  Buzzer               + to D3, - to GND
    D4  (GPIO6)  RGB LED red          through 220 ohm
    D5  (GPIO7)  RGB LED green        through 220 ohm
    D10 (GPIO10) RGB LED blue         through 220 ohm
    D7  (GPIO20) GPS TX  -> board RX
    D6  (GPIO21) GPS RX  <- board TX
    D8/D9        free (future SIM module)

  Changes from v1:
    1. Wi-Fi no longer blocks start-up: button, LED and buzzer work even with no Wi-Fi.
    2. Alert levels: HSI < 90 green, 90-100 yellow, > 100 red.
    3. HTTP timeout 3000 ms.
    4. Buzzer is set in one place each loop, so it can never get stuck on.
    5. Offline buffer: up to 60 readings kept while the server is unreachable,
       sent as "offline_batch" with the next successful POST.
    6. Serial Monitor (115200) prints a status line every second.
    7. Emergency button uses an interrupt, so a press is never missed
       (even while an HTTP request is running), and stays "1" for 3 s.
    8. Thermistor: 16-sample average using calibrated millivolt reading.
    9. Cyan blink every 2 s when the server has not answered for 15 s.
  v2.1:
   10. Each alert has its own sound, so the worker knows it without looking:
         Danger  : SIREN, pitch going up and down (4 s, every 10 s) until HSI drops
         Caution : "tik-tik" (two short ticks) every 10 s
         Call    : phone ring "trrring-trrring" every 3 s while the call lasts (20 s)
         Zone    : "ding-dong" every 3 s while outside the safe zone
         SOS     : 3 quick high beeps so the worker knows it was sent
       Sound runs in its own FreeRTOS task, so Wi-Fi/HTTP never makes it stutter.
   11. Wi-Fi: modem sleep off (steadier on a phone hotspot) and a reconnect
       watchdog if the link or the server is lost.
   12. Start-up beep = buzzer self-test.
*/

#include <WiFi.h>
#include <HTTPClient.h>
#include <TinyGPS++.h>
#include <math.h>

// ---------------- PINS ----------------
#define PIN_THERM   D0
#define PIN_BUTTON  D1
#define PIN_BUZZER  D3
#define PIN_RED     D4
#define PIN_GREEN   D5
#define PIN_BLUE    D10
#define GPS_RX_PIN  D7   // board RX  <- GPS TX
#define GPS_TX_PIN  D6   // board TX  -> GPS RX

// RGB LED type: true = common anode (long leg to 3.3V), false = common cathode (long leg to GND)
#define RGB_COMMON_ANODE true

// Buzzer type: true = PASSIVE buzzer (we make the tone: siren pitch can go up/down),
//              false = ACTIVE buzzer (fixed pitch: only the on/off rhythm changes).
// true also makes an active buzzer sound (rougher), so it is the safe default.
#define BUZZER_PASSIVE true

// ---------------- NETWORK ----------------
const char* WIFI_SSID     = "YOUR_WIFI_NAME";
const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
// IP of the PC that runs server.py (check with "ipconfig" on the PC: Wi-Fi IPv4 address)
const char* SERVER_URL    = "http://YOUR_PC_IP:5000/api/data";

// ---------------- SETTINGS ----------------
const unsigned long SEND_INTERVAL_MS    = 1000;   // POST every 1 s
const unsigned long HTTP_TIMEOUT_MS     = 3000;
const unsigned long SERVER_LOST_MS      = 15000;  // show "no server" blink after this
const unsigned long EMERGENCY_HOLD_MS   = 3000;   // keep btn=1 this long after a press
const float HSI_ATTENTION = 90.0;                 // yellow from here
const float HSI_DANGER    = 100.0;                // red above this
const unsigned long WIFI_RETRY_MS    = 15000;     // not connected this long -> start Wi-Fi again
const unsigned long SERVER_RETRY_MS  = 30000;     // connected but no server reply -> reconnect

// TEMPORARY: thermistor wiring not finished yet, so send a fixed value.
// Set USE_FIXED_TEMP to false once the thermistor is wired correctly.
#define USE_FIXED_TEMP true
const float FIXED_TEMP_C = 33.0;     // typical skin temperature

// Thermistor (10k NTC, B = 3950) with 10k fixed resistor
const float THERM_R_FIXED = 10000.0;
const float THERM_R_NOM   = 10000.0;  // resistance at 25 C
const float THERM_BETA    = 3950.0;
const float THERM_VCC_MV  = 3300.0;

// ---------------- STATE ----------------
TinyGPSPlus gps;
HardwareSerial gpsSerial(1);

float  currentTemp = NAN;      // NAN until a valid reading
bool   tempValid   = false;
double currentLat  = 0.0;
double currentLng  = 0.0;

float hsiValue          = 0.0; // personalised HSI % from server
bool  isBeingCalled     = false;
bool  isGeofenceBreached = false;
bool  haveServerData    = false;

unsigned long lastSendTime     = 0;
unsigned long lastServerOkTime = 0;
unsigned long lastPrintTime    = 0;
int  lastHttpCode = 0;

// Emergency button (set in interrupt)
volatile bool          buttonPressedFlag = false;
volatile unsigned long lastButtonIsrMs   = 0;
unsigned long emergencyUntil = 0;
unsigned long emergencyStart = 0;
unsigned long chirpUntil     = 0;
unsigned long callStart      = 0;
unsigned long zoneStart      = 0;
unsigned long wifiLostSince  = 0;
unsigned long lastWifiKick   = 0;
bool buzzerOn = false;

// ---- sound engine (runs in its own task) ----
enum SoundMode { SND_NONE, SND_BOOT, SND_CAUTION, SND_DANGER, SND_SOS, SND_ZONE, SND_CALL };
volatile SoundMode     soundMode  = SND_NONE;
volatile unsigned long soundStart = 0;

// Alert state (for timing the beeps)
enum AlertLevel { LEVEL_NORMAL, LEVEL_ATTENTION, LEVEL_DANGER };
AlertLevel    alertLevel     = LEVEL_NORMAL;
unsigned long levelStartTime = 0;

// Offline buffer
struct OfflineRecord { double lat; double lng; float temp; };
const int MAX_OFFLINE = 60;
OfflineRecord offlineBuf[MAX_OFFLINE];
int offlineCount = 0;

// =====================================================
void IRAM_ATTR onButton() {
  unsigned long now = millis();
  if (now - lastButtonIsrMs > 200) {   // debounce
    lastButtonIsrMs = now;
    buttonPressedFlag = true;
  }
}

void setRGB(int r, int g, int b) {
  r = constrain(r, 0, 255); g = constrain(g, 0, 255); b = constrain(b, 0, 255);
  if (RGB_COMMON_ANODE) { r = 255 - r; g = 255 - g; b = 255 - b; }
  analogWrite(PIN_RED, r);
  analogWrite(PIN_GREEN, g);
  analogWrite(PIN_BLUE, b);
}

// Choose what the buzzer plays. 'start' = when the pattern began (keeps repeats in step).
void setSound(SoundMode m, unsigned long start) {
  if (m != soundMode) { soundStart = start; soundMode = m; }
}

// Frequency (Hz) the buzzer should play at time t (ms) into the pattern; 0 = silent.
int soundFreq(SoundMode m, unsigned long t) {
  switch (m) {
    case SND_BOOT:                                   // start-up chirp, rising
      return t < 350 ? 900 + (int)(t * 5) : 0;
    case SND_CAUTION: {                              // "tik-tik" every 10 s
      unsigned long c = t % 10000;
      return (c < 45 || (c >= 200 && c < 245)) ? 3200 : 0;
    }
    case SND_DANGER: {                               // siren: 4 s up-down, 6 s quiet
      unsigned long c = t % 10000;
      if (c >= 4000) return 0;
      float ph = (c % 1000) / 1000.0f;               // one up-down sweep per second
      float tri = ph < 0.5f ? ph * 2 : (1 - ph) * 2;
      return 650 + (int)(1500 * tri);                // 650 Hz -> 2150 Hz -> 650 Hz
    }
    case SND_SOS:                                    // 3 quick high beeps
      return (t < 720 && (t % 240) < 120) ? 2600 : 0;
    case SND_ZONE: {                                 // "ding-dong" every 3 s
      unsigned long c = t % 3000;
      if (c < 250) return 1320;
      if (c >= 300 && c < 600) return 990;
      return 0;
    }
    case SND_CALL: {                                 // phone ring: trill burst x2, every 3 s
      unsigned long c = t % 3000;
      bool on = (c < 450) || (c >= 650 && c < 1100);
      if (!on) return 0;
      return ((c / 35) % 2) ? 1750 : 1400;           // fast warble between two notes
    }
    default: return 0;
  }
}

// Active buzzer: same rhythms, and the siren becomes a fast/slow "wee-woo" pulse.
bool soundOnActive(SoundMode m, unsigned long t) {
  if (m == SND_DANGER) {
    unsigned long c = t % 10000;
    if (c >= 4000) return false;
    return (c % 1000) < 500 ? (c % 90) < 50 : (c % 250) < 170;
  }
  return soundFreq(m, t) > 0;
}

// Volume ramp: every alert starts SOFT and gets LOUDER the longer it lasts.
// (PWM duty: 10-bit, 512 = 50 % = loudest for a passive buzzer.)
int soundDuty(SoundMode m, unsigned long t) {
  unsigned long ramp;
  switch (m) {
    case SND_CAUTION: ramp = 40000; break;           // caution: soft -> loud over 40 s
    case SND_DANGER:  ramp = 20000; break;           // danger : over 20 s
    case SND_ZONE:    ramp = 15000; break;           // zone   : over 15 s
    case SND_CALL:    ramp = 12000; break;           // call   : over 12 s (like a phone)
    case SND_SOS:     ramp = 600;   break;           // SOS    : the 3 beeps step up fast
    default:          return 512;                    // boot chirp: full
  }
  float e = t >= ramp ? 1.0f : (float)t / ramp;
  // A piezo is almost silent below ~10 % duty, so start at 15 % (soft but clearly heard).
  return 150 + (int)(362 * e);                       // 150 (soft) -> 512 (loudest)
}

void soundTask(void*) {
  int lastF = -1, lastD = -1;
  for (;;) {
    SoundMode m = soundMode;
    unsigned long t = millis() - soundStart;
    if (BUZZER_PASSIVE) {
      int f = soundFreq(m, t);
      if (f > 0) f = (f / 10) * 10;                  // small steps are enough for the ear
      int d = f > 0 ? soundDuty(m, t) : 0;
      if (f != lastF) { ledcWriteTone(PIN_BUZZER, f); lastF = f; lastD = -1; }
      if (f > 0 && d != lastD) { ledcWrite(PIN_BUZZER, d); lastD = d; }
      buzzerOn = f > 0;
    } else {
      bool on = soundOnActive(m, t);
      digitalWrite(PIN_BUZZER, on ? HIGH : LOW);
      buzzerOn = on;
    }
    vTaskDelay(pdMS_TO_TICKS(8));
  }
}

// Keep Wi-Fi alive: restart it if it has been down, or if the server stops answering.
void wifiWatchdog(unsigned long now) {
  if (WiFi.status() != WL_CONNECTED) {
    if (wifiLostSince == 0) wifiLostSince = now;
    if (now - wifiLostSince > WIFI_RETRY_MS && now - lastWifiKick > WIFI_RETRY_MS) {
      lastWifiKick = now;
      Serial.println(">>> Wi-Fi down: restarting Wi-Fi");
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    }
  } else {
    wifiLostSince = 0;
    if (now - lastServerOkTime > SERVER_RETRY_MS && now - lastWifiKick > SERVER_RETRY_MS) {
      lastWifiKick = now;
      Serial.println(">>> No server reply: reconnecting Wi-Fi");
      WiFi.reconnect();
    }
  }
}

// =====================================================
void setup() {
  Serial.begin(115200);
  delay(1500);

  pinMode(PIN_RED, OUTPUT);
  pinMode(PIN_GREEN, OUTPUT);
  pinMode(PIN_BLUE, OUTPUT);
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  if (BUZZER_PASSIVE) { ledcAttach(PIN_BUZZER, 2000, 10); ledcWriteTone(PIN_BUZZER, 0); }
  else { pinMode(PIN_BUZZER, OUTPUT); digitalWrite(PIN_BUZZER, LOW); }
  xTaskCreate(soundTask, "sound", 2048, NULL, 3, NULL);   // higher priority than loop()
  setRGB(0, 0, 0);

  attachInterrupt(digitalPinToInterrupt(PIN_BUTTON), onButton, FALLING);

  analogReadResolution(12);
  analogSetPinAttenuation(PIN_THERM, ADC_11db);

  gpsSerial.begin(9600, SERIAL_8N1, GPS_RX_PIN, GPS_TX_PIN);

  // Start Wi-Fi but do NOT wait for it: the watch works offline too.
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);                 // modem sleep makes replies late / lost on phone hotspots
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  // Start-up self-test: R, G, B flash + rising chirp (no sound = check buzzer wiring)
  setSound(SND_BOOT, millis());
  setRGB(255, 0, 0); delay(200);
  setRGB(0, 255, 0); delay(200);
  setRGB(0, 0, 255); delay(200);
  setRGB(0, 0, 0);
  setSound(SND_NONE, millis());

  Serial.println();
  Serial.println("=== HEATGUARD WATCH v2 (XIAO ESP32-C3) ===");
  Serial.print("Server: "); Serial.println(SERVER_URL);
  levelStartTime = millis();
}

// =====================================================
void readThermistor() {
  if (USE_FIXED_TEMP) { currentTemp = FIXED_TEMP_C; tempValid = true; return; }

  uint32_t sumMv = 0;
  for (int i = 0; i < 16; i++) sumMv += analogReadMilliVolts(PIN_THERM);
  float mv = sumMv / 16.0;

  // Near 0 V or near the ADC top = wire loose / sensor missing
  if (mv < 50.0 || mv > 3200.0) { tempValid = false; return; }

  // 3.3V -- NTC -- pin -- 10k -- GND  =>  R_ntc = R_fixed * (Vcc / V - 1)
  float rNtc = THERM_R_FIXED * (THERM_VCC_MV / mv - 1.0);
  if (rNtc <= 0) { tempValid = false; return; }

  float invT = log(rNtc / THERM_R_NOM) / THERM_BETA + 1.0 / 298.15;
  currentTemp = 1.0 / invT - 273.15;
  tempValid = true;
}

void readGPS() {
  while (gpsSerial.available() > 0) gps.encode(gpsSerial.read());
  if (gps.location.isValid() && gps.location.isUpdated()) {
    currentLat = gps.location.lat();
    currentLng = gps.location.lng();
  }
}

void saveOffline() {
  OfflineRecord r = { currentLat, currentLng, tempValid ? currentTemp : 0.0f };
  if (offlineCount < MAX_OFFLINE) {
    offlineBuf[offlineCount++] = r;
  } else {                                   // full: drop the oldest
    for (int i = 1; i < MAX_OFFLINE; i++) offlineBuf[i - 1] = offlineBuf[i];
    offlineBuf[MAX_OFFLINE - 1] = r;
  }
}

// Reads a number after "key": in a flat JSON reply, e.g. {"call":0,"geo":0,"value":42.5}
bool jsonNumber(const String& json, const char* key, float& out) {
  String k = String("\"") + key + "\":";
  int i = json.indexOf(k);
  if (i < 0) return false;
  i += k.length();
  int end = i;
  while (end < (int)json.length() && json[end] != ',' && json[end] != '}') end++;
  out = json.substring(i, end).toFloat();
  return true;
}

void sendToServer(bool emergency) {
  String json = "{\"lat\":" + String(currentLat, 6) +
                ",\"lng\":" + String(currentLng, 6) +
                ",\"temp\":" + String(tempValid ? currentTemp : 0.0f, 2) +
                ",\"btn\":" + String(emergency ? 1 : 0);
  if (offlineCount > 0) {
    json += ",\"offline_batch\":[";
    for (int i = 0; i < offlineCount; i++) {
      if (i) json += ",";
      json += "{\"lat\":" + String(offlineBuf[i].lat, 6) +
              ",\"lng\":" + String(offlineBuf[i].lng, 6) +
              ",\"temp\":" + String(offlineBuf[i].temp, 2) + "}";
    }
    json += "]";
  }
  json += "}";

  HTTPClient http;
  http.begin(SERVER_URL);
  http.setConnectTimeout(2000);
  http.setTimeout(HTTP_TIMEOUT_MS);
  http.addHeader("Content-Type", "application/json");
  lastHttpCode = http.POST(json);

  if (lastHttpCode == 200) {
    String reply = http.getString();
    float v;
    if (jsonNumber(reply, "value", v)) hsiValue = v;
    if (jsonNumber(reply, "call", v)) {
      bool c = (v >= 1);
      if (c && !isBeingCalled) callStart = millis();   // ring pattern starts fresh
      isBeingCalled = c;
    }
    if (jsonNumber(reply, "geo", v)) {
      bool g = (v >= 1);
      if (g && !isGeofenceBreached) zoneStart = millis();
      isGeofenceBreached = g;
    }
    haveServerData   = true;
    lastServerOkTime = millis();
    offlineCount     = 0;                   // buffer delivered
  } else {
    saveOffline();
  }
  http.end();
}

// =====================================================
void loop() {
  unsigned long now = millis();

  // 1. Emergency button
  if (buttonPressedFlag) {
    buttonPressedFlag = false;
    emergencyUntil = now + EMERGENCY_HOLD_MS;
    emergencyStart = now;
    lastSendTime   = 0;                     // send right away
    Serial.println(">>> EMERGENCY BUTTON PRESSED");
  }
  bool emergency = (now < emergencyUntil);

  wifiWatchdog(now);

  // 2. Sensors
  readGPS();
  readThermistor();

  // 3. Server link (every 1 s, or at once after a button press)
  if (lastSendTime == 0 || now - lastSendTime >= SEND_INTERVAL_MS) {
    lastSendTime = now;
    if (WiFi.status() == WL_CONNECTED) sendToServer(emergency);
    else { lastHttpCode = 0; saveOffline(); }
    now = millis();                         // HTTP may have taken time
  }
  bool serverLost = (now - lastServerOkTime > SERVER_LOST_MS);
  if (serverLost) { isBeingCalled = false; isGeofenceBreached = false; }

  // 4. Alert level from HSI
  AlertLevel newLevel = LEVEL_NORMAL;
  if (haveServerData && !serverLost) {
    if (hsiValue > HSI_DANGER)              newLevel = LEVEL_DANGER;
    else if (hsiValue >= HSI_ATTENTION)     newLevel = LEVEL_ATTENTION;
  }
  if (newLevel != alertLevel) { alertLevel = newLevel; levelStartTime = now; }
  unsigned long inLevel = now - levelStartTime;

  // 5. LED + sound (same priority order)
  SoundMode snd = SND_NONE;
  unsigned long sndStart = now;

  if (isBeingCalled) {                                   // P1: supervisor call - purple blink + ring-ring
    if (now % 600 < 300) setRGB(255, 0, 255); else setRGB(0, 0, 0);
    snd = SND_CALL; sndStart = callStart;
  }
  else if (isGeofenceBreached) {                         // P2: geofence - blue + double beep
    setRGB(0, 0, 255);
    snd = SND_ZONE; sndStart = zoneStart;
  }
  else if (emergency) {                                  // P3: button - fast red/white + 3 quick beeps
    if (now % 200 < 100) setRGB(255, 0, 0); else setRGB(255, 255, 255);
    snd = SND_SOS; sndStart = emergencyStart;
  }
  else if (alertLevel == LEVEL_DANGER) {                 // P4: HSI > 100 - red heartbeat
    unsigned long c = now % 1000;
    if (c < 150 || (c > 250 && c < 400)) setRGB(255, 0, 0); else setRGB(0, 0, 0);
    snd = SND_DANGER; sndStart = levelStartTime;        // siren every 10 s
  }
  else if (alertLevel == LEVEL_ATTENTION) {              // P5: HSI 90-100 - yellow blink
    if (now % 1000 < 500) setRGB(255, 255, 0); else setRGB(0, 0, 0);
    snd = SND_CAUTION; sndStart = levelStartTime;       // tik-tik every 10 s
  }
  else if (serverLost) {                                 // no server: cyan blink every 2 s
    if (now % 2000 < 150) setRGB(0, 255, 255); else setRGB(0, 0, 0);
  }
  else {                                                 // P6: normal - green breathing
    float breath = (exp(sin(now / 1000.0 * PI)) - 0.36787944) * 108.0;
    setRGB(0, (int)breath, 0);
  }

  setSound(snd, sndStart);

  // 6. Status line every second
  if (now - lastPrintTime >= 1000) {
    lastPrintTime = now;
    Serial.print("WiFi:");   Serial.print(WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString() : String("--"));
    Serial.print(" | HTTP:"); Serial.print(lastHttpCode);
    Serial.print(" | Temp:"); if (tempValid) Serial.print(currentTemp, 1); else Serial.print("ERR");
    if (USE_FIXED_TEMP) Serial.print("(fixed)");
    Serial.print("C | GPS sats:"); Serial.print(gps.satellites.isValid() ? gps.satellites.value() : 0);
    Serial.print(" "); Serial.print(currentLat, 6); Serial.print(","); Serial.print(currentLng, 6);
    Serial.print(" | HSI:"); Serial.print(hsiValue, 1);
    Serial.print("% | call:"); Serial.print(isBeingCalled);
    Serial.print(" geo:");   Serial.print(isGeofenceBreached);
    Serial.print(" btn:");   Serial.print(emergency);
    Serial.print(" buzz:");  Serial.print(buzzerOn);
    Serial.print(" | RSSI:"); Serial.print(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0);
    Serial.print(" | buffer:"); Serial.println(offlineCount);
  }
}
