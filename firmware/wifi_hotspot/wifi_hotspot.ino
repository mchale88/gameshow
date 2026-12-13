/*
  WiFi hotspot for the gameshow  -  ESP32-S2 Mini (LOLIN / Wemos S2 Mini)

  OPTIONAL - only needed if the venue has no usable WiFi.
  This board makes its own little WiFi network. Everything joins it:
    - the 4 judge buttons (pick "GameshowNet" on each button's setup page)
    - the PC running server.py
    - the PC driving the big screen, and the operator's laptop/phone
      (or just use the same PC for everything)

  No internet, no router, no venue WiFi needed. Just power it from USB.

  Arduino IDE:
    Board:   "LOLIN S2 Mini"   (ESP32 core by Espressif)
    Tools -> USB CDC On Boot: Enabled
    First upload: hold "0", tap "RST", release "0", then Upload. Tap RST after.

  Onboard blue LED:
    blinks N times every 3 s = N devices connected   (handy check before the show)
    fast flicker             = hotspot failed to start (check Serial Monitor)
*/
#include <WiFi.h>

// ===== type these on each judge button's setup page =====
const char* AP_SSID = "GameshowNet";
const char* AP_PASS = "gameshow123";    // at least 8 characters
// ================================================================

const int AP_CHANNEL  = 6;              // 1, 6 or 11; change if the venue's WiFi is busy on 6
const int MAX_CLIENTS = 10;             // the default is only 4 - too few for 4 buttons + PCs
const int LED_PIN     = 15;

bool ok = false;
int lastCount = -1;

void setup() {
  Serial.begin(115200);
  pinMode(LED_PIN, OUTPUT);

  WiFi.mode(WIFI_AP);
  WiFi.softAPConfig(IPAddress(192, 168, 4, 1), IPAddress(192, 168, 4, 1), IPAddress(255, 255, 255, 0));
  ok = WiFi.softAP(AP_SSID, AP_PASS, AP_CHANNEL, 0 /*visible*/, MAX_CLIENTS);
  WiFi.setSleep(false);
  // Full power for range. If the board resets/brownouts on a weak USB supply,
  // try WIFI_POWER_15dBm instead.
  WiFi.setTxPower(WIFI_POWER_19_5dBm);

  delay(500);
  if (ok) {
    Serial.printf("Hotspot '%s' up on channel %d, address %s\n",
                  AP_SSID, AP_CHANNEL, WiFi.softAPIP().toString().c_str());
  } else {
    Serial.println("!! Hotspot failed to start (password shorter than 8 chars?)");
  }
}

void loop() {
  if (!ok) {                            // error: fast flicker forever
    digitalWrite(LED_PIN, (millis() / 80) % 2);
    delay(10);
    return;
  }

  int n = WiFi.softAPgetStationNum();
  if (n != lastCount) {
    Serial.printf("%d device(s) connected\n", n);
    lastCount = n;
  }

  // Blink once per connected device, then pause.
  for (int i = 0; i < n; i++) {
    digitalWrite(LED_PIN, HIGH); delay(150);
    digitalWrite(LED_PIN, LOW);  delay(250);
  }
  if (n == 0) {                         // nobody yet: short "alive" pulse
    digitalWrite(LED_PIN, HIGH); delay(20);
    digitalWrite(LED_PIN, LOW);
  }
  delay(3000);
}
