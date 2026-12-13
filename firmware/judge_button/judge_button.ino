/*
  Judge button for the gameshow server  -  ESP32-S2 Mini (LOLIN / Wemos S2 Mini)

  WiFi + settings are set on a webpage, not in this code:
    * On power-up the button joins the saved WiFi (the venue's own network).
    * If that fails (or nothing is saved yet) it opens its own setup hotspot
      "Judge<N>-Setup" (password: gameshow). Join it with a phone - the setup
      page opens by itself (or browse to http://192.168.4.1) - pick the WiFi,
      type the password and the judge number, Save. The button restarts and joins.
    * Hold the big button while plugging in power (3 s) to open setup on purpose.
    * While connected, the same page is at http://<button IP>/  (the control
      panel links to it).
  If the WiFi drops DURING the show the button just keeps reconnecting - it
  only opens the setup hotspot at power-up, never in the middle of a show.

  Arduino IDE  (no extra libraries needed - all built into the ESP32 core):
    Board:   "LOLIN S2 Mini"   (ESP32 core by Espressif, Boards Manager)
    Tools -> USB CDC On Boot: Enabled   (so Serial Monitor works)
    First upload: hold the "0" button, tap "RST", release "0", then Upload. Tap RST after.
    Every button gets the SAME firmware - the judge number is set on the setup page.

  Wiring:
    Push button:  GPIO 7  <->  GND        (internal pull-up, no resistor needed)
    Button lamp:  GPIO 9  ->  1k resistor -> NPN transistor / logic MOSFET -> lamp/LED strip
                  (optional; a plain LED + 220 ohm resistor to GND also works)

  Lights:
    onboard blue LED (GPIO 15)        button lamp
    fast blink  = joining WiFi         -
    slow blink  = WiFi ok, no server   -
    follows lamp = ready               on = judge has pressed
    double blink = setup hotspot open  slow pulse = "set me up"

  Protocol (UDP port 4210, plain text):
    button -> server   "HELLO <id> <rssi>"   every 2 s (heartbeat)
    button -> server   "PRESS <id>"          when pressed (retried until answered)
    server -> button   "LIT 1" / "LIT 0"     lamp state (answer to every packet)
*/
#include <WiFi.h>
#include <WiFiUdp.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Preferences.h>

// ============================ settings ============================
const char* SETUP_AP_PASS = "gameshow";            // setup hotspot password (min 8 chars, "" = open)
const unsigned long WIFI_TIMEOUT_MS    = 20000;    // how long to try the saved WiFi at power-up
const unsigned long PORTAL_RETRY_MS    = 180000;   // setup hotspot unused this long -> restart & retry WiFi
// ==================================================================

const uint16_t UDP_PORT   = 4210;
const int      BUTTON_PIN = 7;
const int      LAMP_PIN   = 9;
const int      LED_PIN    = 15;                    // onboard LED on S2 Mini

// saved settings (flash)
Preferences prefs;
String cfgSsid, cfgPass, cfgServer;
int    judgeId = 1;

WebServer web(80);
DNSServer dns;
WiFiUDP udp;
String hostname;

bool portal = false;            // true = setup hotspot mode
String portalReason;
String scanHtml;                // list of WiFi networks found
unsigned long lastPortalUse = 0;

// game state
IPAddress server;               // 0.0.0.0 until known
bool fixedServer = false;
bool lit = false;
unsigned long lastHeard = 0, lastHello = 0;
bool pressPending = false;
int  pressTries = 0;
unsigned long lastPressSend = 0;
int  lastReading = HIGH, stable = HIGH;
unsigned long lastChange = 0;
bool wasUp = false;
unsigned long lastWifiAttempt = 0;

// ------------------------------------------------------------ settings
void loadConfig() {
  prefs.begin("judge", true);
  cfgSsid   = prefs.getString("ssid", "");
  cfgPass   = prefs.getString("pass", "");
  cfgServer = prefs.getString("server", "");
  judgeId   = prefs.getInt("id", 1);
  prefs.end();
  fixedServer = cfgServer.length() && server.fromString(cfgServer);
}

void saveConfig() {
  prefs.begin("judge", false);
  prefs.putString("ssid", cfgSsid);
  prefs.putString("pass", cfgPass);
  prefs.putString("server", cfgServer);
  prefs.putInt("id", judgeId);
  prefs.end();
}

