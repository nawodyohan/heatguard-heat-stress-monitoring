#include <WiFi.h>
#include <HTTPClient.h>
#include <TinyGPS++.h>
#include <math.h>

// --- CLASSIC ESP32 PINS ---
#define PIN_BLUE 25
#define PIN_GREEN 26
#define PIN_RED 27
#define PIN_BUZZER 32
#define PIN_BUTTON 33
#define PIN_THERM 34
#define RXD2 16
#define TXD2 17

// --- NETWORK CONFIGURATION ---
const char* ssid = "YOUR_WIFI_NAME";        
const char* password = "YOUR_WIFI_PASSWORD";    
const char* serverName = "http://YOUR_PC_IP:5000/api/data"; 

// --- GLOBAL VARIABLES ---
float manualValue = 25.0; 
float currentTemp = 25.0; 
double currentLat = 0.0;
double currentLng = 0.0;

int currentBtnState = 0;
int lastBtnState = 0;
bool forceWebUpdate = false;

// Signal Flags from Web Server
bool isBeingCalled = false;     
bool isGeofenceBreached = false;

int currentState = 0; 
unsigned long stateStartTime = 0;
unsigned long lastRequestTime = 0;

TinyGPSPlus gps;
HardwareSerial gpsSerial(2); 

void setRGB(int r, int g, int b) {
  analogWrite(PIN_RED, 255 - r);
  analogWrite(PIN_GREEN, 255 - g);
  analogWrite(PIN_BLUE, 255 - b);
}

