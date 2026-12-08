/*
  HEATGUARD Watch - STEP 1: Board test
  ------------------------------------
  Checks that the ESP32 is connected, uploads correctly and talks over Serial.
  Open Serial Monitor at 115200 baud after uploading.
*/

void setup() {
  Serial.begin(115200);
  delay(1500);  // give the USB serial time to start

#ifdef LED_BUILTIN
  pinMode(LED_BUILTIN, OUTPUT);
#endif

  Serial.println();
  Serial.println("=== HEATGUARD STEP 1: BOARD TEST ===");
  Serial.print("Chip model   : "); Serial.println(ESP.getChipModel());
  Serial.print("Chip cores   : "); Serial.println(ESP.getChipCores());
  Serial.print("CPU MHz      : "); Serial.println(ESP.getCpuFreqMHz());
  Serial.print("Flash size MB: "); Serial.println(ESP.getFlashChipSize() / (1024 * 1024));
#ifdef LED_BUILTIN
  Serial.print("Built-in LED : GPIO "); Serial.println(LED_BUILTIN);
#else
  Serial.println("Built-in LED : none on this board");
#endif
  Serial.println("====================================");
}

void loop() {
  static unsigned long count = 0;
  Serial.print("Alive: "); Serial.println(count++);

#ifdef LED_BUILTIN
  digitalWrite(LED_BUILTIN, HIGH);
  delay(500);
  digitalWrite(LED_BUILTIN, LOW);
  delay(500);
#else
  delay(1000);
#endif
}
