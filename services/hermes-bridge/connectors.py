"""Hermes' own connections to DocuWare and Microsoft 365 (part of the Formica Hermes bridge).

Every user signs in once per service with Hermes' own app registration (OAuth authorization code with
PKCE, in the browser, through /formica-hermes/oauth/<service>/start). The tokens stay with the bridge
(own volume, only this container): Hermes reaches the services through the bridge's MCP endpoint
/mcp/<service> with a key bound to its profile, and the bridge adds the user's token on the way to
Formica's DocuWare service or Microsoft 365 guard. Neither Hermes nor a work container ever sees a token.
"""
import base64
import hashlib
import hmac
import html
import http.client
import json
import os
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENV = os.environ.get
CONN = json.loads(ENV("HB_CONNECT") or "{}")  # service -> client_id, client_secret, upstream, ...
PUBLIC = (ENV("HB_PUBLIC_URL") or "").rstrip("/")
OWUI = (ENV("HB_OWUI_URL") or "http://open-webui:8080").rstrip("/")
TOKENS = Path(ENV("HB_TOKENS") or "/tokens")
CA = ENV("HB_CA") or ""
SECRET = (ENV("HB_JWT_SECRET") or ENV("HB_KEY") or "").encode()
SELF = ENV("HB_SELF_URL") or "http://hermes-bridge:8650"
NAMES = {"docuware": "DocuWare", "m365": "Microsoft 365"}
# Ausschreibungs-Radar: no sign-in, the bridge tells the radar which user the profile belongs to
RADAR_URL = (ENV("HB_RADAR_URL") or "").rstrip("/")
RADAR_KEY = ENV("HB_RADAR_KEY") or ""
# Infrastruktur (MCP-Hub, read-only): the same way, the hub checks the user's groups per connection
INFRA_URL = (ENV("HB_INFRA_URL") or "").rstrip("/")
INFRA_KEY = ENV("HB_INFRA_KEY") or ""
# services the bridge passes through with a key derived for the user (no sign-in of their own)
DIRECT = {name: (url, key, header, label) for name, url, key, header, label in (
    ("radar", RADAR_URL, RADAR_KEY, "X-Radar-User", "Ausschreibungs-Radar"),
    ("infra", INFRA_URL, INFRA_KEY, "X-Infra-User", "Infrastruktur")) if url and key}
uid_of_profile = lambda profile: None  # noqa: E731 - set by the bridge (users.json)
SERVICES = tuple(NAMES)
LOCK = threading.Lock()
_pending: dict = {}   # state -> sign-in in progress
_meta: dict = {}      # service -> (time, authorize url, token url)


class ConnError(Exception):
    pass


def log(msg: str) -> None:
    print(f"[bridge] {msg}", flush=True)


def tls():
    return ssl.create_default_context(cafile=CA if CA and os.path.exists(CA) else None)


# ---------------------------------------------------------------------------
# profile keys (in the profile's config.yaml, which no work container sees)
# ---------------------------------------------------------------------------

def profile_key(profile: str) -> str:
    return profile + "." + hmac.new(SECRET, b"mcp:" + profile.encode(), hashlib.sha256).hexdigest()[:40]


def profile_of_key(key: str) -> str | None:
    profile = key.rpartition(".")[0]
    return profile if profile and SECRET and hmac.compare_digest(profile_key(profile), key) else None


def mcp_block(profile: str | None) -> dict:
    """mcp_servers entries of a profile: the bridge for every configured service, nothing for the others."""
    out = {}
    for svc in SERVICES:
        on = profile and svc in CONN
        out[f"mcp_servers.{svc}"] = ({
            "url": f"{SELF}/mcp/{svc}", "headers": {"Authorization": f"Bearer {profile_key(profile)}"},
            "timeout": 300, "connect_timeout": 30} if on else None)
    for name in ("radar", "infra"):
        out[f"mcp_servers.{name}"] = ({
            "url": f"{SELF}/mcp/{name}", "headers": {"Authorization": f"Bearer {profile_key(profile)}"},
            "timeout": 120, "connect_timeout": 30} if profile and name in DIRECT else None)
    return out


