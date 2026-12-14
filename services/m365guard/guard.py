"""Formica: guard in front of the Microsoft 365 MCP server (standard library only).

Open WebUI talks to this guard; it passes everything through to the Microsoft 365 server unchanged
(sign-in, tool lists, streams), except the tool calls that write mail:

  send-mail             only if every recipient (to, cc, bcc) is the signed-in user himself
  send-draft-message    only if the draft's recipients are the user himself
  update-mail-message   only for drafts (to fill in a reply draft)
  create-draft-email, create-reply-draft, create-reply-all-draft, create-forward-draft
                        always: drafts land in the user's Drafts folder and are never sent from here

Everything else that writes is not enabled on the Microsoft 365 server in the first place. Who the
user is comes from Microsoft Graph (/me) with the user's own token that Open WebUI sends along.

Environment: MG_UPSTREAM (http://m365:3000), MG_PORT (8000), MG_GRAPH (https://graph.microsoft.com/v1.0).
"""
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UP = urllib.parse.urlsplit(os.environ.get("MG_UPSTREAM", "http://m365:3000"))
PORT = int(os.environ.get("MG_PORT") or 8000)
GRAPH = os.environ.get("MG_GRAPH", "https://graph.microsoft.com/v1.0").rstrip("/")
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length"}
DRAFTS = {"create-draft-email", "create-reply-draft", "create-reply-all-draft", "create-forward-draft"}
GUARDED = {"send-mail", "send-draft-message", "update-mail-message"} | DRAFTS
_me_cache: dict[str, tuple[float, set]] = {}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class Denied(Exception):
    pass


def graph(auth: str, path: str) -> dict:
    req = urllib.request.Request(GRAPH + path, headers={"Authorization": auth, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise Denied(f"Microsoft Graph {e.code}: Prüfung nicht möglich")
    except OSError as e:
        raise Denied(f"Microsoft Graph nicht erreichbar: {e}")


def my_addresses(auth: str) -> set:
    hit = _me_cache.get(auth)
    if hit and hit[0] > time.time():
        return hit[1]
    me = graph(auth, "/me?$select=mail,userPrincipalName")
    own = {a.strip().lower() for a in (me.get("mail"), me.get("userPrincipalName")) if a}
    if not own:
        raise Denied("eigene Mail-Adresse unbekannt")
    _me_cache[auth] = (time.time() + 600, own)
    return own


def recipients(obj, found: list | None = None) -> list:
    """All addresses under any ...Recipients / replyTo key, wherever the model put them."""
    found = [] if found is None else found
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower().endswith("recipients") or k.lower() == "replyto":
                for r in v if isinstance(v, list) else [v]:
                    addr = ((r or {}).get("emailAddress") or {}).get("address") if isinstance(r, dict) else r
                    found.append(str(addr or "").strip().lower())
            else:
                recipients(v, found)
    elif isinstance(obj, list):
        for v in obj:
            recipients(v, found)
    return found


def message_id(args: dict) -> str:
    for k in ("messageId", "message-id", "message_id", "id"):
        if args.get(k):
            return str(args[k])
    raise Denied("Nachricht nicht angegeben")


def check(tool: str, args: dict, auth: str) -> None:
    if tool in DRAFTS:
        return
    if not auth:
        raise Denied("nicht angemeldet")
    own = my_addresses(auth)
    if tool == "send-mail":
        to = recipients(args)
        if not to:
            raise Denied("keine Empfänger")
        others = sorted({a for a in to if a not in own})
        if others:
            raise Denied("Senden nur an die eigene Adresse. Für andere Empfänger mit create-draft-email "
                         "einen Entwurf anlegen: " + ", ".join(others))
        for k in ("from", "sender"):
            if json.dumps(args).lower().count(f'"{k}"'):
                raise Denied("Absender darf nicht gesetzt werden")
        return
    mid = urllib.parse.quote(message_id(args), safe="")
    msg = graph(auth, f"/me/messages/{mid}?$select=isDraft,toRecipients,ccRecipients,bccRecipients")
    if not msg.get("isDraft"):
        raise Denied("nur Entwürfe dürfen geändert oder gesendet werden")
    if tool == "send-draft-message":
        to = recipients(msg)
        others = sorted({a for a in to if a not in own})
        if not to or others:
            raise Denied("Entwürfe an andere Empfänger werden nicht gesendet, der Benutzer schickt sie selbst "
                         "aus Outlook ab" + (": " + ", ".join(others) if others else ""))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "formica-m365guard"

    def log_message(self, fmt, *a):
        pass

    def deny(self, mid, tool: str, why: str) -> None:
        log(f"ABGELEHNT {tool}: {why}")
        res = {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": f"Von Formica abgelehnt: {why}"}], "isError": True}}
        data = json.dumps(res, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def proxy(self, body: bytes | None) -> None:
        conn = http.client.HTTPConnection(UP.hostname, UP.port or 80, timeout=600)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Host"] = UP.netloc
        if body is not None:
            headers["Content-Length"] = str(len(body))
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            r = conn.getresponse()
        except OSError as e:
            data = f"Microsoft-365-Dienst nicht erreichbar: {e}".encode()
            self.send_response(502)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(r.status, r.reason)
        length = r.getheader("Content-Length")
        for k, v in r.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        chunked = length is None and self.command != "HEAD" and r.status not in (204, 304)
        if length is not None:
            self.send_header("Content-Length", length)
        elif chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            while True:
                chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                if not chunk:
                    break
                if chunked:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()

    def do_GET(self):
        if self.path == "/formica-guard/health":
            data = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.proxy(None)

    def do_DELETE(self):
        self.proxy(None)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            msg = json.loads(body) if body else None
        except ValueError:
            msg = None
        calls = [m for m in (msg if isinstance(msg, list) else [msg])
                 if isinstance(m, dict) and m.get("method") == "tools/call"]
        for m in calls:
            p = m.get("params") or {}
            tool = str(p.get("name") or "")
            if tool not in GUARDED:
                if not tool.startswith(("list-", "get-", "search-")):  # second line of defence
                    return self.deny(m.get("id"), tool, "nur lesende Werkzeuge und Mail-Entwürfe sind freigegeben")
                continue
            if isinstance(msg, list):  # batches with a write call: not worth the complexity
                return self.deny(m.get("id"), tool, "Schreibzugriffe nicht im Stapel")
            try:
                check(tool, p.get("arguments") or {}, self.headers.get("Authorization") or "")
                log(f"ERLAUBT {tool}")
            except Denied as e:
                return self.deny(m.get("id"), tool, str(e))
        self.proxy(body)


def main() -> None:
    log(f"Microsoft-365-Wächter vor {UP.geturl()}, Port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
