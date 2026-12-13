"""
Lighting-desk output: Art-Net and/or sACN (E1.31) DMX.  Standard library only.

The show drives one DMX universe. Each "key" (judge_1, any_press, live, ...)
is patched to a DMX channel; the channel is at `on_value` while active, else 0.
  * level keys  - stay up while true (judge pressed, LIVE, everyone pressed)
  * pulse keys  - go up for `pulse_ms` on an event (any press, next contestant)
Patch these channels as DMX input / remote triggers on the desk.

The universe is sent on every change and re-sent every second (sACN receivers
drop a source after 2.5 s without data; Art-Net desks just hold the last frame).
"""
import socket
import struct
import threading
import time
import uuid

ARTNET_PORT = 6454
SACN_PORT = 5568
KEEPALIVE_S = 0.9

DEFAULTS = {
    "protocol": "off",          # off | artnet | sacn | both
    "interface": "",            # local IP to send from ("" = automatic)
    "artnet_target": "",        # desk IP, "" = broadcast 255.255.255.255
    "artnet_universe": 0,       # Art-Net port-address 0..32767 (0 = first)
    "sacn_target": "",          # desk IP, "" = multicast 239.255.x.x
    "sacn_universe": 1,         # 1..63999
    "sacn_priority": 100,       # 0..200
    "on_value": 255,
    "pulse_ms": 500,
    "channels": {"any_press": 10, "round_reset": 11, "live": 12, "all_pressed": 13},
    "sacn_cid": "",
}

# Show-wide keys (judge_<id> keys are added per judge). (key, kind, description)
EVENTS = [
    ("any_press", "pulse", "Any judge presses"),
    ("round_reset", "pulse", "Next contestant / clear presses"),
    ("live", "level", "LIVE – buttons armed"),
    ("all_pressed", "level", "Every judge has pressed"),
]


def artnet_packet(seq, universe, data):
    """ArtDmx (OpOutput 0x5000), protocol version 14."""
    return (b"Art-Net\x00"
            + struct.pack("<H", 0x5000)
            + struct.pack(">H", 14)
            + bytes([seq, 0, universe & 0xFF, (universe >> 8) & 0x7F])
            + struct.pack(">H", len(data))
            + bytes(data))


def sacn_packet(cid, source_name, seq, universe, priority, data):
    """E1.31 data packet with a full 512-slot universe (638 bytes)."""
    slots = bytes(data).ljust(512, b"\x00")[:512]
    root = struct.pack(">HH12sHI16s", 0x0010, 0x0000, b"ASC-E1.17\x00\x00\x00",
                       0x7000 | 622, 0x00000004, cid)
    name = source_name.encode("utf-8")[:63].ljust(64, b"\x00")
    framing = struct.pack(">HI64sBHBBH", 0x7000 | 600, 0x00000002, name,
                          priority, 0, seq, 0, universe)
    dmp = struct.pack(">HBBHHHB", 0x7000 | 523, 0x02, 0xA1, 0x0000, 0x0001, 513, 0x00)
    return root + framing + dmp + slots


def local_ipv4s():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


