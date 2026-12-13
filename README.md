# Gameshow judge buttons — "‹Judge› wants you!"

A low-budget replacement for turning chairs: judges hit a physical button
(ESP32-S2 Mini over WiFi) and the big screen flips their card and shows
**"ANNA WANTS YOU!"** with a flash and a boom sound.

The buttons join the **venue's own WiFi**, and so does the PC running the
server. Each button is set up from your phone: if it can't find its WiFi it
opens a little setup hotspot with a config webpage.

```
   judge button 1   button 2   button 3   button 4          (ESP32-S2 Minis)
          \            |          |          /
           ---------- venue WiFi (2.4 GHz) ---------- PC running server.py
                                                        ├─> big screen    http://PC:8080/
                                                        └─> control panel http://PC:8080/control
```

No usable venue WiFi? Turn a spare ESP32 into a WiFi network for the show
(see "No venue WiFi?" at the end).

## 1. Run the server (any PC, Mac, Linux or Raspberry Pi)

Needs only Python 3.8+ — **no packages to install**.

```
python server.py
```

It prints the addresses to open, e.g.

```
  Stage display : http://192.168.1.50:8080/
  Control panel : http://192.168.1.50:8080/control
```

* Open the **stage display** in a browser on the computer connected to the big
  screen/projector. Click once (enables sound + fullscreen; `F` toggles fullscreen).
* Open the **control panel** on the operator's laptop/phone (same WiFi).
* Windows: when the firewall asks, allow Python on *private* networks
  (both the web page and the buttons need it).
* Other port: `python server.py 9000`.

## 2. Configure names

In the control panel → **Settings**: show title, judge IDs and names.
Saved to `config.json` (you can also edit that file directly).

`only_accept_when_live` in `config.json` (default `true`): presses only count
while the control panel says **LIVE**. Pause between performances to avoid stray presses.

## 3. Run a round

Before the show, paste the running order into **Contestant queue** (one name
per line). Reorder with ↑ ↓, remove with ✕. The queue is saved in `config.json`,
so it survives a restart.

1. Click **▶ Next: ‹name›** (or Ctrl+Enter). That records the current contestant's
   result, clears the buttons and puts the next name from the queue on the big screen.
   **Bring on now** skips straight to someone further down the queue.
2. Make sure it says **LIVE**.
3. Judges press → their card flips and "NAME WANTS YOU!" appears; the button lamp lights.
   Several judges = "ANNA, BOB & CARL WANT YOU!" in press order.
4. Mistake? Click **Undo** on that judge, or **Clear presses** to redo the whole
   contestant (nothing is recorded).

Every finished contestant and which judges wanted them is listed under
**Results so far** and appended to `results.csv` (opens in Excel).

No hardware yet? Use **Test press** in the control panel, keys `1`–`9`, or
simulate a real button (same network protocol as the ESP32):

```
python fake_button.py 2
```

## Background songs

Each contestant can have their own song (mp3, m4a, wav, ogg, flac…):

* In **Contestant queue**, click **♪ Song** on a row, or drag a file onto the row.
* For whoever is on stage, use **Upload song…** in the **Music** section, or drop a
  file onto that section.

The **Music** section plays the song of the contestant on stage: Play/Pause
(key `P`), Stop, **Fade out** (3 s), a seek bar and volume. Options:

* **Start the song when the contestant comes on**: plays as soon as you click Next.
* **Fade out the music on "Next contestant"** (on by default).

**Play music on** chooses where the sound comes out:

* **this control panel**: plug the operator's computer into the PA.
* **the stage display**: plug the stage computer into the PA. Click the stage
  display once after opening it (browsers block sound until you do). The
  control panel still has all the buttons, shows the playing time, and warns you
  if no stage display is answering. If you run several stage screens, add
  `?music=off` to the address of the extra ones (`http://‹server›:8765/?music=off`)
  so only one plays.

Songs are stored in the `media/` folder next to `server.py` and linked by
contestant name in `config.json`.

## Lighting desk triggers (Art-Net / sACN)

The server can drive one DMX universe so the lighting desk reacts to the show —
e.g. a judge's spot snaps on when they press, a flash on every press, a look for
"LIVE". Set it up in the control panel → **Lighting desk**:

| Default DMX ch. | Trigger                              | Type  |
|-----------------|--------------------------------------|-------|
| 1 … 6           | Judge 1 … 6 has pressed (until reset) | level |
| 10              | Any judge presses                    | pulse |
| 11              | Next contestant / clear presses      | pulse |
| 12              | LIVE – buttons armed                 | level |
| 13              | Every judge has pressed              | level |

*Level* = channel sits at the "on" value (default 255) while true, else 0.
*Pulse* = channel goes up for the pulse length (default 500 ms), then back to 0.
Any channel can be renumbered, or set to 0 to switch it off.

1. Pick **Art-Net**, **sACN (E1.31)** or both.
2. Enter the **desk IP** (recommended), or leave it empty for Art-Net broadcast /
   sACN multicast. Pick the universe (Art-Net counts from 0, sACN from 1).
3. If the PC has more than one network card (e.g. WiFi for the buttons + a cable to
   the lighting network), set **Send from network card** to the IP on the lighting network.
4. **Save lighting**, then use **Test** on each row while patching the desk.