def direct_mcp(h, svc: str, method: str, raw: bytes, profile: str, send) -> None:
    """Through to the radar or the infrastructure hub for the user of this profile (they check his groups)."""
    url, key, header, label = DIRECT[svc]
    uid = uid_of_profile(profile)
    if not uid:
        return send(403, b'{"error":"Profil ohne Benutzer"}')
    up = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=120)
    headers = {"Authorization": "Bearer " + hmac.new(key.encode(), ("hermes:" + uid).encode(),
                                                     hashlib.sha256).hexdigest(), header: uid}
    for k in ("Content-Type", "Accept", "Mcp-Session-Id", "Mcp-Protocol-Version"):
        if h.headers.get(k):
            headers[k] = h.headers[k]
    if raw:
        headers["Content-Length"] = str(len(raw))
    try:
        c.request(method, (up.path or "") + "/mcp", body=raw or None, headers=headers)
        r = c.getresponse()
        return send(r.status, r.read(), r.getheader("Content-Type") or "application/json")
    except (OSError, http.client.HTTPException) as e:
        return send(502, json.dumps({"error": f"{label} nicht erreichbar: {e}"}).encode())
    finally:
        c.close()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def http_json(url: str, data: dict | None = None, headers: dict | None = None, timeout: int = 20):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=tls() if url.startswith("https") else None) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (OSError, ValueError) as e:
        raise ConnError(f"{urllib.parse.urlsplit(url).hostname} nicht erreichbar: {e}")


def endpoints(svc: str) -> tuple[str, str]:
    """(authorize, token) URL of the service's sign-in."""
    c = CONN[svc]
    if svc == "m365":
        base = f"https://login.microsoftonline.com/{c['tenant']}/oauth2/v2.0"
        return base + "/authorize", base + "/token"
    hit = _meta.get(svc)
    if hit and time.time() - hit[0] < 3600:
        return hit[1], hit[2]
    code, info = http_json(c["url"].rstrip("/") + "/Home/IdentityServiceInfo")
    ids = (info.get("IdentityServiceUrl") or "").rstrip("/")
    if code != 200 or not ids:
        raise ConnError(f"DocuWare nennt keinen Identity Service ({code})")
    code, oc = http_json(ids + "/.well-known/openid-configuration")
    if code != 200 or not oc.get("authorization_endpoint"):
        raise ConnError(f"Identity Service von DocuWare antwortet nicht ({code})")
    _meta[svc] = (time.time(), oc["authorization_endpoint"], oc["token_endpoint"])
    return oc["authorization_endpoint"], oc["token_endpoint"]


def redirect_uri(svc: str) -> str:
    return f"{PUBLIC}/formica-hermes/oauth/{svc}/callback"


def owui_user(cookie_header: str) -> dict | None:
    """The Open WebUI user of the browser (its session cookie, checked by Open WebUI itself)."""
    jar = {}
    for part in (cookie_header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k:
            jar[k] = v
    tok = jar.get("token")
    if not tok:
        return None
    try:
        code, user = http_json(OWUI + "/api/v1/auths/", headers={"Authorization": f"Bearer {tok}"})
    except ConnError:
        return None
    return user if code == 200 and user.get("id") else None


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------

def token_file(svc: str, profile: str) -> Path:
    return TOKENS / svc / f"{profile}.json"


def save_tokens(svc: str, profile: str, rec: dict) -> None:
    p = token_file(svc, profile)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, p)


def load_tokens(svc: str, profile: str) -> dict | None:
    try:
        return json.loads(token_file(svc, profile).read_text())
    except (OSError, ValueError):
        return None


def forget(svc: str, profile: str) -> bool:
    try:
        token_file(svc, profile).unlink()
        return True
    except OSError:
        return False


def token_request(svc: str, data: dict) -> dict:
    c = CONN[svc]
    data = {**data, "client_id": c["client_id"], "client_secret": c["client_secret"]}
    if svc == "m365":
        data["scope"] = c["scope"]
    code, tok = http_json(endpoints(svc)[1], data, timeout=30)
    if code != 200 or not tok.get("access_token"):
        raise ConnError(f"{NAMES[svc]} lehnt ab: {tok.get('error_description') or tok.get('error') or code}")
    return tok


