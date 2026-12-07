/*
 * Hostel Attendance Gate Controller — ESP32-WROOM-32 (Arduino IDE)
 *
 * Components & Exact Wiring:
 *   - HC-SR501 PIR   : VCC -> VIN (5V), GND -> GND, OUT -> GPIO 2
 *       (Note: GPIO 2 is a boot/strapping pin on ESP32-WROOM-32. If serial flashing
 *        fails, temporarily unplug PIR OUT from GPIO 2 while uploading.)
 *   - Green LED (+)  -> 220 ohm resistor -> GPIO 13 | (-) -> GND
 *   - Red LED   (+)  -> 220 ohm resistor -> GPIO 26 | (-) -> GND
 *   - Active Buzzer (+) -> 1k ohm resistor -> GPIO 14 | (-) -> GND
 *
 * Syncs with the Flask backend (/api/hardware/esp32/signal) over Wi-Fi/HTTPS:
 *   - "present" -> Green LED ON + one 500 ms confirmation beep
 *   - "unknown" -> Red LED ON, buzzer OFF
 *   - "idle"    -> Both LEDs and buzzer OFF
 *   - PIR motion only logs Motion_Detected to /api/hardware/esp32/motion and
 *     never determines attendance.
 */

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include "arduino_secrets.h"

// -------- 1. LOAD CREDENTIALS FROM LOCAL arduino_secrets.h --------
const char* WIFI_SSID     = SECRET_WIFI_SSID;
const char* WIFI_PASSWORD = SECRET_WIFI_PASSWORD;
const char* SERVER_BASE   = SECRET_SERVER_BASE;
const char* ESP32_KEY     = SECRET_ESP32_KEY;
const char* DEVICE_NAME   = "Hostel-Gate-ESP32-01";

// -------- 2. PIN DEFINITIONS (ESP32-WROOM-32) --------
const int PIN_PIR        = 2;   // HC-SR501 PIR Motion Sensor OUT (motion log only)
const int PIN_GREEN_LED  = 13;  // Green LED via 220 ohm resistor
const int PIN_RED_LED    = 26;  // Red LED via 220 ohm resistor
const int PIN_BUZZER     = 14;  // Active Buzzer via 1k ohm resistor

// -------- 3. TIMING CONSTANTS --------
const unsigned long SCAN_INTERVAL_MS    = 500;   // 500 ms signal polling interval
const unsigned long HOLD_DURATION_MS    = 2000;  // Keep Green/Red LED ON for 2s
const unsigned long BUZZER_BEEP_MS      = 500;   // One 500 ms confirmation beep on new "present"
const unsigned long MOTION_COOLDOWN_MS  = 5000;

unsigned long lastPollMs        = 0;
unsigned long indicatorUntilMs  = 0;
unsigned long lastMotionSentMs  = 0;
unsigned long buzzerStartedAtMs = 0;
long lastHandledSeq             = -1;
bool beepedDuringPresent        = false;
bool buzzerActive               = false;
String activeDisplayState       = "idle";

// Persistent TLS/HTTP clients for fast keep-alive polling without per-poll TLS handshakes
WiFiClientSecure signalClient;
HTTPClient signalHttp;

void startBuzzerBeep() {
  digitalWrite(PIN_BUZZER, HIGH);
  buzzerStartedAtMs = millis();
  buzzerActive = true;
}

void stopBuzzer() {
  buzzerActive = false;
  digitalWrite(PIN_BUZZER, LOW);
}

void updateBuzzer() {
  if (buzzerActive && (millis() - buzzerStartedAtMs >= BUZZER_BEEP_MS)) {
    stopBuzzer();
  }
}

void setOutputs(const String& state, bool triggerBeep) {
  if (state == "present") {
    digitalWrite(PIN_GREEN_LED, HIGH);
    digitalWrite(PIN_RED_LED, LOW);
    if (triggerBeep) {
      startBuzzerBeep();
    }
  } else if (state == "unknown") {
    digitalWrite(PIN_GREEN_LED, LOW);
    digitalWrite(PIN_RED_LED, HIGH);
    stopBuzzer();
  } else {
    digitalWrite(PIN_GREEN_LED, LOW);
    digitalWrite(PIN_RED_LED, LOW);
    stopBuzzer();
  }
}

long parseSeq(const String& json) {
  int idx = json.indexOf("\"seq\":");
  if (idx < 0) return -1;
  int start = idx + 6;
  while (start < (int)json.length() && (json[start] == ' ' || json[start] == ':')) start++;
  return json.substring(start).toInt();
}

String parseState(const String& json) {
  if (json.indexOf("\"state\":\"present\"") >= 0 || json.indexOf("\"state\": \"present\"") >= 0) {
    return "present";
  }
  if (json.indexOf("\"state\":\"unknown\"") >= 0 || json.indexOf("\"state\": \"unknown\"") >= 0) {
    return "unknown";
  }
  return "idle";
}

bool beginHttpRequest(HTTPClient& http, WiFiClientSecure& secureClient, const String& url) {
  http.setTimeout(3500);
  if (url.startsWith("https://")) {
    if (!secureClient.connected()) {
      secureClient.setInsecure();
    }
    return http.begin(secureClient, url);
  }
  return http.begin(url);
}

void sendPirMotionAlert() {
  if (WiFi.status() != WL_CONNECTED) return;
  WiFiClientSecure motionClient;
  HTTPClient http;
  String url = String(SERVER_BASE) + "/api/hardware/esp32/motion";
  if (!beginHttpRequest(http, motionClient, url)) return;
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-ESP32-Key", ESP32_KEY);
  String body = String("{\"device_name\":\"") + DEVICE_NAME + "\"}";
  int code = http.POST(body);
  if (code > 0) {
    Serial.print("[PIR] Motion logged, HTTP ");
    Serial.println(code);
  } else {
    Serial.print("[PIR] Motion POST failed: ");
    Serial.println(http.errorToString(code));
  }
  http.end();
}

