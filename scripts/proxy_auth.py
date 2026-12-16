#!/usr/bin/env python3
"""Local proxy that forwards to the container's authenticated upstream proxy.

Chrome cannot use credentials embedded in an environment proxy URL, so we expose
an unauthenticated listener on 127.0.0.1 and attach Proxy-Authorization here.
Only stdlib; HTTP CONNECT tunneling + absolute-form forwarding.
"""
import base64
import os
import select
import socket
import threading
from urllib.parse import urlsplit

RAW = os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY") or ""
_u = urlsplit(RAW)
UP_HOST = _u.hostname or ""
UP_PORT = _u.port or 3120
AUTH = ""
if _u.username:
    AUTH = base64.b64encode(
        f"{_u.username}:{_u.password or ''}".encode()
    ).decode()
PORT = int(os.getenv("LOCAL_PROXY_PORT", "8888"))
BUF = 65536


def relay(a, b):
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 120)
            if not r:
                break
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
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(BUF)
            if not chunk:
                return
            data += chunk
            if len(data) > 65536:
                break
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        try:
            method, target, _version = lines[0].decode().split()
        except ValueError:
            return
        if method.upper() == "CONNECT":
            up = socket.create_connection((UP_HOST, UP_PORT), 20)
            req = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
            if AUTH:
                req += f"Proxy-Authorization: Basic {AUTH}\r\n"
            up.sendall((req + "\r\n").encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                c = up.recv(4096)
                if not c:
                    break
                resp += c
            if b" 200" not in resp.split(b"\r\n", 1)[0]:
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                up.close()
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                up.sendall(rest)
            relay(conn, up)
            return
        # absolute-form HTTP request
        drop = (b"proxy-authorization:", b"proxy-connection:", b"connection:")
        kept = [h for h in lines[1:] if not h.lower().startswith(drop)]
        req = [lines[0]] + kept
        if AUTH:
            req.append(f"Proxy-Authorization: Basic {AUTH}".encode())
        up = socket.create_connection((UP_HOST, UP_PORT), 20)
        up.sendall(b"\r\n".join(req) + b"\r\n\r\n" + rest)
        relay(conn, up)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def main():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", PORT))
    s.listen(200)
    print(
        f"local proxy 127.0.0.1:{PORT} -> {UP_HOST}:{UP_PORT} "
        f"auth={'yes' if AUTH else 'no'}",
        flush=True,
    )
    while True:
        c, _ = s.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
