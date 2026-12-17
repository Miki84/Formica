"""Formica: Hermes' way out, an HTTP proxy with an allow-list (standard library only).

Hermes runs on an internal Docker network without a route outside. Its tools (shell, pip, npm, git)
reach the internet only through this proxy, and only the domains in EG_ALLOW (and their subdomains).
Targets that resolve to private, loopback or link-local addresses are refused, so an allowed name
can never lead into the company network. Every connection is logged (allowed or refused).

HTTPS: CONNECT host:443. HTTP: absolute-form requests (http://host/path), forwarded to port 80.
"""
import ipaddress
import os
import socket
import socketserver
import sys
import threading
import time

ALLOW = [d.strip().lower().strip(".") for d in os.environ.get("EG_ALLOW", "").split(",") if d.strip()]
PORT = int(os.environ.get("EG_PORT") or 3128)
TIMEOUT = 30


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# more domains from a file another Formica service keeps (e.g. tender platforms of the Ausschreibungs-Radar),
# read again when it changes
ALLOW_FILE = os.environ.get("EG_ALLOW_FILE") or ""
_extra = {"mtime": 0.0, "domains": []}


def extra_domains() -> list:
    if not ALLOW_FILE:
        return []
    try:
        m = os.stat(ALLOW_FILE).st_mtime
        if m != _extra["mtime"]:
            with open(ALLOW_FILE, encoding="utf-8") as f:
                _extra["domains"] = [ln.strip().lower().strip(".") for ln in f if ln.strip() and not ln.startswith("#")]
            _extra["mtime"] = m
    except OSError:
        _extra["domains"] = []
    return _extra["domains"]


def allowed_name(host: str) -> bool:
    host = host.lower().strip(".")
    return any(host == d or host.endswith("." + d) for d in ALLOW + extra_domains())


def resolve_public(host: str, port: int) -> tuple | None:
    """First address of host that is public; None if any address is internal (no mixing tricks)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    for *_x, addr in infos:
        ip = ipaddress.ip_address(addr[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved \
                or ip.is_unspecified:
            return None
    return infos[0][4] if infos else None


def pipe(a: socket.socket, b: socket.socket) -> None:
    def one(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (dst,):
                try:
                    s.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
    t = threading.Thread(target=one, args=(b, a), daemon=True)
    t.start()
    one(a, b)
    t.join()


class Handler(socketserver.BaseRequestHandler):
    def deny(self, code: int, why: str, target: str) -> None:
        log(f"VERWEIGERT {target} ({why})")
        body = f"Formica: {target} ist für Hermes nicht freigegeben ({why}).\n".encode()
        self.request.sendall(f"HTTP/1.1 {code} Forbidden\r\nContent-Type: text/plain; charset=utf-8\r\n"
                             f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)

    def handle(self) -> None:
        c = self.request
        c.settimeout(TIMEOUT)
        head = b""
        try:
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = c.recv(8192)
                if not chunk:
                    return
                head += chunk
        except OSError:
            return
        raw, _, rest = head.partition(b"\r\n\r\n")
        lines = raw.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            return
        if method == "CONNECT":
            host, _, port = target.rpartition(":")
            host = host.strip("[]")
            port = int(port) if port.isdigit() else 0
            if port != 443:
                return self.deny(403, "nur Port 443", target)
        else:
            if not target.startswith("http://"):
                return self.deny(400, "kein Proxy-Aufruf", target[:80])
            hostport, _, path = target[7:].partition("/")
            host, _, port = hostport.partition(":")
            port = int(port) if port.isdigit() else 80
            if port != 80:
                return self.deny(403, "nur Port 80", target[:120])
        if not allowed_name(host):
            return self.deny(403, "Domain nicht in der Liste", host)
        addr = resolve_public(host, port)
        if not addr:
            return self.deny(403, "Adresse intern oder nicht auflösbar", host)
        try:
            up = socket.create_connection(addr[:2], timeout=TIMEOUT)
        except OSError as e:
            log(f"FEHLER {host}:{port} {e}")
            c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        up.settimeout(None)
        c.settimeout(None)
        log(f"ERLAUBT {host}:{port}")
        with up:
            if method == "CONNECT":
                c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if rest:
                    up.sendall(rest)
            else:  # origin-form, one request per connection
                hdrs = [h for h in lines[1:] if not h.lower().startswith(("proxy-", "connection:", "keep-alive:"))]
                req = f"{method} /{path} {version}\r\n" + "".join(h + "\r\n" for h in hdrs) + "Connection: close\r\n\r\n"
                up.sendall(req.encode("latin-1") + rest)
            pipe(c, up)


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    log(f"Formica-Proxy für Hermes auf Port {PORT}, erlaubt: {', '.join(ALLOW) or '(nichts)'}")
    try:
        Server(("0.0.0.0", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)
