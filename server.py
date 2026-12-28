#!/usr/bin/env python3
"""
Gameshow judge-button server  ("<Judge> wants you!")

* Pure Python 3.8+ standard library - no pip install needed.
* Runs on Windows, macOS, Linux, Raspberry Pi.

Listens on:
  UDP  4210  <- ESP32 buttons ("PRESS <id>", "HELLO <id> <rssi>")
  HTTP 8080  -> /         big-screen stage display
             -> /control  operator panel
             -> /events   live updates (Server-Sent Events)
             -> /api/...  JSON API (also usable by ESP32 over HTTP / curl)
             -> /media/.. contestants' uploaded songs (media/ folder)

Run:  python server.py            (then open http://localhost:8080)
"""
import hashlib
import json
import re
import queue
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from lighting import EVENTS as LIGHT_EVENTS, Lighting

BASE = Path(__file__).resolve().parent
WEB = BASE / "web"
CONFIG_PATH = BASE / "config.json"
RESULTS_PATH = BASE / "results.csv"
MEDIA = BASE / "media"          # uploaded songs
MAX_SONG_BYTES = 300 * 1024 * 1024
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav",
               ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac",
               ".webm": "audio/webm", ".mp4": "audio/mp4"}
ONLINE_TIMEOUT = 6.0  # seconds without heartbeat before a button shows offline

