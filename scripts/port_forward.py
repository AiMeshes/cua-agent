#!/usr/bin/env python3
"""Simple TCP forwarder: 0.0.0.0:8000 -> 127.0.0.1:8888.

Used as the SCNet custom-service startup command so the platform can expose the
container's JupyterLab (which listens on the reserved port 8888) through 8000.

Usage: python3 port_forward.py [listen_port] [target_port]
"""
import select
import socket
import sys
import threading

LISTEN_PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
TARGET_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8888
TARGET_HOST = "127.0.0.1"
BUF = 65536


def relay(a, b):
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 300)
            if not r:
                return
            for s in r:
                data = s.recv(BUF)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except Exception:
        pass
    finally:
        for s in (a, b):
            try:
                s.close()
            except Exception:
                pass


def handle(conn):
    try:
        conn.settimeout(60)
        up = socket.create_connection((TARGET_HOST, TARGET_PORT), 20)
        up.settimeout(60)
        relay(conn, up)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def main():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", LISTEN_PORT))
    s.listen(200)
    print(f"forward 0.0.0.0:{LISTEN_PORT} -> {TARGET_HOST}:{TARGET_PORT}", flush=True)
    while True:
        c, _ = s.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
