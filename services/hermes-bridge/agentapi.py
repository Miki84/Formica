"""Hermes as a tool for other agents (Claude Code, OpenCode, any MCP client): an MCP endpoint at
/agent/mcp (on Open WebUI's host: /formica-hermes/mcp). The user signs in with a personal API key of
Open WebUI (made in Open WebUI under Einstellungen -> Konto, after the usual Microsoft 365 sign-in): the bridge
asks Open WebUI who the key belongs to and which groups he is in, and hands the request to that user's own
Hermes profile, with his connections and memory. Keys are only good for that: Formica restricts Open WebUI's
API keys to the identity endpoints.

Tools: hermes_fragen (a task, waits up to ~50 s, else hands out a job id), hermes_ergebnis (the job's result),
hermes_neues_gespraech (start over). One conversation per user (Hermes keeps it, X-Hermes-Session-Id).
bridge.py sets B (itself).
"""
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

B = None
ENV = os.environ.get
ON = ENV("HB_AGENT_API") == "1"
GROUPS = {g.strip().lower() for g in (ENV("HB_AGENT_GROUPS") or "").split(",") if g.strip()}
OWUI = (ENV("HB_OWUI_URL") or "http://open-webui:8080").rstrip("/")
PUBLIC = (ENV("HB_PUBLIC_URL") or "").rstrip("/")
WAIT = float(ENV("HB_AGENT_WAIT") or 50)
_users: dict = {}
_jobs: dict = {}
_sessions: dict = {}  # uid -> Hermes session id
_lock = threading.Lock()