DEFAULT_CONFIG = {
    "show_title": "The Voice of Our Town",
    "http_port": 8080,
    "udp_port": 4210,
    "only_accept_when_live": True,
    "queue": [],
    "songs": {},
    "curtain": "ruby",
    "music_output": "control",   # where songs play: "control" panel or "stage" display
    "judges": [
        {"id": 1, "name": "Judge 1"},
        {"id": 2, "name": "Judge 2"},
        {"id": 3, "name": "Judge 3"},
        {"id": 4, "name": "Judge 4"},
    ],
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as e:  # keep running with defaults
            print(f"!! could not read config.json ({e}), using defaults")
    else:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


class Show:
    """All game state. Every public method is thread safe."""

    def __init__(self, cfg):
        self.lock = threading.RLock()
        self.cfg = cfg
        self.live = True          # are presses accepted right now?
        self.contestant = ""
        self.presses = []         # judge ids in the order they pressed
        self.queue = [str(n) for n in cfg.get("queue", [])]  # contestants still to come
        self.history = []         # finished contestants: {"name", "judges", "time"}
        self.devices = {}         # judge id -> {"addr": (ip, port), "seen": t, "rssi": int}
        self.clients = set()      # one queue per open browser (SSE)
        self.udp = None
        self._last_online = set()
        # Art-Net / sACN output to the lighting desk
        self.lights = Lighting(on_change=self.broadcast,
                               source_name=f"Gameshow: {cfg.get('show_title', '')}"[:63])
        cfg["lighting"] = self.lights.configure(cfg.get("lighting"))
        self._sync_lights()

    # ---------- helpers ----------
    def judge_ids(self):
        return [j["id"] for j in self.cfg["judges"]]

    def judge_name(self, jid):
        for j in self.cfg["judges"]:
            if j["id"] == jid:
                return j["name"]
        return f"Judge {jid}"

    def online_ids(self):
        now = time.time()
        with self.lock:
            return {jid for jid, d in self.devices.items() if now - d["seen"] < ONLINE_TIMEOUT}

    def snapshot(self):
        online = self.online_ids()
        with self.lock:
            return {
                "title": self.cfg.get("show_title", ""),
                "live": self.live,
                "contestant": self.contestant,
                "presses": list(self.presses),
                "queue": list(self.queue),
                "history": list(self.history[-100:]),
                "curtain_rgb": self.cfg.get("curtain_rgb", [190, 20, 32]),
                "curtain": self.cfg.get("curtain", "ruby"),
                "lighting": self._lighting_snapshot(),
                "music_output": self.cfg.get("music_output", "control"),
                "songs": {n: {"title": v["title"], "url": "/media/" + v["file"]}
                          for n, v in self.cfg.get("songs", {}).items()},
                "judges": [
                    {
                        "id": j["id"],
                        "name": j["name"],
                        "pressed": j["id"] in self.presses,
                        "order": (self.presses.index(j["id"]) + 1) if j["id"] in self.presses else None,
                        "online": j["id"] in online,
                        "rssi": self.devices.get(j["id"], {}).get("rssi"),
                        "ip": (self.devices.get(j["id"], {}).get("addr") or [None])[0],
                    }
                    for j in self.cfg["judges"]
                ],
            }

    # ---------- live updates to browsers ----------
    def subscribe(self):
        q = queue.Queue(maxsize=100)
        with self.lock:
            self.clients.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.clients.discard(q)

    def send_event(self, kind, **data):
        """A small message without the full state (music commands / player status)."""
        msg = json.dumps({"type": kind, **data})
        with self.lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    self.clients.discard(q)

    def broadcast(self, kind="state", **extra):
        msg = json.dumps({"type": kind, "state": self.snapshot(), **extra})
        with self.lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    self.clients.discard(q)

    # ---------- button lamps (UDP back to the ESP32) ----------
    def lamp_msg(self, jid):
        with self.lock:
            # "LIT <state> <judge>": old firmware only reads <state>; a board
            # that hosts several judges (test firmware) uses <judge> too.
            return f"LIT {1 if jid in self.presses else 0} {jid}".encode()

    def push_lamp(self, jid):
        with self.lock:
            dev = self.devices.get(jid)
        if dev and self.udp:
            try:
                self.udp.sendto(self.lamp_msg(jid), dev["addr"])
            except OSError:
                pass

    def push_all_lamps(self):
        for jid in self.judge_ids():
            self.push_lamp(jid)

    # ---------- game actions ----------
    def press(self, jid, source="?"):
        with self.lock:
            if jid not in self.judge_ids():
                return False, f"unknown judge {jid}"
            if self.cfg.get("only_accept_when_live", True) and not self.live:
                return False, "not live"
            if jid in self.presses:
                return False, "already pressed"
            self.presses.append(jid)
        log(f"*** {self.judge_name(jid)} WANTS YOU  (judge {jid}, via {source})")
        self._sync_lights()
        self.lights.pulse("any_press")
        self.broadcast("press", judge=jid)
        self.push_lamp(jid)
        return True, "ok"

    def unpress(self, jid):
        with self.lock:
            if jid in self.presses:
                self.presses.remove(jid)
        log(f"undo press for judge {jid}")
        self._sync_lights()
        self.broadcast()
        self.push_lamp(jid)

    def reset(self, contestant=None):
        """Clear the presses (a do-over). Does not record a result."""
        with self.lock:
            self.presses.clear()
            if contestant is not None:
                self.contestant = contestant
        log("presses cleared")
        self._sync_lights()
        self.lights.pulse("round_reset")
        self.broadcast("reset")
        self.push_all_lamps()

    def _archive(self):
        """Record the current contestant's result (history + results.csv)."""
        if not (self.contestant or self.presses):
            return
        rec = {"name": self.contestant or "(no name)",
               "judges": [self.judge_name(j) for j in self.presses],
               "time": time.strftime("%H:%M")}
        self.history.append(rec)
        line = '{},"{}","{}"\n'.format(time.strftime("%Y-%m-%d %H:%M:%S"),
                                      rec["name"].replace('"', "'"),
                                      " & ".join(rec["judges"]).replace('"', "'"))
        try:
            new = not RESULTS_PATH.exists()
            with RESULTS_PATH.open("a", encoding="utf-8") as f:
                if new:
                    f.write("time,contestant,judges_who_wanted\n")
                f.write(line)
        except OSError as e:
            log(f"!! could not write results.csv: {e}")
        who = ", ".join(rec["judges"]) or "nobody"
        log(f"result: {rec['name']} <- {who}")

    def next_contestant(self, name=None):
        """Finish the current contestant and bring on the next one.
        name given -> that person (queue untouched); otherwise the head of the queue."""
        with self.lock:
            self._archive()
            self.presses.clear()
            if name:
                self.contestant = name
                if name in self.queue:       # "bring on now" from the middle of the queue
                    self.queue.remove(name)
            else:
                self.contestant = self.queue.pop(0) if self.queue else ""
            self._save()
            now = self.contestant
        log(f"NEXT CONTESTANT: {now or '(none)'}")
        self._sync_lights()
        self.lights.pulse("round_reset")
        self.broadcast("reset")
        self.push_all_lamps()

    def set_queue(self, names):
        with self.lock:
            self.queue = [str(n).strip()[:60] for n in names if str(n).strip()]
            self._save()
        self.broadcast()

    def _save(self):
        with self.lock:
            self.cfg["queue"] = list(self.queue)
            CONFIG_PATH.write_text(json.dumps(self.cfg, indent=2, ensure_ascii=False), encoding="utf-8")

    # ---------- contestants' songs ----------
    def set_song(self, name, filename, data):
        name = name.strip()[:60]
        ext = Path(filename).suffix.lower()
        if not name:
            raise ValueError("no contestant name")
        if ext not in AUDIO_TYPES:
            raise ValueError(f"unsupported file type '{ext}' (use {', '.join(sorted(AUDIO_TYPES))})")
        MEDIA.mkdir(exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")[:30] or "song"
        fname = f"{safe}-{hashlib.sha1(data).hexdigest()[:10]}{ext}"
        (MEDIA / fname).write_bytes(data)
        with self.lock:
            songs = self.cfg.setdefault("songs", {})
            old = songs.get(name)
            songs[name] = {"file": fname, "title": Path(filename).name[:120]}
            self._save()
            if old and old["file"] != fname:
                self._drop_file(old["file"])
        log(f"song for {name}: {filename} ({len(data) // 1024} KB)")
        self.broadcast()

    def set_curtain(self, rgb):
        if not isinstance(rgb, list) or len(rgb) != 3 or any(type(v) is not int or not 0 <= v <= 255 for v in rgb):
            raise ValueError("RGB must contain three integers from 0 to 255")
        with self.lock:
            self.cfg["curtain_rgb"] = rgb
            self._save()
        self.broadcast()

    def set_music_output(self, where):
        if where not in ("control", "stage"):
            raise ValueError("music output must be 'control' or 'stage'")
        with self.lock:
            self.cfg["music_output"] = where
            self._save()
        log(f"music plays on: {where}")
        self.send_event("music", action="stop")      # silence the old place
        self.broadcast()

    def remove_song(self, name):
        with self.lock:
            old = self.cfg.get("songs", {}).pop(name, None)
            self._save()
            if old:
                self._drop_file(old["file"])
        self.broadcast()

    def _drop_file(self, fname):
        """Delete a song file unless another contestant still uses it."""
        if any(v["file"] == fname for v in self.cfg.get("songs", {}).values()):
            return
        try:
            (MEDIA / fname).unlink()
        except OSError:
            pass

    # ---------- lighting desk ----------
    def _sync_lights(self):
        """Push the current level-type values (judges pressed, LIVE, everyone pressed)."""
        with self.lock:
            ids = self.judge_ids()
            levels = {f"judge_{j}": j in self.presses for j in ids}
            levels["live"] = self.live
            levels["all_pressed"] = bool(ids) and all(j in self.presses for j in ids)
        self.lights.set_levels(levels)

    def _lighting_snapshot(self):
        rows = [{"key": f"judge_{j['id']}", "kind": "level",
                 "label": f"Judge {j['id']} – {j['name']} has pressed (until reset)"}
                for j in self.cfg["judges"]]
        rows += [{"key": k, "kind": kind, "label": label} for k, kind, label in LIGHT_EVENTS]
        values = self.lights.values([r["key"] for r in rows])
        for r in rows:
            r["channel"] = self.lights.channel_for(r["key"])
            r["value"] = values[r["key"]]
        st = self.lights.status()
        st["rows"] = rows
        return st

    def save_lighting(self, data):
        with self.lock:
            merged = {**self.cfg.get("lighting", {}), **data}   # keeps the saved sACN source id
            self.cfg["lighting"] = self.lights.configure(merged)
            self._save()
        log(f"lighting: {self.lights.status()['sending']}")
        self._sync_lights()
        self.broadcast()

    def set_live(self, live):
        with self.lock:
            self.live = bool(live)
        log("LIVE - buttons armed" if live else "PAUSED - buttons ignored")
        self._sync_lights()
        self.broadcast()

    def set_contestant(self, name):
        with self.lock:
            self.contestant = name
        self.broadcast()

    def save_settings(self, title=None, judges=None):
        with self.lock:
            if title is not None:
                self.cfg["show_title"] = str(title)[:80]
            if judges is not None:
                clean, seen = [], set()
                for j in judges:
                    jid = int(j["id"])
                    if jid in seen or jid < 1:
                        continue
                    seen.add(jid)
                    clean.append({"id": jid, "name": str(j.get("name") or f"Judge {jid}")[:40]})
                self.cfg["judges"] = sorted(clean, key=lambda j: j["id"])
                self.presses = [p for p in self.presses if p in seen]
            self._save()
        log("settings saved")
        self._sync_lights()
        self.broadcast()

    # ---------- UDP listener for ESP32 buttons ----------
    def heard_from(self, jid, addr, rssi=None):
        with self.lock:
            dev = self.devices.setdefault(jid, {})
            new = dev.get("addr") != addr
            dev.update(addr=addr, seen=time.time())
            if rssi is not None:
                dev["rssi"] = rssi
        if new:
            log(f"button {jid} ({self.judge_name(jid)}) connected from {addr[0]}")

    def udp_loop(self, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("0.0.0.0", port))
        self.udp = s
        while True:
            try:
                data, addr = s.recvfrom(256)
            except OSError:
                continue
            parts = data.decode("ascii", "ignore").strip().split()
            if len(parts) < 2 or not parts[1].isdigit():
                continue
            cmd, jid = parts[0].upper(), int(parts[1])
            if cmd == "HELLO":
                rssi = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
                self.heard_from(jid, addr, rssi)
            elif cmd == "PRESS":
                self.heard_from(jid, addr)
                self.press(jid, f"button {addr[0]}")
            else:
                continue
            # Every packet gets the current lamp state back: this is the ACK for
            # PRESS and also tells the button where the server is.
            try:
                s.sendto(self.lamp_msg(jid), addr)
            except OSError:
                pass

    def watch_online(self):
        while True:
            time.sleep(1)
            now = self.online_ids()
            if now != self._last_online:
                self._last_online = now
                self.broadcast()


# ---------------------------------------------------------------- HTTP
SHOW: Show = None  # set in main()

PAGES = {"/": "display.html", "/display": "display.html", "/control": "control.html"}


class Handler(BaseHTTPRequestHandler):
    server_version = "GameshowButtons/1.0"

    def log_message(self, fmt, *args):  # keep the console clean
        pass

    # --- small helpers ---
    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw)
        except ValueError:
            return {k: v[0] for k, v in parse_qs(raw.decode()).items()}

    # --- routes ---
    def do_GET(self):
        url = urlparse(self.path)
        if url.path in PAGES:
            body = (WEB / PAGES[url.path]).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif url.path.startswith("/media/"):
            self.send_media(url.path[len("/media/"):])
        elif url.path == "/events":
            self.events()
        elif url.path == "/api/state":
            self.send_json(SHOW.snapshot())
        elif url.path == "/api/press":  # GET convenience: /api/press?judge=2
            self.api("/api/press", {k: v[0] for k, v in parse_qs(url.query).items()})
        else:
            self.send_error(404)

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/song/upload":
            return self.upload_song({k: v[0] for k, v in parse_qs(url.query).items()})
        self.api(url.path, self.read_body())

    def upload_song(self, q):
        """Raw file body; ?name=<contestant>&filename=<original file name>"""
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= MAX_SONG_BYTES:
            return self.send_json({"ok": False, "error": "empty file or larger than 300 MB"}, 400)
        data = self.rfile.read(n)
        try:
            SHOW.set_song(q.get("name", ""), q.get("filename", "song.mp3"), data)
        except ValueError as e:
            return self.send_json({"ok": False, "error": str(e)}, 400)
        self.send_json({"ok": True})

    def send_media(self, fname):
        """Serve an uploaded song, with Range support so the player can seek."""
        path = MEDIA / fname
        if "/" in fname or "\\" in fname or fname.startswith(".") or not path.is_file():
            return self.send_error(404)
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:                                   # last N bytes
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", AUDIO_TYPES.get(path.suffix.lower(), "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with path.open("rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError:
            pass   # browser stopped reading (seek / pause)

    def api(self, path, data):
        try:
            if path == "/api/press":
                ok, why = SHOW.press(int(data["judge"]), f"http {self.client_address[0]}")
                return self.send_json({"ok": ok, "result": why})
            if path == "/api/unpress":
                SHOW.unpress(int(data["judge"]))
            elif path == "/api/reset":
                SHOW.reset(data.get("contestant"))
            elif path == "/api/next":
                SHOW.next_contestant(str(data.get("name") or "").strip()[:60] or None)
            elif path == "/api/lighting":
                SHOW.save_lighting(data)
            elif path == "/api/lighting/test":
                SHOW.lights.test(str(data["key"]))
            elif path == "/api/queue":
                SHOW.set_queue(list(data.get("queue") or []))
            elif path == "/api/live":
                SHOW.set_live(data.get("live") in (True, 1, "1", "true", "on"))
            elif path == "/api/contestant":
                SHOW.set_contestant(str(data.get("name", ""))[:60])
            elif path == "/api/curtain":
                SHOW.set_curtain(data.get("rgb"))
            elif path == "/api/music/output":
                SHOW.set_music_output(str(data.get("output")))
            elif path == "/api/music/cmd":       # control panel -> stage display
                cmd = {k: data[k] for k in ("action", "value", "url", "volume") if k in data}
                if cmd.get("action") not in ("play", "pause", "stop", "fade", "seek", "volume"):
                    raise ValueError("unknown music action")
                SHOW.send_event("music", **cmd)
            elif path == "/api/music/status":    # stage display -> control panel
                st = {k: data.get(k) for k in ("url", "paused", "time", "duration", "volume", "error", "ready")}
                SHOW.send_event("musicstatus", status=st)
            elif path == "/api/song/remove":
                SHOW.remove_song(str(data["name"]))
            elif path == "/api/settings":
                SHOW.save_settings(data.get("title"), data.get("judges"))
            else:
                return self.send_error(404)
            self.send_json({"ok": True})
        except (KeyError, ValueError, TypeError) as e:
            self.send_json({"ok": False, "error": str(e)}, 400)

    def events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        q = SHOW.subscribe()
        try:
            first = json.dumps({"type": "state", "state": SHOW.snapshot()})
            self.wfile.write(f"data: {first}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    chunk = f"data: {q.get(timeout=15)}\n\n"
                except queue.Empty:
                    chunk = ": keepalive\n\n"
                self.wfile.write(chunk.encode())
                self.wfile.flush()
        except OSError:
            pass
        finally:
            SHOW.unsubscribe(q)


def local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is actually sent
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def main():
    global SHOW
    cfg = load_config()
    SHOW = Show(cfg)
    http_port = int(sys.argv[1]) if len(sys.argv) > 1 else int(cfg["http_port"])
    udp_port = int(cfg["udp_port"])

    threading.Thread(target=SHOW.udp_loop, args=(udp_port,), daemon=True).start()
    threading.Thread(target=SHOW.watch_online, daemon=True).start()

    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", http_port), Handler)
    except OSError as e:
        sys.exit(f"!! Cannot use port {http_port} ({e}).\n"
                 f"   Something else is using it - try another: python server.py 8765")
    httpd.daemon_threads = True
    ip = local_ip()
    print("=" * 60)
    print(f"  Stage display : http://{ip}:{http_port}/")
    print(f"  Control panel : http://{ip}:{http_port}/control")
    print(f"  Buttons (UDP) : port {udp_port}  (this PC's IP is {ip})")
    print("  Ctrl+C to stop")
    print("=" * 60, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("bye")


if __name__ == "__main__":
    main()
