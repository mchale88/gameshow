#!/usr/bin/env python3
"""
Pretend to be an ESP32 judge button - for testing without hardware.
Speaks the exact same UDP protocol as the firmware.

    python fake_button.py 2                 # judge 2, server on this PC
    python fake_button.py 3 192.168.1.50    # judge 3, server elsewhere

Press Enter to "push the button", Ctrl+C to quit.
"""
import socket
import sys
import threading
import time

jid = int(sys.argv[1]) if len(sys.argv) > 1 else 1
host = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
PORT = 4210

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("0.0.0.0", 0))
s.settimeout(0.2)


def heartbeat():
    while True:
        s.sendto(f"HELLO {jid} -55".encode(), (host, PORT))
        time.sleep(2)


def listen():
    lit = None
    while True:
        try:
            data, _ = s.recvfrom(64)
        except socket.timeout:
            continue
        except OSError:
            time.sleep(0.2)
            continue
        state = data.decode().split()[1]  # "LIT <state> <judge>"
        if state != lit:
            lit = state
            print(f"  lamp: {'ON  (judge wants you!)' if state == '1' else 'off'}")


threading.Thread(target=heartbeat, daemon=True).start()
threading.Thread(target=listen, daemon=True).start()
print(f"Fake button for judge {jid} -> {host}:{PORT}.  Enter = press, Ctrl+C = quit")
try:
    while True:
        input()
        s.sendto(f"PRESS {jid}".encode(), (host, PORT))
        print("  PRESS sent")
except (KeyboardInterrupt, EOFError):
    pass
