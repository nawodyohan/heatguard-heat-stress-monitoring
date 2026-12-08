/*
  HEATGUARD base station v1.1  (microclimate probe: Ta, RH, Tg, Va)
  -----------------------------------------------------------------
  Board: ESP32 DevKit (Arduino IDE board = "ESP32 Dev Module")

  Wiring
    Ta / RH sensor (I2C)  : SDA -> GPIO 21, SCL -> GPIO 22, VCC 3.3V, GND
                            (auto-detects SHT30/SHT31/SHT35 @0x44/0x45 or AHT10/AHT20 @0x38)
    DS18B20 globe probe   : DATA -> GPIO 4 (+ 4.7k resistor DATA to 3.3V), red 3.3V, black GND
                            tip in the centre of the 4 cm matte-black globe
    HN3806-AB-600 encoder : white (A) -> GPIO 19, green (B) -> GPIO 18
     (wind cups on shaft)   red -> 5V (VIN), black -> GND, shield -> GND
                            NPN open-collector outputs: ESP32 internal pull-ups are used.
                            (If counts are missing, add 4.7k from each wire to 3.3V. NEVER pull up to 5V.)

  Every 5 s it POSTs {"Ta","RH","Tg","Va"} to the server (/api/station).
  The server does the ISO 7726 MRT (globe D = 0.04 m) and the Belding-Hatch HSI per worker profile.

  Libraries: "OneWire" + "DallasTemperature" (Library Manager). Nothing else needed.
*/

#include <WiFi.h>
#include <HTTPClient.h>
#include <Wire.h>
#include <OneWire.h>
#include <DallasTemperature.h>

// ================== SETTINGS ==================
const char* WIFI_SSID     = "YOUR_WIFI_NAME";
const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
const char* SERVER_URL    = "http://YOUR_PC_IP:5000/api/station";

#define PIN_SDA      21
#define PIN_SCL      22
#define PIN_DS18B20  4
#define PIN_ENC_A    19     // white
#define PIN_ENC_B    18     // green
#define PIN_LED      2

const unsigned long SEND_EVERY_MS = 5000;

// ---- wind (Va) from the encoder ----
const float ENC_PPR      = 600.0;  // HN3806-AB-600: 600 pulses per turn on channel A
const float CUP_RADIUS_M = 0.045;  // shaft centre -> cup centre = 4.5 cm (3 cups, each 4 cm diameter)
const float CUP_FACTOR   = 2.5;    // cup anemometer factor (air speed / cup speed), ~2.2-3.0
const float VA_OFFSET    = 0.0;    // starting wind (m/s) the cups need to turn
// Va = CUP_FACTOR * (2*pi*r * rev/s) + VA_OFFSET
// For the report: calibrate against a reference anemometer and replace CUP_FACTOR / VA_OFFSET.

// calibration offsets (compare with a reference meter)
float CAL_TA = 0.0, CAL_RH = 0.0, CAL_TG = 0.0;
// ==============================================

OneWire oneWire(PIN_DS18B20);
DallasTemperature globe(&oneWire);

enum { TH_NONE, TH_SHT3X, TH_AHT } thType = TH_NONE;
uint8_t thAddr = 0;

volatile uint32_t encCount = 0;
void IRAM_ATTR encISR() { encCount++; }

unsigned long lastSend = 0, lastWindT = 0;
int lastHttp = 0;

// ---------- I2C Ta/RH sensors (no library needed) ----------
bool i2cHere(uint8_t a) { Wire.beginTransmission(a); return Wire.endTransmission() == 0; }

uint8_t crc8(const uint8_t* d, int n) {
  uint8_t c = 0xFF;
  for (int i = 0; i < n; i++) { c ^= d[i]; for (int b = 0; b < 8; b++) c = (c & 0x80) ? (c << 1) ^ 0x31 : c << 1; }
  return c;
}

void detectTH() {
  if (i2cHere(0x44)) { thType = TH_SHT3X; thAddr = 0x44; }
  else if (i2cHere(0x45)) { thType = TH_SHT3X; thAddr = 0x45; }
  else if (i2cHere(0x38)) {
    thType = TH_AHT; thAddr = 0x38;
    Wire.beginTransmission(0x38); Wire.write(0xBE); Wire.write(0x08); Wire.write(0x00); Wire.endTransmission();
    delay(20);
  }
  Serial.print("I2C devices:");
  for (uint8_t a = 1; a < 127; a++) if (i2cHere(a)) Serial.printf(" 0x%02X", a);
  Serial.println();
  if (thType == TH_SHT3X) Serial.println("Ta/RH sensor: SHT3x");
  else if (thType == TH_AHT) Serial.println("Ta/RH sensor: AHT10/AHT20");
  else Serial.println("Ta/RH sensor NOT found (check SDA 21 / SCL 22). Send me the I2C address above.");
}