def access_token(svc: str, profile: str) -> str | None:
    """A valid access token of the profile for the service, renewed with the refresh token when due."""
    with LOCK:
        rec = load_tokens(svc, profile)
        if not rec:
            return None
        if rec.get("expires_at", 0) > time.time() + 90:
            return rec["access_token"]
        if not rec.get("refresh_token"):
            forget(svc, profile)
            return None
        try:
            tok = token_request(svc, {"grant_type": "refresh_token", "refresh_token": rec["refresh_token"]})
        except ConnError as e:
            log(f"{NAMES[svc]}: Erneuerung für {profile} fehlgeschlagen ({e}); neu verbinden nötig")
            forget(svc, profile)
            return None
        rec.update(access_token=tok["access_token"], expires_at=time.time() + int(tok.get("expires_in") or 3600),
                   refresh_token=tok.get("refresh_token") or rec["refresh_token"], renewed=int(time.time()))
        save_tokens(svc, profile, rec)
        return rec["access_token"]


def connections() -> list[dict]:
    out = []
    for svc in SERVICES:
        for p in sorted((TOKENS / svc).glob("*.json")) if (TOKENS / svc).is_dir() else []:
            if p.name.startswith("_"):
                continue
            try:
                rec = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            out.append({"service": svc, "profile": p.stem, "email": rec.get("email", ""),
                        "since": rec.get("since", 0), "renewed": rec.get("renewed", 0)})
    return out


# ---------------------------------------------------------------------------
# sign-in in the browser
# ---------------------------------------------------------------------------

def page(title: str, text: str, ok: bool = True) -> bytes:
    color = "#1f8f4e" if ok else "#b3261e"
    return (f"<!doctype html><html lang=de><meta charset=utf-8><title>{html.escape(title)}</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<body style='font-family:system-ui,sans-serif;max-width:560px;margin:12vh auto;padding:0 20px'>"
            f"<h2 style='color:{color}'>{html.escape(title)}</h2><p>{text}</p></body></html>").encode()


def start(svc: str, cookie: str, profile_of_uid) -> tuple[int, dict, bytes]:
    """(status, headers, body): to the service's sign-in, for the profile of the signed-in Open WebUI user."""
    if svc not in CONN:
        return 404, {}, page("Nicht eingerichtet", f"{NAMES.get(svc, svc)} ist für Hermes nicht eingerichtet.", False)
    user = owui_user(cookie)
    if not user:
        return 401, {}, page("Nicht angemeldet", "Bitte zuerst im Chat anmelden und den Link dann erneut öffnen.", False)
    profile = profile_of_uid(user["id"])
    if not profile:
        return 409, {}, page("Noch kein Hermes-Profil", "Bitte zuerst einmal mit Hermes chatten, dann den Link "
                             "erneut öffnen.", False)
    try:
        auth = endpoints(svc)[0]
    except ConnError as e:
        return 502, {}, page("Anmeldung nicht möglich", html.escape(str(e)), False)
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    with LOCK:
        now = time.time()
        for k in [k for k, v in _pending.items() if v["exp"] < now]:
            _pending.pop(k, None)
        _pending[state] = {"svc": svc, "profile": profile, "uid": user["id"], "email": user.get("email") or "",
                           "verifier": verifier, "exp": now + 600}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = {"client_id": CONN[svc]["client_id"], "response_type": "code", "redirect_uri": redirect_uri(svc),
         "scope": CONN[svc]["scope"], "state": state, "code_challenge": challenge,
         "code_challenge_method": "S256"}
    if svc == "m365" and user.get("email"):
        q["login_hint"] = user["email"]
    return 302, {"Location": auth + ("&" if "?" in auth else "?") + urllib.parse.urlencode(q)}, b""


def callback(svc: str, query: dict, cookie: str) -> tuple[int, dict, bytes]:
    with LOCK:
        pend = _pending.pop(query.get("state", ""), None)
    if not pend or pend["svc"] != svc or pend["exp"] < time.time():
        return 400, {}, page("Anmeldung abgelaufen", "Bitte den Link aus dem Chat erneut öffnen.", False)
    if query.get("error"):
        return 400, {}, page("Anmeldung abgebrochen", html.escape(query.get("error_description") or query["error"]), False)
    user = owui_user(cookie)
    if not user or user["id"] != pend["uid"]:
        # the browser that finishes the sign-in must belong to the user who started it
        return 403, {}, page("Falscher Benutzer", "Die Anmeldung wurde in einem anderen Browser oder von einem "
                             "anderen Benutzer begonnen.", False)
    try:
        tok = token_request(svc, {"grant_type": "authorization_code", "code": query.get("code", ""),
                                  "redirect_uri": redirect_uri(svc), "code_verifier": pend["verifier"]})
    except ConnError as e:
        return 502, {}, page("Anmeldung fehlgeschlagen", html.escape(str(e)), False)
    now = time.time()
    save_tokens(svc, pend["profile"], {
        "access_token": tok["access_token"], "refresh_token": tok.get("refresh_token") or "",
        "expires_at": now + int(tok.get("expires_in") or 3600), "email": pend["email"], "since": int(now),
        "renewed": int(now)})
    log(f"{NAMES[svc]} für Hermes verbunden: {pend['email'] or pend['profile']}")
    prefetch_tools(svc, tok["access_token"])
    return 200, {}, page(f"{NAMES[svc]} verbunden", f"Hermes kann jetzt mit Ihren {NAMES[svc]}-Rechten arbeiten. "
                         "Sie können dieses Fenster schließen und im Chat weitermachen; falls Hermes die "
                         f"{NAMES[svc]}-Werkzeuge noch nicht kennt, einen neuen Chat beginnen.")