// ------------------------------------------------------------ webpage
String esc(const String& s) {
  String o;
  for (char c : s) {
    switch (c) {
      case '&': o += "&amp;"; break;
      case '<': o += "&lt;"; break;
      case '>': o += "&gt;"; break;
      case '"': o += "&quot;"; break;
      case '\'': o += "&#39;"; break;
      default: o += c;
    }
  }
  return o;
}

void scanNetworks() {
  int n = WiFi.scanNetworks();
  scanHtml = "";
  String seen = "\n";
  int shown = 0;
  for (int i = 0; i < n && shown < 15; i++) {
    String s = WiFi.SSID(i);
    if (!s.length() || seen.indexOf("\n" + s + "\n") >= 0) continue;   // skip hidden + duplicates
    seen += s + "\n";
    shown++;
    int q = WiFi.RSSI(i);
    String bars = q > -60 ? "▂▄▆█" : q > -70 ? "▂▄▆" : q > -80 ? "▂▄" : "▂";
    scanHtml += "<button type=button class=net data-s=\"" + esc(s) + "\" onclick=\"f.ssid.value=this.dataset.s;f.pass.focus()\">"
                + esc(s) + "<span>" + bars + (WiFi.encryptionType(i) == WIFI_AUTH_OPEN ? " open" : " 🔒") + "</span></button>";
  }
  if (!shown) scanHtml = "<p class=m>No networks found.</p>";
  WiFi.scanDelete();
}

String statusHtml() {
  String s;
  if (portal) {
    s = "<b>Setup mode</b> – " + esc(portalReason);
  } else {
    s = "Connected to <b>" + esc(WiFi.SSID()) + "</b> (" + String(WiFi.RSSI()) + " dBm), my IP " + WiFi.localIP().toString();
    bool found = lastHeard && millis() - lastHeard < 10000;
    s += "<br>Gameshow server: ";
    if (found) s += "<b>found</b> at " + server.toString();
    else       s += "<b>not found yet</b>";
  }
  s += "<br>Judge number <b>" + String(judgeId) + "</b> · MAC " + WiFi.macAddress();
  return s;
}

void handleRoot() {
  lastPortalUse = millis();
  if (portal && web.hasArg("rescan")) scanNetworks();
  String h = F("<!doctype html><html><head><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'><title>Judge button setup</title><style>"
    "body{font-family:system-ui,sans-serif;background:#14141b;color:#eee;max-width:440px;margin:auto;padding:16px}"
    "h2{margin:4px 0 12px}label{font-size:14px;color:#aaa;display:block;margin-top:14px}"
    "input{width:100%;box-sizing:border-box;padding:12px;margin-top:5px;font-size:17px;border-radius:8px;border:1px solid #444;background:#0f0f15;color:#fff}"
    ".save{width:100%;padding:14px;margin-top:20px;font-size:18px;border-radius:8px;border:0;background:#2f6fed;color:#fff;font-weight:700}"
    ".st{background:#262633;padding:10px 12px;border-radius:8px;font-size:14px;line-height:1.5}"
    ".net{display:flex;justify-content:space-between;width:100%;padding:10px 12px;margin-top:6px;border-radius:8px;border:1px solid #333;background:#1f1f2a;color:#fff;font-size:16px;text-align:left}"
    ".net span{color:#999;font-size:13px}.m{color:#999;font-size:13px}a{color:#8ab4ff}"
    "</style></head><body><h2>🔴 Judge button setup</h2><div class=st>");
  h += statusHtml();
  h += F("</div><form name=f method=post action=/save>"
         "<label>Judge number (1, 2, 3, 4 – must match the ID in the show control panel)</label>");
  h += "<input name=id type=number min=1 max=99 required value=\"" + String(judgeId) + "\">";
  if (portal) {
    h += F("<label>WiFi networks nearby – tap one</label>");
    h += scanHtml;
    h += F("<p class=m><a href='/?rescan=1'>↻ Scan again</a></p>");
  }
  h += "<label>WiFi name</label><input name=ssid autocomplete=off autocapitalize=off required value=\"" + esc(cfgSsid) + "\">";
  h += String("<label>WiFi password") + (cfgPass.length() ? " (leave empty to keep the saved one)" : "") + "</label>"
       "<input name=pass type=password autocomplete=off>";
  h += "<label>Server IP – leave empty to find it automatically</label>"
       "<input name=server placeholder=automatic value=\"" + esc(cfgServer) + "\">";
  h += F("<button class=save>Save and restart</button></form>"
         "<p class=m>Tip: hold the big button while plugging in power to open this setup hotspot again.</p></body></html>");
  web.send(200, "text/html", h);
}

