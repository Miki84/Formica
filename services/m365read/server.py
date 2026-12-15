"""Formica: read Microsoft 365 files as text in the chat (standard library only).

The Microsoft 365 tools find files and hand out short-lived download links (get-download-url): for
OneDrive/SharePoint files and mail attachments. This MCP server fetches such a link and returns the
content as text, converted with Docling (PDF, Word, Excel, PowerPoint, images with OCR). The link
itself carries the user's access, so no Microsoft credentials live here; only links to SharePoint/
OneDrive and to the Microsoft 365 server inside Formica are accepted.

Environment: MR_KEY (bearer key Open WebUI sends), MR_DOCLING (e.g. http://docling:5001, empty = only
plain text formats), MR_INTERNAL (host of the Microsoft 365 server, default m365), MR_PORT (8000).
"""
import json
import hmac
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.2"
KEY = os.environ.get("MR_KEY", "")
DOCLING = os.environ.get("MR_DOCLING", "").rstrip("/")
INTERNAL = os.environ.get("MR_INTERNAL", "m365").lower()
PORT = int(os.environ.get("MR_PORT") or 8000)
MAX_BYTES = int(os.environ.get("MR_MAX_MB") or 50) * 1024 * 1024
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/csv")
TEXT_EXT = (".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm", ".log", ".ini", ".yaml", ".yml")


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def allowed(url: str) -> bool:
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" and re.search(r"(^|\.)(sharepoint\.com|sharepoint\.de|sharepoint\.cn|"
                                         r"sharepoint-df\.com|1drv\.ms|onedrive\.live\.com)$", host):
        return True
    return u.scheme == "http" and host == INTERNAL  # links minted by the Microsoft 365 server itself


def fetch(url: str) -> tuple[bytes, str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "formica-m365read"})
    with urllib.request.urlopen(req, timeout=120) as r:
        size = int(r.headers.get("Content-Length") or 0)
        if size > MAX_BYTES:
            raise ValueError(f"Datei zu groß ({size // 1048576} MB, höchstens {MAX_BYTES // 1048576} MB)")
        data = r.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError(f"Datei zu groß (über {MAX_BYTES // 1048576} MB)")
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        name = ""
        cd = r.headers.get("Content-Disposition") or ""
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)', cd)
        if m:
            name = urllib.parse.unquote(m.group(1))
        return data, ctype, name