On the desk, use a **spare universe** as DMX input and map those channels to cue
triggers / macros / playbacks (e.g. "DMX input trigger", "remote trigger" or
"DMX in → playback level", depending on the desk). Don't send to a universe the
desk is outputting to fixtures. The universe is sent on every change and repeated
every second; sACN goes out at priority 100 (adjustable).

## 4. Build the judge buttons

Per judge: 1 × ESP32-S2 Mini, 1 big arcade/mushroom push button, USB power bank or USB charger.

| Part              | S2 Mini pin                                                  |
|-------------------|--------------------------------------------------------------|
| Push button       | `GPIO 7` and `GND` (no resistor needed)                       |
| Button lamp (opt.)| `GPIO 9` → 1 kΩ → NPN transistor/MOSFET → lamp. A small LED + 220 Ω directly to GND also works |

**Flash** `firmware/judge_button/judge_button.ino` with the Arduino IDE — the
**same file on every button**, nothing to edit:

1. Boards Manager → install **esp32 by Espressif**. Board: **LOLIN S2 Mini**.
   Tools → **USB CDC On Boot: Enabled**.
2. First upload only: hold **0**, tap **RST**, release **0**, then Upload.
   Tap **RST** afterwards.

## 5. Set up each button (from your phone)

A freshly flashed button has no WiFi saved, so it opens a setup hotspot
straight away (its lamp pulses slowly):

1. On your phone, join WiFi **`Judge1-Setup`** — password **`gameshow`**.
   The setup page opens by itself (if not, browse to `http://192.168.4.1`).
2. Set the **judge number** (1, 2, 3, 4 — must match the ID in the control panel),
   tap the venue's WiFi in the list and type its password. Server IP: leave empty.
3. **Save and restart.** The button joins the WiFi and shows a green
   "button online" dot in the control panel. Write the number on the box!

Afterwards the setup hotspot (`Judge3-Setup`, etc.) only appears when the button
**can't join its WiFi at power-up** — wrong password, out of range, or a
different venue. To change settings anyway:

* control panel → **⚙ button settings** under that judge (same page, over the WiFi), or
* **hold the big button while plugging in the power** (3 s) to open the setup hotspot.

If the setup hotspot is left unused for 3 minutes, the button restarts and tries
the WiFi again (handy when the venue router boots slower than the buttons).
If the WiFi drops **during** the show, the button just keeps reconnecting — it
never switches to setup mode mid-show.

| Onboard blue LED | Button lamp | Meaning                       |
|------------------|-------------|-------------------------------|
| fast blink       | –           | joining WiFi                  |
| slow blink       | –           | WiFi OK, looking for the server |
| follows lamp     | on          | ready / judge has pressed     |
| double blink     | slow pulse  | setup hotspot open            |

**WiFi tips:** ESP32-S2 only does **2.4 GHz**. Guest/hotel networks often
block devices from talking to each other ("client isolation") — then nothing
works; use a normal network, a cheap router, or the option below. If buttons
connect but never find the server, the network blocks broadcasts: enter the
PC's IP as *Server IP* on the setup page (give the PC a fixed IP in the router).

> **Windows:** if the network is marked *Public*, the firewall blocks the buttons.
> Settings → Network & internet → Wi-Fi → (network) → **Private network**,
> and allow Python on private networks when asked.

## Test judges on an Arduino UNO R4 WiFi

`firmware/uno_r4_test_judge/uno_r4_test_judge.ino` turns one UNO R4 WiFi into
**up to 6 judge buttons** for testing (same protocol): **D2 = judge 1, D3 = 2,
D4 = 3, D5 = 4, D6 = 5, D7 = 6** — wire buttons (or jumper wires) from those pins
to GND. Board package: **Arduino UNO R4 Boards**. Set `WIFI_SSID`, `WIFI_PASS`
and `SERVER_IP` (the PC's IP) at the top. You can also press by typing the judge
number `1`–`6` + Enter in the Serial Monitor (115200).

The LED matrix shows a **staircase**: the bottom row is the status light (solid =
connected, slow blink = no server, fast blink = joining WiFi); judge 1 is the step
just above it at the left, and each next judge is one row higher and two columns to
the right. A step lights when that judge presses and stays lit until you reset or
undo in the control panel. Judges 5 and 6 only count if you add them in the control panel's Settings.

## No venue WiFi? Make your own with a spare ESP32

Flash `firmware/wifi_hotspot/wifi_hotspot.ino` to a 5th board and power it from
USB. It creates WiFi **`GameshowNet`** (password `gameshow123`), no internet
needed. Then set every button to `GameshowNet` on its setup page, and connect
the PC (and the operator's phone) to `GameshowNet` too. Its blue LED blinks once
per connected device every 3 s. Phones may say "no internet" — choose *Stay connected*.

## Network details (for the curious)

| Direction        | Message                 | When                                     |
|------------------|-------------------------|------------------------------------------|
| button → server  | `HELLO <id> <rssi>`     | every 2 s (online status + WiFi strength) |
| button → server  | `PRESS <id>`            | on press, resent every 120 ms until answered |
| server → button  | `LIT 1 <id>` / `LIT 0 <id>` | lamp state; reply to every packet, and on reset/undo |

UDP port 4210, HTTP port 8080. You can also press via HTTP:
`curl -X POST http://PC:8080/api/press -d judge=2`.