void handleSave() {
  lastPortalUse = millis();
  int id = web.arg("id").toInt();
  if (id >= 1 && id <= 99) judgeId = id;
  String ssid = web.arg("ssid"); ssid.trim();
  String pass = web.arg("pass");
  if (!pass.length() && ssid == cfgSsid) pass = cfgPass;   // empty = keep the saved password
  String srv = web.arg("server"); srv.trim();
  IPAddress tmp;
  if (srv.length() && !tmp.fromString(srv)) srv = "";      // ignore nonsense
  cfgSsid = ssid; cfgPass = pass; cfgServer = srv;
  saveConfig();
  Serial.printf("Saved: judge %d, WiFi '%s', server '%s'\n", judgeId, cfgSsid.c_str(), cfgServer.c_str());
  web.send(200, "text/html",
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<body style='font-family:system-ui;background:#14141b;color:#eee;padding:20px'>"
    "<h2>✅ Saved</h2><p>Judge " + String(judgeId) + " is restarting and joining <b>" + esc(cfgSsid) + "</b>.</p>"
    "<p>If it can't connect, the <b>Judge" + String(judgeId) + "-Setup</b> hotspot comes back in about 20 seconds.</p>");
  delay(1500);
  ESP.restart();
}

void setupWeb() {
  web.on("/", HTTP_GET, handleRoot);
  web.on("/save", HTTP_POST, handleSave);
  web.onNotFound([]() {
    if (portal) {             // captive portal: send every phone "connectivity check" to the setup page
      web.sendHeader("Location", "http://192.168.4.1/", true);
      web.send(302, "text/plain", "");
    } else {
      web.send(404, "text/plain", "not found");
    }
  });
  web.begin();
}

// ------------------------------------------------------------ WiFi
bool joinWifi(unsigned long timeout) {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);                 // no power-save: lowest latency
  WiFi.setAutoReconnect(true);
  WiFi.begin(cfgSsid.c_str(), cfgPass.c_str());
  Serial.printf("Joining WiFi '%s'", cfgSsid.c_str());
  unsigned long t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < timeout) {
    digitalWrite(LED_PIN, (millis() / 100) % 2);
    delay(50);
    Serial.print(".");
  }
  bool ok = WiFi.status() == WL_CONNECTED;
  Serial.println(ok ? " OK" : " failed");
  return ok;
}

void startPortal(const String& why) {
  portal = true;
  portalReason = why;
  WiFi.disconnect();
  WiFi.mode(WIFI_AP_STA);               // AP for the phone, STA so we can scan
  scanNetworks();
  String apName = "Judge" + String(judgeId) + "-Setup";
  WiFi.softAPConfig(IPAddress(192, 168, 4, 1), IPAddress(192, 168, 4, 1), IPAddress(255, 255, 255, 0));
  WiFi.softAP(apName.c_str(), strlen(SETUP_AP_PASS) ? SETUP_AP_PASS : NULL);
  dns.start(53, "*", IPAddress(192, 168, 4, 1));
  lastPortalUse = millis();
  Serial.printf("SETUP HOTSPOT '%s' (password '%s') -> http://192.168.4.1   reason: %s\n",
                apName.c_str(), SETUP_AP_PASS, why.c_str());
}

bool buttonHeldAtBoot() {
  if (digitalRead(BUTTON_PIN) != LOW) return false;
  unsigned long t0 = millis();
  while (digitalRead(BUTTON_PIN) == LOW) {
    digitalWrite(LED_PIN, (millis() / 50) % 2);
    if (millis() - t0 > 3000) return true;
    delay(10);
  }
  return false;
}

// ------------------------------------------------------------ setup / loop
void setup() {
  Serial.begin(115200);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  pinMode(LAMP_PIN, OUTPUT);
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LAMP_PIN, LOW);
  delay(50);

  loadConfig();
  hostname = "judge" + String(judgeId);
  WiFi.setHostname(hostname.c_str());

  if (buttonHeldAtBoot())          startPortal("opened because the button was held at power-up.");
  else if (!cfgSsid.length())      startPortal("no WiFi saved yet.");
  else if (!joinWifi(WIFI_TIMEOUT_MS))
    startPortal("could not connect to \"" + cfgSsid + "\". Wrong password, or out of range?");

  setupWeb();
}