void setup() {
  delay(1000); 
  Serial.begin(115200);
  
  gpsSerial.begin(9600, SERIAL_8N1, RXD2, TXD2);

  pinMode(PIN_RED, OUTPUT);
  pinMode(PIN_GREEN, OUTPUT);
  pinMode(PIN_BLUE, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  
  setRGB(0, 0, 0); 
  digitalWrite(PIN_BUZZER, LOW);

  Serial.print("Connecting to Wi-Fi");
  WiFi.begin(ssid, password);
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.println("\nWi-Fi Connected!");
  
  stateStartTime = millis();
}

void loop() {
  unsigned long currentMillis = millis();

  // 1. Button Logic
  currentBtnState = (digitalRead(PIN_BUTTON) == LOW) ? 1 : 0;
  if (currentBtnState == 1 && lastBtnState == 0) {
    digitalWrite(PIN_BUZZER, HIGH);
    delay(100);
    digitalWrite(PIN_BUZZER, LOW);
    forceWebUpdate = true;
  }
  lastBtnState = currentBtnState;

  // 2. Read GPS
  while (gpsSerial.available() > 0) {
    gps.encode(gpsSerial.read());
  }
  if (gps.location.isUpdated()) {
    currentLat = gps.location.lat();
    currentLng = gps.location.lng();
  }

  // 3. Read Thermistor
  int adc = analogRead(PIN_THERM);
  if (adc > 0 && adc < 4095) {
    float resistance = 10000.0 * (4095.0 / (float)adc - 1.0);
    float steinhart = log(resistance / 10000.0) / 3950.0 + (1.0 / 298.15);
    currentTemp = (1.0 / steinhart) - 273.15;
  }

  // 4. HTTP Communication
  if ((currentMillis - lastRequestTime >= 1000) || forceWebUpdate) {
    lastRequestTime = currentMillis;
    forceWebUpdate = false;
    
    if (WiFi.status() == WL_CONNECTED) {
      HTTPClient http;
      http.begin(serverName);
      http.setTimeout(1000); 
      http.addHeader("Content-Type", "application/json");
      
      String jsonPayload = "{\"lat\":" + String(currentLat, 6) + ",\"lng\":" + String(currentLng, 6) + ",\"temp\":" + String(currentTemp, 2) + ",\"btn\":" + String(currentBtnState) + "}";
      int httpResponseCode = http.POST(jsonPayload);
      
      if (httpResponseCode > 0) {
        String payload = http.getString();
        
        // Parse manual command value
        int valueIndex = payload.indexOf("\"value\":");
        if (valueIndex > 0) {
          int commaIndex = payload.indexOf(",", valueIndex);
          int bracketIndex = payload.indexOf("}", valueIndex);
          int endIndex = commaIndex;
          if (commaIndex == -1 || (bracketIndex != -1 && bracketIndex < commaIndex)) endIndex = bracketIndex;
          manualValue = payload.substring(valueIndex + 8, endIndex).toFloat();
        }

        // Parse incoming CALL signal
        int callIndex = payload.indexOf("\"call\":");
        if (callIndex > 0) {
          int commaIdx = payload.indexOf(",", callIndex);
          int bracketIdx = payload.indexOf("}", callIndex);
          int endIdx = commaIdx;
          if (commaIdx == -1 || (bracketIdx != -1 && bracketIdx < commaIdx)) endIdx = bracketIdx;
          isBeingCalled = (payload.substring(callIndex + 7, endIdx).toInt() == 1);
        }

        // Parse incoming GEOFENCE BREACH signal
        int geoIndex = payload.indexOf("\"geo\":");
        if (geoIndex > 0) {
          int commaIdx = payload.indexOf(",", geoIndex);
          int bracketIdx = payload.indexOf("}", geoIndex);
          int endIdx = commaIdx;
          if (commaIdx == -1 || (bracketIdx != -1 && bracketIdx < commaIdx)) endIdx = bracketIdx;
          isGeofenceBreached = (payload.substring(geoIndex + 6, endIdx).toInt() == 1);
        }
      }
      http.end();
    }
  }

  // 5. Hardware Animation Loop (Priorities)
  if (isBeingCalled) {
    // PRIORITY 1: Purple Blinking
    if ((currentMillis % 600) < 300) setRGB(255, 0, 255); 
    else setRGB(0, 0, 0);
  } 
  else if (isGeofenceBreached) {
    // PRIORITY 2: Geofence Breach (Blue LED + Unique Double-Beep)
    setRGB(0, 0, 255); // Changed to BLUE
    
    int cycle = currentMillis % 1000;
    if (cycle < 100 || (cycle > 200 && cycle < 300)) {
      digitalWrite(PIN_BUZZER, HIGH); // Rapid Beep-Beep rhythm
    } else {
      digitalWrite(PIN_BUZZER, LOW);
    }
  }
  else {
    // NORMAL STATES (Green, Yellow, Red)
    int intValue = (int)manualValue; 
    int newState = 0;
    
    if (intValue < 100) newState = 0;       // Green Breathing
    else if (intValue == 100) newState = 1; // Yellow Blinking + Beep
    else if (intValue > 100) newState = 2;  // Red Heartbeat + Beep

    if (newState != currentState) {
      currentState = newState;
      stateStartTime = currentMillis; 
      digitalWrite(PIN_BUZZER, LOW);  
    }

    unsigned long timeInState = currentMillis - stateStartTime;

    if (currentState == 0) {
      float breath = (exp(sin(currentMillis / 1000.0 * PI)) - 0.36787944) * 108.0; 
      setRGB(0, (int)breath, 0);
    } 
    else if (currentState == 1) {
      if ((currentMillis % 1000) < 500) setRGB(255, 255, 0);
      else setRGB(0, 0, 0);

      if (timeInState / 2000 < 3) { 
        if (timeInState % 2000 < 1000) digitalWrite(PIN_BUZZER, HIGH);
        else digitalWrite(PIN_BUZZER, LOW);
      } else { digitalWrite(PIN_BUZZER, LOW); }
    } 
    else if (currentState == 2) {
      int beatCycle = currentMillis % 1000;
      if (beatCycle < 150 || (beatCycle > 250 && beatCycle < 400)) setRGB(255, 0, 0);
      else setRGB(0, 0, 0);

      if (timeInState / 4000 < 3) { 
        if (timeInState % 4000 < 3000) digitalWrite(PIN_BUZZER, HIGH);
        else digitalWrite(PIN_BUZZER, LOW);
      } else { digitalWrite(PIN_BUZZER, LOW); }
    }
  }
}