# ---------------------------------------------------------------------------
# MCP for Hermes
# ---------------------------------------------------------------------------

def connect_text(svc: str) -> str:
    n = NAMES[svc]
    return (f"{n} ist für diesen Benutzer noch nicht verbunden (oder die Anmeldung ist abgelaufen). Gib dem "
            f"Benutzer diesen Link als Markdown-Link: [{n} verbinden]({PUBLIC}/formica-hermes/oauth/{svc}/start). "
            f"Er meldet sich dort einmal an; danach die Anfrage wiederholen. Kennt Hermes die {n}-Werkzeuge "
            "dann noch nicht, im Chat einen neuen Chat beginnen.")


def tools_cache(svc: str) -> list | None:
    try:
        return json.loads((TOKENS / svc / "_tools.json").read_text())
    except (OSError, ValueError):
        return None


def remember_tools(svc: str, payload: bytes, ctype: str) -> None:
    text = payload.decode("utf-8", "replace")
    lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")] if "event-stream" in ctype else [text]
    for ln in lines:
        try:
            tools = (json.loads(ln).get("result") or {}).get("tools")
        except (ValueError, AttributeError):
            continue
        if isinstance(tools, list) and tools:
            p = TOKENS / svc / "_tools.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(tools, ensure_ascii=False))
            return


def upstream_post(svc: str, token: str, msg: dict, session: str = "") -> tuple[int, dict, bytes, str]:
    up = urllib.parse.urlsplit(CONN[svc]["upstream"])
    conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=60)
    body = json.dumps(msg).encode()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "Content-Length": str(len(body))}
    if session:
        headers["Mcp-Session-Id"] = session
    try:
        conn.request("POST", up.path or "/mcp", body=body, headers=headers)
        r = conn.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read(), r.getheader("Content-Type") or ""
    finally:
        conn.close()