void sendMsg(const char* fmt, int a, int b = 0) {
  char buf[40];
  snprintf(buf, sizeof(buf), fmt, a, b);
  IPAddress to = (server != IPAddress(0, 0, 0, 0)) ? server : WiFi.broadcastIP();
  udp.beginPacket(to, UDP_PORT);
  udp.print(buf);
  udp.endPacket();
}

void setLamp(bool on) {
  lit = on;
  digitalWrite(LAMP_PIN, on ? HIGH : LOW);
}

void portalLoop() {
  unsigned long now = millis();
  dns.processNextRequest();
  // double blink on the LED, slow pulse on the lamp = "set me up"
  unsigned long p = now % 1200;
  digitalWrite(LED_PIN, p < 100 || (p > 250 && p < 350));
  digitalWrite(LAMP_PIN, (now / 1000) % 2);
  // nobody is using the setup page: maybe the venue WiFi was just slow to start - try again
  if (WiFi.softAPgetStationNum() > 0) lastPortalUse = now;
  if (cfgSsid.length() && now - lastPortalUse > PORTAL_RETRY_MS) {
    Serial.println("Setup hotspot unused - restarting to retry WiFi");
    ESP.restart();
  }
}

void gameLoop() {
  unsigned long now = millis();
  bool up = WiFi.status() == WL_CONNECTED;

  if (up && !wasUp) {                   // (re)connected
    Serial.printf("WiFi OK - IP %s, settings page http://%s/\n",
                  WiFi.localIP().toString().c_str(), WiFi.localIP().toString().c_str());
    udp.stop();
    udp.begin(UDP_PORT);
  }
  if (!up && wasUp) {
    Serial.println("WiFi lost - reconnecting");
    if (!fixedServer) server = IPAddress(0, 0, 0, 0);
    lastHeard = 0;
    lastWifiAttempt = now;
  }
  wasUp = up;

  if (!up) {                            // keep trying; never open setup mid-show
    if (now - lastWifiAttempt > 15000) {
      WiFi.disconnect();
      WiFi.begin(cfgSsid.c_str(), cfgPass.c_str());
      lastWifiAttempt = now;
    }
    digitalWrite(LED_PIN, (now / 100) % 2);
    return;
  }

  // ---- incoming: lamp state from server ----
  int len = udp.parsePacket();
  if (len > 0) {
    char buf[32] = {0};
    udp.read(buf, sizeof(buf) - 1);
    if (strncmp(buf, "LIT ", 4) == 0) {
      if (!fixedServer) server = udp.remoteIP();   // learned the server's address
      lastHeard = now;
      pressPending = false;             // any answer = press was received
      setLamp(buf[4] == '1');
    }
  }

  // ---- server silent for 10 s: go back to broadcast discovery ----
  bool connected = lastHeard && now - lastHeard < 10000;
  if (!connected && !fixedServer) server = IPAddress(0, 0, 0, 0);

  // ---- button (debounced, fires on press-down) ----
  int r = digitalRead(BUTTON_PIN);
  if (r != lastReading) { lastChange = now; lastReading = r; }
  if (now - lastChange > 25 && r != stable) {
    stable = r;
    if (stable == LOW && !lit) {
      Serial.println("PRESS");
      pressPending = true;
      pressTries = 0;
      lastPressSend = 0;
    }
  }

  // ---- send / retry the press until the server answers ----
  if (pressPending && now - lastPressSend > 120) {
    if (pressTries++ < 15) {
      sendMsg("PRESS %d", judgeId);
      lastPressSend = now;
    } else {
      pressPending = false;             // give up; heartbeat will resync lamp
    }
  }

  // ---- heartbeat ----
  if (now - lastHello > 2000) {
    sendMsg("HELLO %d %d", judgeId, WiFi.RSSI());
    lastHello = now;
  }

  // ---- onboard LED: slow blink = no server yet, otherwise mirrors lamp ----
  digitalWrite(LED_PIN, connected ? lit : ((now / 500) % 2));
}

void loop() {
  web.handleClient();
  if (portal) portalLoop();
  else gameLoop();
  delay(2);
}