bool readTaRh(float &ta, float &rh) {
  uint8_t d[7];
  if (thType == TH_SHT3X) {
    Wire.beginTransmission(thAddr); Wire.write(0x24); Wire.write(0x00);   // single shot, high repeatability
    if (Wire.endTransmission() != 0) return false;
    delay(20);
    if (Wire.requestFrom(thAddr, (uint8_t)6) != 6) return false;
    for (int i = 0; i < 6; i++) d[i] = Wire.read();
    if (crc8(d, 2) != d[2] || crc8(d + 3, 2) != d[5]) return false;
    ta = -45.0 + 175.0 * ((d[0] << 8) | d[1]) / 65535.0;
    rh = 100.0 * ((d[3] << 8) | d[4]) / 65535.0;
  } else if (thType == TH_AHT) {
    Wire.beginTransmission(thAddr); Wire.write(0xAC); Wire.write(0x33); Wire.write(0x00);
    if (Wire.endTransmission() != 0) return false;
    delay(85);
    if (Wire.requestFrom(thAddr, (uint8_t)6) != 6) return false;
    for (int i = 0; i < 6; i++) d[i] = Wire.read();
    if (d[0] & 0x80) return false;                                          // still busy
    uint32_t h = ((uint32_t)d[1] << 12) | ((uint32_t)d[2] << 4) | (d[3] >> 4);
    uint32_t t = (((uint32_t)d[3] & 0x0F) << 16) | ((uint32_t)d[4] << 8) | d[5];
    rh = h * 100.0 / 1048576.0;
    ta = t * 200.0 / 1048576.0 - 50.0;
  } else return false;
  return ta > -20 && ta < 70 && rh >= 0 && rh <= 100;
}

bool readTg(float &tg) {
  globe.requestTemperatures();
  tg = globe.getTempCByIndex(0);
  return tg != DEVICE_DISCONNECTED_C && tg > -20 && tg < 90 && tg != 85.0;  // 85 = DS18B20 power-up error
}

// wind speed from pulses counted since the last call
float readVa(float &rps) {
  unsigned long now = millis();
  noInterrupts(); uint32_t n = encCount; encCount = 0; interrupts();
  float dt = (now - lastWindT) / 1000.0; lastWindT = now;
  if (dt <= 0) { rps = 0; return 0; }
  rps = n / ENC_PPR / dt;
  if (rps < 0.02) return 0;                                                 // cups stopped
  return CUP_FACTOR * (2.0 * PI * CUP_RADIUS_M * rps) + VA_OFFSET;
}

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED) return;
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print("WiFi connecting");
  unsigned long t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) {
    digitalWrite(PIN_LED, !digitalRead(PIN_LED)); delay(250); Serial.print(".");
  }
  Serial.println(WiFi.status() == WL_CONNECTED ? " OK " + WiFi.localIP().toString() : " failed (retry later)");
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\nHEATGUARD base station v1.1");
  pinMode(PIN_LED, OUTPUT);

  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(100000);
  detectTH();

  globe.begin();
  globe.setResolution(12);
  if (globe.getDeviceCount() == 0) Serial.println("DS18B20 (globe) NOT found on GPIO 4: check wiring + 4.7k pull-up.");
  else Serial.println("DS18B20 globe probe OK");

  pinMode(PIN_ENC_A, INPUT_PULLUP);
  pinMode(PIN_ENC_B, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_ENC_A), encISR, RISING);       // either direction counts as wind
  lastWindT = millis();

  Serial.println("Note: the 4 cm globe needs ~5-10 min to settle after moving it.");
  connectWiFi();
}

void loop() {
  if (millis() - lastSend < SEND_EVERY_MS) { delay(20); return; }
  lastSend = millis();

  float sTa = 0, sRh = 0, sTg = 0; int nA = 0, nG = 0;
  for (int i = 0; i < 3; i++) {
    float ta, rh, tg;
    if (readTaRh(ta, rh)) { sTa += ta; sRh += rh; nA++; }
    if (readTg(tg)) { sTg += tg; nG++; }
  }
  if (!nA && thType == TH_NONE) detectTH();                                  // sensor plugged in later
  float rps, va = readVa(rps);

  String json = "{\"Va\":" + String(va, 2);
  if (nA) json += ",\"Ta\":" + String(sTa / nA + CAL_TA, 2) + ",\"RH\":" + String(constrain(sRh / nA + CAL_RH, 0, 100), 1);
  if (nG) json += ",\"Tg\":" + String(sTg / nG + CAL_TG, 2);
  json += "}";

  connectWiFi();
  if (WiFi.status() == WL_CONNECTED) {
    HTTPClient http;
    http.setTimeout(4000);
    http.begin(SERVER_URL);
    http.addHeader("Content-Type", "application/json");
    lastHttp = http.POST(json);
    http.end();
  } else lastHttp = -1;

  // LED: short blink = sent OK, stays on = problem
  if (lastHttp == 200) { digitalWrite(PIN_LED, HIGH); delay(60); digitalWrite(PIN_LED, LOW); }
  else digitalWrite(PIN_LED, HIGH);

  Serial.printf("WiFi:%s | HTTP:%d | %s | cups %.2f rev/s%s%s\n",
                WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "down",
                lastHttp, json.c_str(), rps,
                nA ? "" : " | Ta/RH ERROR", nG ? "" : " | globe ERROR");
}