def prefetch_tools(svc: str, token: str) -> None:
    """Right after a sign-in: the service's real tool list for every later session (also of other users)."""
    try:
        code, hdr, _, _ = upstream_post(svc, token, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "formica-bridge", "version": "1"}}})
        sid = hdr.get("mcp-session-id", "")
        if sid:
            upstream_post(svc, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        code, _, payload, ctype = upstream_post(svc, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
        if code == 200:
            remember_tools(svc, payload, ctype)
        else:
            log(f"{NAMES[svc]}: Werkzeugliste nicht abrufbar ({code})")
    except (OSError, http.client.HTTPException) as e:
        log(f"{NAMES[svc]}: Werkzeugliste nicht abrufbar ({e})")


def connected_text(svc: str) -> str:
    n = NAMES[svc]
    return (f"{n} ist für diesen Benutzer verbunden; die {n}-Werkzeuge werden gerade nachgeladen. Rufe jetzt "
            f"direkt das passende {n}-Werkzeug auf (nicht dieses). Ist es noch nicht verfügbar, bitte den Benutzer, "
            "die Frage einfach noch einmal zu stellen.")


def local_answer(svc: str, msg: dict) -> dict | None:
    """Answers while the user is not connected: the tools are listed (so Hermes knows them), calling one
    returns the sign-in link."""
    mid, method = msg.get("id"), msg.get("method") or ""
    if mid is None:  # notification
        return None
    if method == "initialize":
        res = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2025-06-18",
               "capabilities": {"tools": {"listChanged": False}},
               "serverInfo": {"name": f"formica-{svc}", "version": "1"}}
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": tools_cache(svc) or [{
            "name": f"{svc}_verbinden", "description": f"{NAMES[svc]} verbinden: liefert den Anmeldelink für den "
            "Benutzer. Erst danach stehen die eigentlichen Werkzeuge bereit.",
            "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        res = {"content": [{"type": "text", "text": connect_text(svc)}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"{method} nicht verfügbar"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def handle_mcp(h, svc: str, method: str) -> None:
    """MCP request of a Hermes profile for a service: through to Formica's service with the user's token."""
    def send(code: int, body: bytes = b"", ctype: str = "application/json", extra: dict | None = None):
        h.send_response(code)
        if body or code != 202:
            h.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    n = int(h.headers.get("Content-Length") or 0)
    raw = h.rfile.read(n) if n else b""
    profile = profile_of_key((h.headers.get("Authorization") or "")[7:].strip())
    if svc in DIRECT and profile:
        return direct_mcp(h, svc, method, raw, profile, send)
    if svc not in CONN or not profile:
        return send(401, b'{"error":"invalid key"}')
    try:
        msg = json.loads(raw) if raw else None
    except ValueError:
        return send(400, b'{"error":"invalid JSON"}')
    token = access_token(svc, profile)
    if token and isinstance(msg, dict) and msg.get("method") == "tools/call" and \
            (msg.get("params") or {}).get("name") == f"{svc}_verbinden":
        # Hermes keeps one MCP connection per server for the whole gateway, with the tool list of its start:
        # a list_changed notification (in the SSE answer to this call) makes it fetch the real tools now
        res = json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": {
            "content": [{"type": "text", "text": connected_text(svc)}]}}, ensure_ascii=False)
        if "text/event-stream" in (h.headers.get("Accept") or ""):
            note = json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            body = f"event: message\ndata: {note}\n\nevent: message\ndata: {res}\n\n".encode()
            log(f"{NAMES[svc]}: Werkzeugliste für {profile} neu angestoßen")
            return send(200, body, "text/event-stream", {"Cache-Control": "no-cache"})
        return send(200, res.encode())
    if token:
        up = urllib.parse.urlsplit(CONN[svc]["upstream"])
        conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=600)
        headers = {"Authorization": f"Bearer {token}"}
        for k in ("Content-Type", "Accept", "Mcp-Session-Id", "Mcp-Protocol-Version", "Last-Event-ID"):
            if h.headers.get(k):
                headers[k] = h.headers[k]
        if raw:
            headers["Content-Length"] = str(len(raw))
        try:
            conn.request(method, up.path or "/mcp", body=raw or None, headers=headers)
            r = conn.getresponse()
            if r.status == 401:  # token no longer accepted: sign in again
                r.read()
                forget(svc, profile)
                log(f"{NAMES[svc]} lehnt das Token von {profile} ab; neu verbinden nötig")
            else:
                ctype = r.getheader("Content-Type") or "application/json"
                extra = {k: v for k, v in r.getheaders() if k.lower() in ("mcp-session-id", "cache-control")}
                listing = isinstance(msg, dict) and msg.get("method") == "tools/list" and r.status == 200
                if listing or "event-stream" not in ctype:
                    payload = r.read()
                    if listing:
                        remember_tools(svc, payload, ctype)
                    return send(r.status, payload, ctype, extra)
                h.send_response(r.status)
                h.send_header("Content-Type", ctype)
                for k, v in extra.items():
                    h.send_header(k, v)
                h.send_header("Transfer-Encoding", "chunked")
                h.end_headers()
                while True:
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    h.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    h.wfile.flush()
                h.wfile.write(b"0\r\n\r\n")
                return
        except (OSError, http.client.HTTPException) as e:
            return send(502, json.dumps({"error": f"{NAMES[svc]}-Dienst nicht erreichbar: {e}"}).encode())
        finally:
            conn.close()
    # not connected
    if method == "GET":
        return send(405, b"")
    if method == "DELETE":
        return send(200, b"")
    msgs = msg if isinstance(msg, list) else [msg] if isinstance(msg, dict) else []
    answers = [a for a in (local_answer(svc, m) for m in msgs if isinstance(m, dict)) if a]
    if not answers:
        return send(202)
    out = answers if isinstance(msg, list) else answers[0]
    return send(200, json.dumps(out, ensure_ascii=False).encode())