def owui(path: str, key: str):
    req = urllib.request.Request(OWUI + path, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None
        raise


def who(key: str) -> dict:
    """The Open WebUI user of a personal API key, with his groups; PermissionError if not allowed."""
    if not key.startswith("sk-"):
        raise PermissionError("Bitte einen persönlichen API-Schlüssel aus Open WebUI verwenden (beginnt mit sk-).")
    hit = _users.get(key)
    if hit and hit["t"] > time.time() - 120:
        if hit.get("error"):
            raise PermissionError(hit["error"])
        return hit["u"]
    try:
        me = owui("/api/v1/auths/", key)
    except (OSError, ValueError) as e:
        raise TimeoutError(f"Open WebUI nicht erreichbar: {e}") from e
    if not me or not me.get("id"):
        _users[key] = {"t": time.time(), "error": "Schlüssel ungültig, gelöscht oder API-Schlüssel nicht erlaubt."}
        raise PermissionError(_users[key]["error"])
    groups = owui("/api/v1/groups/", key) or []
    names = {str(g.get(k) or "").lower() for g in groups if isinstance(g, dict) for k in ("id", "name")} - {""}
    admin = me.get("role") == "admin"
    if not admin and not (names & GROUPS):
        _users[key] = {"t": time.time(), "error": "Ihr Konto ist für den Zugang zu Hermes von außen nicht "
                                                  "freigegeben (Gruppe fehlt). Bitte an die IT wenden."}
        raise PermissionError(_users[key]["error"])
    u = {"id": me["id"], "email": me.get("email") or "", "name": me.get("name") or "",
         "role": "admin" if admin else "user"}
    _users[key] = {"t": time.time(), "u": u}
    return u


def absolute(text: str) -> str:
    """File links of Hermes are relative to Open WebUI's host; outside the chat they need the host."""
    if PUBLIC:
        text = re.sub(r"\]\((/formica-hermes/)", lambda m: "](" + PUBLIC + m.group(1), text)
    return text


def ask(user: dict, task: str) -> str:
    prefix, key = B.profile_for(user)
    with _lock:
        sid = _sessions.setdefault(user["id"], f"agent-{uuid.uuid4().hex[:12]}")
    body = {"model": B.alias(prefix, key), "stream": False, "messages": [
        *([{"role": "system", "content": B.DELIVERY_HINT}] if B.MODE == "deploy" else []),
        {"role": "user", "content": task}]}
    u = urllib.parse.urlsplit(B.HERMES_URL + prefix + "/v1/chat/completions")
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=3600)
    try:
        c.request("POST", u.path, body=json.dumps(body).encode(), headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-Hermes-Session-Id": sid})
        r = c.getresponse()
        raw = r.read()
    finally:
        c.close()
    if r.status != 200:
        raise RuntimeError(f"Hermes antwortet {r.status}: {raw[:300].decode('utf-8', 'replace')}")
    msg = (json.loads(raw).get("choices") or [{}])[0].get("message") or {}
    text = msg.get("content") or ""
    if B.MODE == "deploy":
        text = B.rewrite_media(text, prefix)
    return absolute(text.strip()) or "(Hermes hat keinen Text geantwortet.)"


def job_run(jid: str, user: dict, task: str) -> None:
    try:
        res = ask(user, task)
        _jobs[jid].update(state="fertig", result=res)
    except Exception as e:  # noqa: BLE001 - the caller reads it with hermes_ergebnis
        _jobs[jid].update(state="Fehler", result=str(e)[:500])
    _jobs[jid]["done"] = time.time()
    B.log(f"Agent-Zugang: Auftrag {jid} für {user.get('email')}: {_jobs[jid]['state']}")


def t_ask(user, a: dict):
    task = str(a.get("auftrag") or "").strip()
    if not task:
        raise ValueError("auftrag fehlt")
    for k in [k for k, j in _jobs.items() if j.get("done") and j["done"] < time.time() - 86400]:
        _jobs.pop(k, None)
    if sum(1 for j in _jobs.values() if j["uid"] == user["id"] and j["state"] == "läuft") >= 2:
        raise PermissionError("Es laufen schon zwei Aufträge für Sie. Bitte erst hermes_ergebnis abfragen.")
    jid = uuid.uuid4().hex[:10]
    _jobs[jid] = {"uid": user["id"], "state": "läuft", "result": "", "started": time.time()}
    th = threading.Thread(target=job_run, args=(jid, user, task), daemon=True)
    th.start()
    th.join(WAIT)
    j = _jobs[jid]
    if j["state"] == "läuft":
        return (f"Hermes arbeitet noch (Auftrag {jid}). Rufe in etwa einer Minute hermes_ergebnis mit "
                f"auftrag_id={jid} auf.")
    return j["result"] if j["state"] == "fertig" else f"Fehler: {j['result']}"


def t_result(user, a: dict):
    jid = str(a.get("auftrag_id") or "")
    j = _jobs.get(jid)
    if not j or j["uid"] != user["id"]:
        raise KeyError("Auftrag nicht gefunden (oder von einem anderen Benutzer)")
    waited = 0.0
    while j["state"] == "läuft" and waited < WAIT:
        time.sleep(2)
        waited += 2
    if j["state"] == "läuft":
        return f"Hermes arbeitet noch an Auftrag {jid} (seit {int(time.time() - j['started'])} s). Später erneut abfragen."
    return j["result"] if j["state"] == "fertig" else f"Fehler: {j['result']}"


def t_new(user, a: dict):
    with _lock:
        _sessions[user["id"]] = f"agent-{uuid.uuid4().hex[:12]}"
    return "Neues Gespräch mit Hermes begonnen; der bisherige Verlauf zählt nicht mehr."


S = {"type": "string"}
TOOLS = {
    "hermes_fragen": (t_ask, "Einen Auftrag an den persönlichen Hermes-Agenten des Benutzers in Formica geben (Firmenwissen "
                      "und -systeme: DocuWare, Microsoft 365 mit Mails und Kalender, Ausschreibungs-Radar, Recherche, "
                      "Dateien im eigenen Arbeitscontainer). Hermes arbeitet selbstständig und antwortet mit Text und "
                      "Links zu Dateien. Dauert es länger, kommt eine auftrag_id für hermes_ergebnis. Der Verlauf "
                      "bleibt erhalten: Rückfragen beziehen sich auf vorige Aufträge.", {
        "type": "object", "properties": {"auftrag": {**S, "description": "was Hermes tun soll, in ganzen Sätzen"}},
        "required": ["auftrag"]}),
    "hermes_ergebnis": (t_result, "Das Ergebnis eines laufenden Auftrags abholen (wartet bis zu einer Minute).", {
        "type": "object", "properties": {"auftrag_id": S}, "required": ["auftrag_id"]}),
    "hermes_neues_gespraech": (t_new, "Den Verlauf mit Hermes zurücksetzen (neues Thema).", {
        "type": "object", "properties": {}}),
}


def handle(h, method: str) -> None:
    def send(code: int, obj) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode() if obj is not None else b""
        h.send_response(code)
        if obj is not None:
            h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(raw)))
        if code == 401:
            h.send_header("WWW-Authenticate", 'Bearer realm="Formica Hermes"')
        h.end_headers()
        h.wfile.write(raw)
    if not ON:
        return send(404, {"error": "Agent-Zugang ist in Formica nicht eingeschaltet"})
    if method == "GET":
        return send(405, {"error": "nur POST"})
    if method == "DELETE":
        return send(200, {})
    key = (h.headers.get("Authorization") or "")[7:].strip() or (h.headers.get("X-Api-Key") or "").strip()
    try:
        user = who(key)
    except PermissionError as e:
        return send(401 if "Schlüssel" in str(e) else 403, {"error": str(e)})
    except TimeoutError as e:
        return send(503, {"error": str(e)})
    n = int(h.headers.get("Content-Length") or 0)
    try:
        msg = json.loads(h.rfile.read(n) or b"{}")
    except ValueError:
        return send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON"}})
    out = [r for r in (rpc(user, m) for m in (msg if isinstance(msg, list) else [msg])) if r is not None]
    if not out:
        return send(202, None)
    send(200, out if isinstance(msg, list) else out[0])


def rpc(user: dict, m: dict):
    mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}
    if mid is None:
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or "2025-03-26",
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "Hermes (Formica)", "version": "1.0"},
                   "instructions": "Persönlicher Hermes-Agent des Benutzers in Formica. Für Firmenwissen und Aufgaben "
                                   "in Firmensystemen hermes_fragen nutzen; Hermes kann nicht auf die lokalen Dateien "
                                   "dieses Rechners zugreifen. Lange Aufträge mit hermes_ergebnis abholen."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": n, "description": d, "inputSchema": s} for n, (_f, d, s) in TOOLS.items()]})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in TOOLS:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unbekanntes Werkzeug {name}"}}
        try:
            return ok({"content": [{"type": "text", "text": str(TOOLS[name][0](user, args))}]})
        except (PermissionError, KeyError, ValueError, TimeoutError, RuntimeError) as e:
            return ok({"content": [{"type": "text", "text": f"Fehler: {e}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unbekannt: {method}"}}
