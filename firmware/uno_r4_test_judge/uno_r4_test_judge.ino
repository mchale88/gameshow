/*
  TEST judges on an Arduino UNO R4 WiFi - one board = up to 6 judge buttons
  (same network protocol as the ESP32 judge buttons, for trying the system out)

    pin D2 -> judge 1     pin D5 -> judge 4
    pin D3 -> judge 2     pin D6 -> judge 5
    pin D4 -> judge 3     pin D7 -> judge 6

  Arduino IDE:
    Boards Manager -> "Arduino UNO R4 Boards". Board: "Arduino UNO R4 WiFi".
    Fill in WIFI_SSID / WIFI_PASS below, upload, open Serial Monitor at 115200.

  Pressing a button - any of these:
    * a push button (or jumper wire) from D2..D7 to GND
    * type the judge number  1..6  + Enter in the Serial Monitor  (p = judge 1)

  Judges 5 and 6 only count if they exist in the control panel (Settings).

  The 12x8 LED matrix (columns 0..11, row 7 = bottom):

      row 1  . . . . . . . . . . # #   judge 6
      row 2  . . . . . . . . # # . .   judge 5
      row 3  . . . . . . # # . . . .   judge 4
      row 4  . . . . # # . . . . . .   judge 3
      row 5  . . # # . . . . . . . .   judge 2
      row 6  # # . . . . . . . . . .   judge 1
      row 7  # # # # # # # # # # # #   status light

    status row: solid = connected to server, slow blink = WiFi OK but no server,
                fast blink = joining WiFi
    judge step: lit = that judge has pressed - stays lit until reset/undo in the
                control panel; blinking = press being sent
  The orange "L" LED is on while any judge is lit.
*/
#include <WiFiS3.h>
#include <WiFiUdp.h>
#include "Arduino_LED_Matrix.h"

// ======================= settings =======================
const char* WIFI_SSID = "YourWiFi";
const char* WIFI_PASS = "YourPassword";
const char* SERVER_IP = "10.1.0.158";       // the PC running server.py ("" = auto-discover)
const int   NUM_JUDGES     = 6;             // 1..6
const int   FIRST_JUDGE_ID = 1;             // pin D2 = this judge, D3 = next, ...
const int   FIRST_PIN      = 2;             // D2
// ========================================================

static_assert(NUM_JUDGES >= 1 && NUM_JUDGES <= 6, "NUM_JUDGES must be 1..6");
const uint16_t UDP_PORT = 4210;

struct Judge {
  int  id, pin;
  bool lit;
  bool pending;           // press sent, waiting for the server's answer
  int  tries;
  unsigned long lastSend;
  int  lastReading, stable;
  unsigned long lastChange;
};
Judge judges[6];

WiFiUDP udp;
ArduinoLEDMatrix matrix;

IPAddress server;
bool fixedServer = false;
unsigned long lastHeard = 0, lastHello = 0, lastWifiAttempt = 0;
int  helloNext = 0;
bool wasUp = false;

// ------------------------------------------------------------ LED matrix
uint8_t frame[8][12];

void showMatrix(bool wifiUp, bool connected) {
  static uint8_t prev[8][12];
  static bool first = true;
  unsigned long t = millis();
  bool fastBlink = (t / 150) % 2, slowBlink = (t / 500) % 2;
  memset(frame, 0, sizeof(frame));

  // Bottom row = status light, always there:
  //   solid = connected to server, slow blink = WiFi OK but no server, fast blink = joining WiFi
  bool status = !wifiUp ? fastBlink : connected ? true : slowBlink;
  for (int c = 0; c < 12; c++) frame[7][c] = status;

  // Staircase: judge 1 = 2 pixels just above the status row at the left,
  // each next judge one row higher and two columns to the right.
  //   row 6: judge 1 (cols 0-1)   row 5: judge 2 (cols 2-3) ... row 1: judge 6 (cols 10-11)
  // A step stays lit until the server says otherwise (reset / undo in the control panel),
  // and blinks while its press is being sent.
  for (int i = 0; i < NUM_JUDGES; i++) {
    bool on = judges[i].lit || (judges[i].pending && fastBlink);
    int r = 6 - i, c = i * 2;
    frame[r][c] = frame[r][c + 1] = on;
  }
  if (first || memcmp(prev, frame, sizeof(frame))) {   // redraw only on change
    matrix.renderBitmap(frame, 8, 12);
    memcpy(prev, frame, sizeof(frame));
    first = false;
  }
}

// ------------------------------------------------------------ network
IPAddress broadcastAddr() {
  IPAddress ip = WiFi.localIP(), m = WiFi.subnetMask();
  return IPAddress(ip[0] | (~m[0] & 0xFF), ip[1] | (~m[1] & 0xFF),
                   ip[2] | (~m[2] & 0xFF), ip[3] | (~m[3] & 0xFF));
}

void sendMsg(const char* fmt, int a, int b = 0) {
  char buf[40];
  snprintf(buf, sizeof(buf), fmt, a, b);
  IPAddress to = (server != IPAddress(0, 0, 0, 0)) ? server : broadcastAddr();
  udp.beginPacket(to, UDP_PORT);
  udp.write((const uint8_t*)buf, strlen(buf));
  udp.endPacket();
}

Judge* findJudge(int id) {
  for (int i = 0; i < NUM_JUDGES; i++)
    if (judges[i].id == id) return &judges[i];
  return nullptr;
}

void updateLampLed() {
  bool any = false;
  for (int i = 0; i < NUM_JUDGES; i++) any |= judges[i].lit;
  digitalWrite(LED_BUILTIN, any ? HIGH : LOW);
}