void pollCameraSignal() {
  if (WiFi.status() != WL_CONNECTED) return;
  String url = String(SERVER_BASE) + "/api/hardware/esp32/signal";
  signalHttp.setReuse(true);
  if (!beginHttpRequest(signalHttp, signalClient, url)) {
    signalHttp.end();
    signalClient.stop();
    return;
  }
  signalHttp.addHeader("X-ESP32-Key", ESP32_KEY);
  int code = signalHttp.GET();

  if (code == 200) {
    String payload = signalHttp.getString();
    String state = parseState(payload);
    long seq = parseSeq(payload);

    if (state == "present") {
      bool shouldBeep = !beepedDuringPresent;
      beepedDuringPresent = true;
      lastHandledSeq = seq;
      activeDisplayState = "present";
      indicatorUntilMs = millis() + HOLD_DURATION_MS;
      setOutputs("present", shouldBeep);
      Serial.println(shouldBeep ? "[SCAN] PRESENT -> Green LED ON + 500ms beep" : "[SCAN] PRESENT -> Green LED ON");
    } else if (state == "unknown") {
      beepedDuringPresent = false;
      lastHandledSeq = seq;
      activeDisplayState = "unknown";
      indicatorUntilMs = millis() + HOLD_DURATION_MS;
      setOutputs("unknown", false);
      Serial.println("[SCAN] UNKNOWN FACE -> Red LED ON, buzzer OFF");
    } else if (millis() >= indicatorUntilMs) {
      beepedDuringPresent = false;
      activeDisplayState = "idle";
      setOutputs("idle", false);
    }
    signalHttp.end();
  } else {
    Serial.print("[HTTP ERROR] Code: ");
    Serial.println(code);
    signalHttp.end();
    signalClient.stop();
  }
}

void handleSerialTestCommands() {
  if (!Serial.available()) return;
  String cmd = Serial.readStringUntil('\n');
  cmd.trim();
  cmd.toUpperCase();
  if (cmd == "PRESENT") {
    beepedDuringPresent = true;
    activeDisplayState = "present";
    indicatorUntilMs = millis() + HOLD_DURATION_MS;
    setOutputs("present", true);
    Serial.println("[SERIAL TEST] PRESENT -> Green LED ON + 500ms beep");
  } else if (cmd == "UNKNOWN") {
    beepedDuringPresent = false;
    activeDisplayState = "unknown";
    indicatorUntilMs = millis() + HOLD_DURATION_MS;
    setOutputs("unknown", false);
    Serial.println("[SERIAL TEST] UNKNOWN -> Red LED ON, buzzer OFF");
  } else if (cmd == "IDLE") {
    beepedDuringPresent = false;
    activeDisplayState = "idle";
    indicatorUntilMs = 0;
    setOutputs("idle", false);
    Serial.println("[SERIAL TEST] IDLE -> Both LEDs and buzzer OFF");
  }
}

void connectWiFi() {
  if (String(WIFI_SSID) == "YOUR_WIFI_NAME") {
    Serial.println("Update WIFI_SSID and WIFI_PASSWORD in arduino_secrets.h before uploading.");
    return;
  }
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print("Connecting to WiFi");
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 15000) {
    delay(400);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("Connected! ESP32 IP: ");
    Serial.println(WiFi.localIP());
  } else {
    Serial.println("WiFi timeout. Will keep retrying & Serial commands (PRESENT/UNKNOWN/IDLE) work.");
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_PIR, INPUT);
  pinMode(PIN_RED_LED, OUTPUT);
  pinMode(PIN_GREEN_LED, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);

  setOutputs("idle", false);

  // Brief startup self-test for Red LED, Green LED & Buzzer
  digitalWrite(PIN_RED_LED, HIGH);
  delay(200);
  digitalWrite(PIN_RED_LED, LOW);
  digitalWrite(PIN_GREEN_LED, HIGH);
  digitalWrite(PIN_BUZZER, HIGH);
  delay(150);
  digitalWrite(PIN_BUZZER, LOW);
  digitalWrite(PIN_GREEN_LED, LOW);

  connectWiFi();
  Serial.println("ESP32 Hostel Gate Controller Ready (500ms keep-alive signal sync).");
}

void loop() {
  updateBuzzer();
  handleSerialTestCommands();

  // Reconnect Wi-Fi if dropped
  if (WiFi.status() != WL_CONNECTED && String(WIFI_SSID) != "YOUR_WIFI_NAME") {
    static unsigned long lastRetryMs = 0;
    if (millis() - lastRetryMs >= 10000) {
      lastRetryMs = millis();
      connectWiFi();
    }
  }

  // HC-SR501 PIR Motion Sensor (logs motion only; never determines attendance)
  if (digitalRead(PIN_PIR) == HIGH && millis() - lastMotionSentMs >= MOTION_COOLDOWN_MS) {
    lastMotionSentMs = millis();
    Serial.println("[PIR] Motion detected! Logging motion event...");
    sendPirMotionAlert();
    pollCameraSignal();
    lastPollMs = millis();
  }

  // Return to idle (both LEDs and buzzer OFF) after hold window
  if (activeDisplayState != "idle" && millis() >= indicatorUntilMs) {
    beepedDuringPresent = false;
    activeDisplayState = "idle";
    setOutputs("idle", false);
  }

  // Continuous 500 ms signal poll (spaced after the completed request)
  if (millis() - lastPollMs >= SCAN_INTERVAL_MS) {
    pollCameraSignal();
    lastPollMs = millis();
  }
}