def docling_md(data: bytes, name: str) -> str:
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in (("to_formats", "md"), ("image_export_mode", "placeholder")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    safe = re.sub(r'["\r\n]', "_", name or "dokument")
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{safe}"\r\n'
                 f"Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n")
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(DOCLING + "/v1/convert/file", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ValueError(f"Docling: {e.code} {e.read()[:200].decode(errors='replace')}")
    doc = res.get("document") or {}
    md = doc.get("md_content") or ""
    if not md and res.get("errors"):
        raise ValueError(f"Docling: {res['errors']}")
    return md


def t_read(args: dict) -> dict:
    url = str(args.get("url") or "").strip()
    limit = max(1000, min(int(args.get("max_zeichen") or 30000), 200000))
    start = max(0, int(args.get("ab_zeichen") or 0))
    if not url:
        raise ValueError("url fehlt: zuerst mit get-download-url einen Download-Link holen")
    if not allowed(url):
        raise ValueError("Nur Download-Links aus OneDrive/SharePoint oder vom Microsoft-365-Werkzeug "
                         "(get-download-url) sind erlaubt.")
    data, ctype, name = fetch(url)
    name = str(args.get("dateiname") or "") or name
    if ctype.startswith(TEXT_TYPES) or name.lower().endswith(TEXT_EXT):
        text = data.decode("utf-8", errors="replace")
    elif DOCLING:
        text = docling_md(data, name or "dokument")
    else:
        raise ValueError("Für PDF, Office-Dateien und Bilder muss in Formica „Docling“ eingeschaltet sein.")
    part = text[start:start + limit]
    out = {"dateiname": name, "zeichen_gesamt": len(text), "ab_zeichen": start, "inhalt": part}
    if start + limit < len(text):
        out["weiter"] = f"Gekürzt. Für den Rest mit ab_zeichen={start + limit} erneut aufrufen (neuer Link nötig)."
    return out


# Microsoft Graph rejects some query combinations for mail; models try them first and waste calls.
INSTRUCTIONS = """Hinweise für die Microsoft-365-Werkzeuge (Microsoft Graph):
Mails suchen:
- $search nie zusammen mit $orderby oder $filter verwenden (Fehler SearchWithOrderBy). $search liefert nach Relevanz sortiert: mit top 25 holen und selbst nach receivedDateTime sortieren. Absender: search "from:nachname", Betreff: "subject:wort".
- Neueste Mails eines bekannten Absenders: filter "receivedDateTime ge 2000-01-01T00:00:00Z and from/emailAddress/address eq 'name@domain.de'" mit orderby "receivedDateTime desc". Eigenschaften aus $orderby müssen in $filter zuerst vorkommen, sonst InefficientFilter.
- contains() auf Absender- oder Betreff-Felder und $count vermeiden (InefficientFilter).
- Ist die Mail-Adresse unbekannt: erst mit $search "from:nachname" suchen, Adresse aus dem Treffer nehmen, dann bei Bedarf mit $filter weiter.
- Umlaute: bei Namen mit ß oder Umlaut auch die Schreibweise mit ss/ae/oe/ue versuchen.
Mails schreiben (falls freigegeben): Antworten und Mails an andere nur als Entwurf in den Entwürfen des Benutzers: create-reply-draft bzw. create-reply-all-draft oder create-draft-email, den Text danach mit update-mail-message (body) setzen; der Benutzer prüft und sendet selbst in Outlook. send-mail und send-draft-message nur an die eigene Adresse des Benutzers, alles andere lehnt Formica ab. Nach dem Anlegen Betreff und Empfänger nennen und sagen, dass der Entwurf in Outlook unter Entwürfe liegt. Anhänge (falls das Werkzeug formica-anhang-hinzufuegen da ist): Dateien mit Formica-Download-Link (aus „Dateien erzeugen“ oder docuware_datei) nach dem Anlegen des Entwurfs mit formica-anhang-hinzufuegen und der Entwurfs-ID anhängen, je Datei ein Aufruf; nie Dateiinhalte selbst in die Mail kopieren und nie behaupten, etwas sei angehängt, wenn der Aufruf fehlschlug.
Dateien: Inhalt nur über get-download-url und dann m365_dokument_lesen. SharePoint: search-sharepoint-sites → Site-ID (host,guid,guid) → list-sharepoint-site-drives → list-folder-files mit item-id root; IDs nie selbst zusammensetzen.
Bei einem Fehler die Meldung lesen und die Abfrage danach anpassen, nicht dieselbe Abfrage wiederholen."""

TOOLS = {
    "m365_dokument_lesen": (
        t_read,
        "Liest den Inhalt einer Datei aus OneDrive, SharePoint oder eines Mail-Anhangs als Text (PDF, Word, Excel, "
        "PowerPoint, Bilder mit Texterkennung). Vorgehen: Datei mit den Microsoft-365-Werkzeugen finden, mit "
        "get-download-url einen Download-Link holen (target z. B. /drives/{drive-id}/items/{item-id} oder "
        "/me/messages/{id}/attachments/{id}/$value) und diesen Link hier sofort übergeben; Links gelten nur kurz "
        "und oft nur einmal, für jeden Aufruf einen neuen holen. SharePoint-Bibliotheken: search-sharepoint-sites "
        "liefert die Site-ID (Form host,guid,guid), list-sharepoint-site-drives mit dieser ID die Bibliotheken, "
        "list-folder-files mit drive-id und item-id 'root' den Inhalt; IDs nie selbst zusammensetzen.",
        {"type": "object", "properties": {
            "url": {"type": "string", "description": "Download-Link aus get-download-url"},
            "dateiname": {"type": "string", "description": "Dateiname mit Endung, falls bekannt (hilft beim Lesen)"},
            "max_zeichen": {"type": "integer", "description": "höchstens so viele Zeichen zurückgeben (Standard 30000)"},
            "ab_zeichen": {"type": "integer", "description": "ab dieser Stelle lesen (für lange Dokumente)"}},
         "required": ["url"]}),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "formica-m365read/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def _send(self, code: int, obj=None, extra: dict | None = None) -> None:
        data = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] in ("/", "/health"):
            return self._send(200, {"ok": True, "docling": bool(DOCLING)})
        self._send(405, {"error": "nur POST /mcp"})

    def do_DELETE(self):
        self._send(200, {})

    def do_POST(self):
        # read the body first: an early answer would leave it on a kept-alive connection
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.split("?")[0].rstrip("/") != "/mcp":
            return self._send(404, {"error": "unbekannt"})
        if not hmac.compare_digest((self.headers.get("Authorization") or "").encode(), f"Bearer {KEY}".encode()):
            return self._send(401, {"error": "Schlüssel fehlt oder falsch"})
        try:
            msg = json.loads(raw or b"{}")
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON"}})
        if isinstance(msg, list):
            res = [r for r in (self.rpc(m) for m in msg) if r is not None]
            return self._send(200, res) if res else self._send(202)
        res = self.rpc(msg)
        if res is None:
            return self._send(202)
        extra = {"Mcp-Session-Id": "formica-m365read"} if msg.get("method") == "initialize" else {}
        self._send(200, res, extra)

    def rpc(self, m: dict):
        mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}
        if mid is None:
            return None

        def ok(result):
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        if method == "initialize":
            return ok({"protocolVersion": params.get("protocolVersion") or "2025-03-26",
                       "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "Microsoft 365 Dokumente", "version": VERSION},
                       "instructions": INSTRUCTIONS})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": [{"name": n, "description": d, "inputSchema": s} for n, (_f, d, s) in TOOLS.items()]})
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in TOOLS:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unbekanntes Werkzeug {name}"}}
            try:
                result = TOOLS[name][0](args)
                log(f"{name}: {result.get('dateiname') or '?'}, {result.get('zeichen_gesamt')} Zeichen")
                return ok({"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}]})
            except (ValueError, urllib.error.URLError, TimeoutError, OSError) as e:
                msg = str(e)
                if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 404, 410):
                    msg = f"Link abgelaufen oder schon benutzt ({e.code}): mit get-download-url einen neuen holen."
                log(f"{name}: {msg}")
                return ok({"content": [{"type": "text", "text": f"Fehler: {msg}"}], "isError": True})
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unbekannt: {method}"}}


def main() -> None:
    if not KEY:
        sys.exit("MR_KEY ist nötig")
    log(f"Microsoft-365-Dokumente {VERSION}, Docling: {DOCLING or 'aus'}, Port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