void setLamp(Judge& j, bool on) {
  if (on != j.lit) {
    Serial.print("Judge "); Serial.print(j.id);
    Serial.println(on ? ": LAMP ON - wants you!" : ": lamp off");
  }
  j.lit = on;
  updateLampLed();
}

void startPress(Judge& j) {
  if (j.lit) {
    Serial.print("(judge "); Serial.print(j.id); Serial.println(" already pressed - waiting for next contestant)");
    return;
  }
  Serial.print("PRESS judge "); Serial.println(j.id);
  j.pending = true;
  j.tries = 0;
  j.lastSend = 0;
}

void tryWifi() {
  Serial.print("Joining WiFi '"); Serial.print(WIFI_SSID); Serial.println("' ...");
  WiFi.begin(WIFI_SSID, WIFI_PASS);  // blocks a few seconds
  lastWifiAttempt = millis();
}

// ------------------------------------------------------------ setup / loop
void setup() {
  Serial.begin(115200);
  unsigned long t0 = millis();
  while (!Serial && millis() - t0 < 2000) {}
  pinMode(LED_BUILTIN, OUTPUT);
  matrix.begin();

  Serial.println("\n=== UNO R4 WiFi test judges ===");
  for (int i = 0; i < NUM_JUDGES; i++) {
    judges[i] = Judge{FIRST_JUDGE_ID + i, FIRST_PIN + i, false, false, 0, 0, HIGH, HIGH, 0};
    pinMode(judges[i].pin, INPUT_PULLUP);
    Serial.print("  pin D"); Serial.print(judges[i].pin);
    Serial.print(" -> judge "); Serial.println(judges[i].id);
  }
  if (WiFi.status() == WL_NO_MODULE) {
    Serial.println("!! WiFi module not responding");
    while (true) {}
  }
  if (strlen(SERVER_IP) && server.fromString(SERVER_IP)) fixedServer = true;
  Serial.println("Type a judge number (1-6) + Enter to press, or short D2..D7 to GND.");
  tryWifi();
}

void loop() {
  unsigned long now = millis();
  bool up = WiFi.status() == WL_CONNECTED && WiFi.localIP() != IPAddress(0, 0, 0, 0);

  if (up && !wasUp) {
    Serial.print("WiFi OK - my IP "); Serial.print(WiFi.localIP());
    Serial.print(", sending to "); Serial.println(fixedServer ? server : broadcastAddr());
    udp.stop();
    udp.begin(UDP_PORT);
    lastHello = 0;
  }
  if (!up && wasUp) {
    Serial.println("WiFi lost");
    if (!fixedServer) server = IPAddress(0, 0, 0, 0);
    lastHeard = 0;
  }
  wasUp = up;

  // ---- serial "buttons": 1..6 (p = first judge) ----
  while (Serial.available()) {
    char ch = Serial.read();
    int n = (ch == 'p' || ch == 'P') ? 1 : (ch >= '1' && ch <= '9') ? ch - '0' : 0;
    if (n >= 1 && n <= NUM_JUDGES) startPress(judges[n - 1]);
    else if (n) { Serial.print("(no judge on input "); Serial.print(n); Serial.println(")"); }
  }

  // ---- real buttons / jumpers on D2..D7 (debounced, fire on press-down) ----
  for (int i = 0; i < NUM_JUDGES; i++) {
    Judge& j = judges[i];
    int r = digitalRead(j.pin);
    if (r != j.lastReading) { j.lastChange = now; j.lastReading = r; }
    if (now - j.lastChange > 25 && r != j.stable) {
      j.stable = r;
      if (j.stable == LOW) startPress(j);
    }
  }

  if (!up) {
    for (int i = 0; i < NUM_JUDGES; i++) judges[i].pending = false;
    if (WiFi.status() != WL_CONNECTED && now - lastWifiAttempt > 10000) tryWifi();
    showMatrix(false, false);
    return;
  }

  bool connected = lastHeard && now - lastHeard < 10000;

  // ---- incoming: "LIT <state> <judge>" ----
  while (udp.parsePacket() > 0) {
    char buf[32] = {0};
    udp.read(buf, sizeof(buf) - 1);
    int state = -1, id = -1;
    if (sscanf(buf, "LIT %d %d", &state, &id) == 2) {
      if (!connected) { Serial.print("Server found at "); Serial.println(udp.remoteIP()); connected = true; }
      if (!fixedServer) server = udp.remoteIP();
      lastHeard = now;
      Judge* j = findJudge(id);
      if (j) {
        if (j->pending && state != 1) {
          Serial.print("(server ignored judge "); Serial.print(id);
          Serial.println(" - PAUSED, or that judge ID isn't in Settings?)");
        }
        j->pending = false;
        setLamp(*j, state == 1);
      }
    }
  }
  connected = lastHeard && now - lastHeard < 10000;
  if (!connected && !fixedServer) server = IPAddress(0, 0, 0, 0);

  // ---- send / retry presses until the server answers ----
  for (int i = 0; i < NUM_JUDGES; i++) {
    Judge& j = judges[i];
    if (j.pending && now - j.lastSend > 120) {
      if (j.tries++ < 15) {
        sendMsg("PRESS %d", j.id);
        j.lastSend = now;
      } else {
        j.pending = false;
        Serial.println("!! no answer from server - is server.py running? firewall?");
      }
    }
  }

  // ---- heartbeat: one judge at a time, every judge every 2 s ----
  if (now - lastHello > 2000UL / NUM_JUDGES) {
    sendMsg("HELLO %d %d", judges[helloNext].id, (int)WiFi.RSSI());
    helloNext = (helloNext + 1) % NUM_JUDGES;
    lastHello = now;
  }

  showMatrix(true, connected);
}