def _int(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


class Lighting:
    def __init__(self, on_change=None, source_name="Gameshow buttons"):
        self.lock = threading.RLock()
        self.on_change = on_change          # called (no args) when output values change
        self.source_name = source_name
        self.cfg = dict(DEFAULTS)
        self.levels = {}                    # key -> bool
        self.pulse_until = {}               # key -> monotonic time
        self.sock = None
        self.seq_a = 0
        self.seq_s = 0
        self.sent = 0
        self.error = ""
        self.wake = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    # ---------------- configuration ----------------
    def configure(self, raw):
        """Validate + apply settings. Returns the cleaned dict (to save)."""
        c = dict(DEFAULTS)
        c.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
        c["protocol"] = c["protocol"] if c["protocol"] in ("off", "artnet", "sacn", "both") else "off"
        for k in ("interface", "artnet_target", "sacn_target"):
            c[k] = str(c[k] or "").strip()
            if c[k]:
                try:
                    socket.inet_aton(c[k])
                except OSError:
                    c[k] = ""
        c["artnet_universe"] = _int(c["artnet_universe"], 0, 32767, 0)
        c["sacn_universe"] = _int(c["sacn_universe"], 1, 63999, 1)
        c["sacn_priority"] = _int(c["sacn_priority"], 0, 200, 100)
        c["on_value"] = _int(c["on_value"], 1, 255, 255)
        c["pulse_ms"] = _int(c["pulse_ms"], 50, 10000, 500)
        c["channels"] = {str(k): _int(v, 0, 512, 0) for k, v in dict(c["channels"] or {}).items()}
        try:
            uuid.UUID(c["sacn_cid"])
        except (ValueError, TypeError, AttributeError):
            c["sacn_cid"] = str(uuid.uuid4())   # sACN wants a stable id per source
        with self.lock:
            old_iface = self.cfg.get("interface")
            self.cfg = c
            if self.sock is None or old_iface != c["interface"]:
                self._open_socket()
        self.wake.set()
        return c

    def _open_socket(self):
        if self.sock:
            self.sock.close()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 8)
        iface = self.cfg.get("interface")
        if iface:
            try:
                s.bind((iface, 0))          # pins broadcasts to that network card
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
            except OSError as e:
                self.error = f"cannot use network card {iface}: {e}"
        self.sock = s

    def channel_for(self, key):
        ch = self.cfg["channels"].get(key)
        if ch is None and key.startswith("judge_"):
            jid = int(key[6:]) if key[6:].isdigit() else 0
            ch = jid if 1 <= jid <= 9 else 0    # default: judge N -> channel N
        return ch or 0

    # ---------------- show events ----------------
    def set_levels(self, levels):
        with self.lock:
            changed = any(self.levels.get(k) != bool(v) for k, v in levels.items())
            self.levels = {k: bool(v) for k, v in levels.items()}
        if changed:
            self.wake.set()

    def pulse(self, key):
        with self.lock:
            self.pulse_until[key] = time.monotonic() + self.cfg["pulse_ms"] / 1000
        self.wake.set()

    test = pulse   # "Test" button in the control panel = a pulse on any key

    # ---------------- output ----------------
    def _active(self, key, now):
        return self.levels.get(key, False) or self.pulse_until.get(key, 0) > now

    def values(self, keys):
        now = time.monotonic()
        with self.lock:
            return {k: (self.cfg["on_value"] if self._active(k, now) else 0) for k in keys}

    def frame(self):
        now = time.monotonic()
        data = bytearray(512)
        with self.lock:
            keys = set(self.levels) | set(self.pulse_until) | set(self.cfg["channels"])
            for k in keys:
                ch = self.channel_for(k)
                if 1 <= ch <= 512 and self._active(k, now):
                    data[ch - 1] = self.cfg["on_value"]
        return bytes(data)

    def status(self):
        with self.lock:
            c = self.cfg
            parts = []
            if c["protocol"] in ("artnet", "both"):
                parts.append(f"Art-Net universe {c['artnet_universe']} -> {c['artnet_target'] or 'broadcast'}")
            if c["protocol"] in ("sacn", "both"):
                parts.append(f"sACN universe {c['sacn_universe']} -> {c['sacn_target'] or 'multicast'}")
            return {
                "config": {k: v for k, v in c.items() if k != "sacn_cid"},
                "sending": " + ".join(parts) if parts else "off",
                "packets": self.sent,
                "error": self.error,
                "interfaces": local_ipv4s(),
            }

    def _send(self, data):
        c = self.cfg
        err = ""
        if c["protocol"] in ("artnet", "both"):
            self.seq_a = self.seq_a % 255 + 1
            try:
                self.sock.sendto(artnet_packet(self.seq_a, c["artnet_universe"], data),
                                 (c["artnet_target"] or "255.255.255.255", ARTNET_PORT))
                self.sent += 1
            except OSError as e:
                err = f"Art-Net: {e}"
        if c["protocol"] in ("sacn", "both"):
            self.seq_s = (self.seq_s + 1) % 256
            u = c["sacn_universe"]
            target = c["sacn_target"] or f"239.255.{u >> 8}.{u & 0xFF}"
            try:
                self.sock.sendto(sacn_packet(uuid.UUID(c["sacn_cid"]).bytes, self.source_name,
                                             self.seq_s, u, c["sacn_priority"], data),
                                 (target, SACN_PORT))
                self.sent += 1
            except OSError as e:
                err = (err + "  " if err else "") + f"sACN: {e}"
        self.error = err

    def _run(self):
        last, last_t, had_pulses = None, 0.0, False
        while True:
            self.wake.wait(0.02)
            self.wake.clear()
            now = time.monotonic()
            with self.lock:
                for k in [k for k, t in self.pulse_until.items() if t <= now]:
                    del self.pulse_until[k]
                pulses = bool(self.pulse_until)
                proto = self.cfg["protocol"]
            data = self.frame()
            changed = data != last
            if proto != "off" and self.sock and (changed or now - last_t >= KEEPALIVE_S):
                with self.lock:
                    self._send(data)
                last_t = now
            if changed or pulses != had_pulses:
                last = data
                had_pulses = pulses
                if self.on_change:
                    try:
                        self.on_change()
                    except Exception:
                        pass
