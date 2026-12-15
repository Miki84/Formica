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
import base64
import http.client
import json
import os
import re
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
FILES = os.environ.get("MG_FILES", "").rstrip("/")   # "Dateien erzeugen" inside the network
ATTACH = "formica-anhang-hinzufuegen"
ATTACH_TOOL = {
    "name": ATTACH,
    "description": "Hängt eine Datei aus einem Formica-Download-Link (von „Dateien erzeugen“, z. B. Excel, oder "
                   "von docuware_datei, z. B. ein Werkszeugnis als PDF) an einen eigenen Outlook-ENTWURF an. "
                   "Erst den Entwurf anlegen (create-draft-email oder create-reply-draft), dann mit dessen ID "
                   "dieses Werkzeug aufrufen, je Datei einmal. Nur Entwürfe, höchstens 25 MB.",
    "inputSchema": {"type": "object", "properties": {
        "message_id": {"type": "string", "description": "ID des Entwurfs"},
        "download_url": {"type": "string", "description": "Formica-Download-Link (…/formica-files/…)"},
        "dateiname": {"type": "string", "description": "optional: anderer Dateiname mit Endung"}},
        "required": ["message_id", "download_url"]}}
SMALL = 3 * 1024 * 1024
MAX_ATTACH = 25 * 1024 * 1024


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


def graph_post(auth: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(GRAPH + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": auth, "Content-Type": "application/json",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        if e.code == 403:
            detail = "keine Berechtigung (Mail.ReadWrite); in Formica neu mit Microsoft 365 verbinden"
        raise Denied(f"Microsoft Graph {e.code}: {detail}")
    except OSError as e:
        raise Denied(f"Microsoft Graph nicht erreichbar: {e}")


def attach(args: dict, auth: str) -> str:
    """Formica file -> attachment of an own draft (small ones inline, larger through an upload session)."""
    if not FILES:
        raise Denied("Anhänge sind nicht eingerichtet (Formica: „Dateien erzeugen“ und Entwürfe erlauben)")
    if not auth:
        raise Denied("nicht angemeldet")
    m = re.search(r"/formica-files/([\w-]{10,})/([^/?#]+)$", str(args.get("download_url") or ""))
    if not m:
        raise Denied("nur Download-Links von Formica (…/formica-files/…) können angehängt werden")
    token, fname = m.group(1), urllib.parse.unquote(m.group(2))
    if "/" in fname or fname.startswith("."):
        raise Denied("ungültiger Dateiname")
    mid = urllib.parse.quote(message_id(args), safe="")
    msg = graph(auth, f"/me/messages/{mid}?$select=isDraft")
    if not msg.get("isDraft"):
        raise Denied("Anhänge nur an Entwürfe")
    try:
        with urllib.request.urlopen(f"{FILES}/{token}/{urllib.parse.quote(fname)}", timeout=60) as r:
            data = r.read(MAX_ATTACH + 1)
            ctype = r.headers.get("Content-Type", "application/octet-stream").split(";")[0]
    except urllib.error.HTTPError as e:
        raise Denied("Datei nicht gefunden oder abgelaufen" if e.code == 404 else f"Datei nicht lesbar ({e.code})")
    except OSError as e:
        raise Denied(f"Dateidienst nicht erreichbar: {e}")
    if len(data) > MAX_ATTACH:
        raise Denied("Datei größer als 25 MB")
    name = (args.get("dateiname") or fname).strip() or fname
    if len(data) <= SMALL:
        graph_post(auth, f"/me/messages/{mid}/attachments", {
            "@odata.type": "#microsoft.graph.fileAttachment", "name": name, "contentType": ctype,
            "contentBytes": base64.b64encode(data).decode()})
    else:
        up = graph_post(auth, f"/me/messages/{mid}/attachments/createUploadSession",
                        {"AttachmentItem": {"attachmentType": "file", "name": name, "size": len(data)}})
        url, step = up.get("uploadUrl"), 320 * 1024 * 10  # multiples of 320 KiB, under 4 MB
        if not url:
            raise Denied("Microsoft Graph: kein Upload möglich")
        for i in range(0, len(data), step):
            part = data[i:i + step]
            req = urllib.request.Request(url, data=part, method="PUT", headers={
                "Content-Type": "application/octet-stream", "Content-Length": str(len(part)),
                "Content-Range": f"bytes {i}-{i + len(part) - 1}/{len(data)}"})
            try:
                urllib.request.urlopen(req, timeout=120).read()
            except urllib.error.HTTPError as e:
                raise Denied(f"Upload abgebrochen ({e.code})")
            except OSError as e:
                raise Denied(f"Upload abgebrochen: {e}")
    return f"„{name}“ ({max(1, len(data) // 1024)} KB) an den Entwurf angehängt. Der Benutzer prüft und sendet ihn in Outlook."


def add_tool(payload: bytes, ctype: str) -> bytes:
    """tools/list answer (JSON or one SSE event) with the attachment tool added."""
    def patch(obj):
        tools = ((obj or {}).get("result") or {}).get("tools")
        if isinstance(tools, list) and not any(t.get("name") == ATTACH for t in tools):
            tools.append(ATTACH_TOOL)
        return obj
    text = payload.decode("utf-8", "replace")
    if "event-stream" in ctype:
        out = []
        for line in text.split("\n"):
            if line.startswith("data:"):
                try:
                    line = "data: " + json.dumps(patch(json.loads(line[5:].strip())), ensure_ascii=False)
                except ValueError:
                    pass
            out.append(line)
        return "\n".join(out).encode()
    try:
        return json.dumps(patch(json.loads(text)), ensure_ascii=False).encode()
    except ValueError:
        return payload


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

    def answer(self, mid, text: str, error: bool = False) -> None:
        res = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}],
                                                      **({"isError": True} if error else {})}}
        data = json.dumps(res, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def listing(self, body: bytes) -> None:
        """tools/list through the upstream, buffered, with the attachment tool added."""
        conn = http.client.HTTPConnection(UP.hostname, UP.port or 80, timeout=120)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers.update(Host=UP.netloc, **{"Content-Length": str(len(body))})
        try:
            conn.request("POST", self.path, body=body, headers=headers)
            r = conn.getresponse()
            payload = r.read()
        except OSError as e:
            data = f"Microsoft-365-Dienst nicht erreichbar: {e}".encode()
            self.send_response(502)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        finally:
            conn.close()
        ctype = r.getheader("Content-Type") or ""
        if r.status == 200:
            payload = add_tool(payload, ctype)
        self.send_response(r.status, r.reason)
        for k, v in r.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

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
        if FILES and isinstance(msg, dict) and msg.get("method") == "tools/list":
            return self.listing(body)
        for m in calls:
            p = m.get("params") or {}
            tool = str(p.get("name") or "")
            if tool == ATTACH:
                if isinstance(msg, list):
                    return self.deny(m.get("id"), tool, "Schreibzugriffe nicht im Stapel")
                try:
                    text = attach(p.get("arguments") or {}, self.headers.get("Authorization") or "")
                    log(f"ERLAUBT {tool}")
                    return self.answer(m.get("id"), text)
                except Denied as e:
                    return self.deny(m.get("id"), tool, str(e))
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
