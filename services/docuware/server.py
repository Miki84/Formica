#!/usr/bin/env python3
"""DocuWare for Open WebUI: a small MCP server (Streamable HTTP, JSON responses), read-only.

Every call runs as the Open WebUI user who asked: Open WebUI signs the user (X-OpenWebUI-User-Jwt), the
server finds that user in DocuWare (by e-mail or account name) and logs on as a trusted application user
on his behalf (OAuth grant "trusted", on-premises DocuWare 7.10+). So DocuWare's own rights decide what
the model sees. Python standard library only.

Two ways to sign in (DW_AUTH):
  oauth    DocuWare app registration (7.11+): every user signs in at DocuWare himself, through Open WebUI
           (OAuth authorization code). This server tells Open WebUI where DocuWare's Identity Service is
           (RFC 9728 protected resource metadata) and uses the user's token as it comes. No service account.
  trusted  as described above, with a trusted application user.

Environment:
  DW_AUTH           oauth | trusted (default trusted)
  DW_SCOPE          scopes for the app registration (oauth)
  DW_URL            DocuWare Platform URL, e.g. https://dms.domain.local/DocuWare/Platform
  DW_USER/DW_PASS   trusted application user (DocuWare: trusted user right)
  DW_ORG            organization name (optional, only with several organizations)
  DW_MATCH          email (default) | name: how an Open WebUI user is found in DocuWare
  DW_CA             PEM file with the CA of DocuWare's certificate (optional)
  DW_INSECURE       1: no certificate check (only for tests)
  DW_KEY            key Open WebUI sends as Bearer
  DW_JWT_SECRET     FORWARD_USER_INFO_HEADER_JWT_SECRET of Open WebUI
  DW_PORT           port (8000)
"""
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENV = os.environ.get
URL = re.sub(r"(?i)(/docuware/platform).*$", r"\1", (ENV("DW_URL") or "").rstrip("/"))
USER, PASS, ORG = ENV("DW_USER") or "", ENV("DW_PASS") or "", ENV("DW_ORG") or ""
MATCH = ENV("DW_MATCH") or "email"
KEY = ENV("DW_KEY") or ""
JWT_SECRET = ENV("DW_JWT_SECRET") or ""
PORT = int(ENV("DW_PORT") or 8000)
CLIENT_ID = "docuware.platform.net.client"
AUTH = ENV("DW_AUTH") or "trusted"
FILES = ENV("DW_FILES") or ""            # volume of "Dateien erzeugen": downloads for the chat
FILES_URL = (ENV("DW_FILES_URL") or "").rstrip("/")
MAX_FILE = 30 * 1024 * 1024
SCOPE = ENV("DW_SCOPE") or "docuware.platform dwprofile openid offline_access"
BEARER = "\x00bearer:"  # dw_user value that carries the user's own token (oauth)
VERSION = "1.5"

if ENV("DW_INSECURE") == "1":
    CTX = ssl._create_unverified_context()  # noqa: S323 - explicit test switch
else:
    CTX = ssl.create_default_context(cafile=ENV("DW_CA") or None) if ENV("DW_CA") else ssl.create_default_context()
    if ENV("DW_CA"):
        CTX.load_default_certs()

LOCK = threading.Lock()
_token_endpoint = ""
_tokens: dict = {}      # DocuWare user -> (expires, token)
_users = (0.0, [])      # (time, users of the organization)


MAX_RESULT = 10000   # characters of one search result for the chat (about 3000 tokens)
BUDGET = 60000       # characters of search/document results per user within BUDGET_TIME
BUDGET_TIME = 600
PAGE = 500           # documents per query page in evaluations
MAX_DOCS = 20000     # documents per evaluation at most


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class DWError(Exception):
    pass


# ---------------------------------------------------------------------------
# DocuWare
# ---------------------------------------------------------------------------

def http(url: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None,
         timeout: int = 60) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return r.status, r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type", "")
    except (urllib.error.URLError, OSError) as e:
        raise DWError(f"DocuWare nicht erreichbar ({getattr(e, 'reason', e)})") from None


_identity = ""


def identity_url() -> str:
    """DocuWare's Identity Service (the OAuth authorization server)."""
    global _identity
    if _identity:
        return _identity
    code, body, _ = http(URL + "/Home/IdentityServiceInfo", headers={"Accept": "application/json"})
    if code != 200:
        raise DWError(f"Identity Service nicht gefunden ({code})")
    _identity = json.loads(body).get("IdentityServiceUrl", "").rstrip("/")
    if not _identity:
        raise DWError("DocuWare nennt keinen Identity Service")
    return _identity


def token_endpoint() -> str:
    global _token_endpoint
    if _token_endpoint:
        return _token_endpoint
    ids = identity_url()
    code, body, _ = http(ids + "/.well-known/openid-configuration", headers={"Accept": "application/json"})
    if code != 200:
        raise DWError(f"Identity Service antwortet nicht ({code})")
    _token_endpoint = json.loads(body)["token_endpoint"]
    return _token_endpoint


def get_token(dw_user: str) -> str:
    """Access token as dw_user (trusted user logon); empty dw_user: the trusted user himself."""
    if dw_user.startswith(BEARER):
        return dw_user[len(BEARER):]
    with LOCK:
        hit = _tokens.get(dw_user)
        if hit and hit[0] > time.time() + 60:
            return hit[1]
    form = {"grant_type": "trusted" if dw_user else "password", "scope": "docuware.platform",
            "client_id": CLIENT_ID, "username": USER, "password": PASS}
    if dw_user:
        form["impersonateName"] = dw_user
    if ORG:
        form["organization"] = ORG
    code, body, _ = http(token_endpoint(), urllib.parse.urlencode(form).encode(),
                         {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    if code != 200:
        detail = ""
        try:
            j = json.loads(body)
            detail = j.get("error_description") or j.get("error") or ""
        except ValueError:
            pass
        raise DWError(f"Anmeldung an DocuWare abgelehnt ({code} {detail})".strip())
    j = json.loads(body)
    with LOCK:
        _tokens[dw_user] = (time.time() + int(j.get("expires_in") or 3600), j["access_token"])
    return j["access_token"]


def api(dw_user: str, path: str, body=None, accept: str = "application/json", raw: bool = False):
    tok = get_token(dw_user)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": "Bearer " + tok, "Accept": accept}
    if data is not None:
        headers["Content-Type"] = "application/json"
    code, out, ctype = http(URL + path, data, headers, "POST" if data is not None else "GET")
    if code == 401 and dw_user.startswith(BEARER):
        raise DWError("DocuWare-Anmeldung abgelaufen oder ungültig: im Chat über das Werkzeug-Symbol neu mit DocuWare verbinden.")
    if code == 401:  # token revoked: once more with a new one
        with LOCK:
            _tokens.pop(dw_user, None)
        headers["Authorization"] = "Bearer " + get_token(dw_user)
        code, out, ctype = http(URL + path, data, headers, "POST" if data is not None else "GET")
    if code >= 400:
        msg = out[:300].decode("utf-8", "replace")
        try:
            msg = json.loads(out).get("Message") or msg
        except ValueError:
            pass
        raise DWError(f"DocuWare {code}: {msg}")
    if raw:
        return out, ctype
    return json.loads(out or b"{}")


def dw_user_for(user: dict) -> str:
    """The DocuWare account of an Open WebUI user: by e-mail, or the part before @ as account name."""
    global _users
    email = (user.get("email") or "").strip().lower()
    if not email:
        raise DWError("Open WebUI hat keine E-Mail-Adresse des Benutzers mitgeschickt.")
    if MATCH == "name":
        return email.split("@", 1)[0]
    with LOCK:
        t, users = _users
    if time.time() - t > 600:
        data = api("", "/Organization/Users")
        users = data.get("User") or data.get("Users") or []
        with LOCK:
            _users = (time.time(), users)
    hits = [u.get("Name") or "" for u in users if (u.get("EMail") or "").strip().lower() == email]
    # never act as the service account itself (it would hand out its own, usually wider rights)
    own = [n for n in hits if n and n.lower() != USER.strip().lower()]
    if len(own) == 1:
        return own[0]
    if len(own) > 1:
        raise DWError(f"Mehrere DocuWare-Benutzer haben die E-Mail-Adresse {email} ({', '.join(own)}): "
                      "in DocuWare eindeutig machen.")
    if hits:
        raise DWError(f"Die E-Mail-Adresse {email} gehört in DocuWare nur dem Dienstkonto {USER}: beim Dienstkonto "
                      "eine andere E-Mail-Adresse eintragen und beim eigenen DocuWare-Benutzer diese.")
    raise DWError(f"Kein DocuWare-Benutzer mit der E-Mail-Adresse {email}.")


# ---------------------------------------------------------------------------
# values and texts
# ---------------------------------------------------------------------------

def value_of(field: dict):
    if field.get("IsNull"):
        return None
    v = field.get("Item")
    kind = field.get("ItemElementName") or ""
    if isinstance(v, str):
        m = re.match(r"/Date\((-?\d+)", v)
        if m:
            d = datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc)
            return d.strftime("%Y-%m-%d") if kind == "Date" else d.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, dict) and "Item" in v:  # keywords
        return ", ".join(str(x) for x in v.get("Item") or [])
    return v


def fields_of(doc: dict, everything: bool = False) -> dict:
    out = {}
    for f in doc.get("Fields") or []:
        if f.get("SystemField") and not everything and f.get("FieldName") not in ("DWSTOREDATETIME", "DWDOCID"):
            continue
        v = value_of(f)
        if v not in (None, ""):
            out[f.get("FieldLabel") or f.get("FieldName")] = v
    return out


def words(node) -> list[str]:
    out = []
    if isinstance(node, dict):
        if node.get("$type") == "Word" and node.get("Value"):
            return [str(node["Value"])]
        for v in node.values():
            out += words(v)
    elif isinstance(node, list):
        for v in node:
            out += words(v)
    return out


def textshot_text(data: dict) -> str:
    lines = []
    for page in data.get("Pages") or []:
        for item in page.get("Items") or []:
            if item.get("$type") != "TextZone":
                continue
            for ln in item.get("Ln") or []:
                w = words(ln)
                if w:
                    lines.append(" ".join(w))
            lines.append("")
        lines.append("")
    return "\n".join(lines).strip()


def open_link(cabinet: str, doc_id) -> str:
    return f"{URL}/WebClient/Integration?p=V&fc={urllib.parse.quote(cabinet)}&did={doc_id}"


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------

def cabinets(dw_user: str) -> list[dict]:
    data = api(dw_user, "/FileCabinets")
    return [{"id": c.get("Id"), "name": c.get("Name")} for c in data.get("FileCabinet") or []
            if not c.get("IsBasket")]


def cabinet_id(dw_user: str, x: str) -> str:
    """The model often passes the archive's name: Id or name (any case) -> Id."""
    x = (x or "").strip()
    for c in cabinets(dw_user):
        if x in (c["id"], c["name"]) or x.lower() == (c["name"] or "").lower():
            return c["id"]
    return x


def field_names(dw_user: str, fc: str) -> dict:
    """DB name or display name (lower case) -> DB name."""
    data = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc)}")
    out = {}
    for f in data.get("Fields") or []:
        db = f.get("DBFieldName")
        for k in (db, f.get("DisplayName")):
            if k and db:
                out.setdefault(k.lower(), db)
    return out


def t_cabinets(dw_user: str, args: dict):
    return {"archive": cabinets(dw_user)}


def t_fields(dw_user: str, args: dict):
    fc = cabinet_id(dw_user, args["archiv_id"])
    data = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc)}")
    return {"felder": [{"name": f.get("DBFieldName"), "bezeichnung": f.get("DisplayName"), "typ": f.get("DWFieldType")}
                       for f in data.get("Fields") or [] if f.get("Scope") != "System" and not f.get("SystemField")]}


def t_search(dw_user: str, args: dict):
    text = (args.get("suchtext") or "").strip()
    filt = args.get("felder") or {}
    limit = max(1, min(int(args.get("anzahl") or 10), 25))
    cond = []
    if text:
        cond.append({"DBName": "DocuWareFulltext", "Value": [text]})
    for k, v in filt.items():
        cond.append({"DBName": k, "Value": [str(v)]})
    if args.get("von") or args.get("bis"):
        cond.append({"DBName": "DWSTOREDATETIME", "Value": [args.get("von") or "", args.get("bis") or ""]})
    if not cond:
        raise DWError("Bitte einen Suchtext oder Feldwerte angeben.")
    wanted = args.get("archiv_id")
    fcs = [c for c in cabinets(dw_user) if not wanted or c["id"] == wanted or c["name"] == wanted]
    hits, errors, total = [], [], 0
    for fc in fcs:
        if len(hits) >= limit:
            break
        q = {"Condition": cond, "Operation": "And", "Count": limit - len(hits), "Start": 0,
             "SortOrder": [{"Field": "DWSTOREDATETIME", "Direction": "Desc"}], "ForceRefresh": True}
        try:
            data = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc['id'])}/Query/DialogExpression", q)
        except DWError as e:
            errors.append(f"{fc['name']}: {e}")
            continue
        cnt = data.get("Count") or {}
        total += int(cnt.get("Value") or 0) if isinstance(cnt, dict) else 0
        for d in data.get("Items") or []:
            hits.append({"archiv": fc["name"], "archiv_id": fc["id"], "dokument_id": d.get("Id"),
                         "titel": d.get("Title") or "", "felder": fields_of(d),
                         "link": open_link(fc["id"], d.get("Id"))})
    hits = hits[:limit]
    only = [x.lower() for x in args.get("nur_felder") or []]
    if only:
        for h in hits:
            h["felder"] = {k: v for k, v in h["felder"].items() if k.lower() in only}
    out = {"treffer": hits}
    if total > len(hits):
        out["gesamt"] = total
        out["hinweis"] = (f"{total} Treffer, gezeigt {len(hits)}. Für Summen, Anzahlen oder Auswertungen "
                          "docuware_auswertung verwenden statt viele Treffer zu laden.")
    while len(json.dumps(out, ensure_ascii=False)) > MAX_RESULT and len(out["treffer"]) > 1:
        out["treffer"] = out["treffer"][:max(1, len(out["treffer"]) * 2 // 3)]
        out["hinweis"] = (f"Ergebnis gekürzt auf {len(out['treffer'])} Treffer, damit es in den Chat passt; "
                          "mit nur_felder weniger Felder anfordern oder docuware_auswertung verwenden.")
    if errors and not hits:
        out["hinweise"] = errors[:5]
    return out


_used: dict = {}


def used(who: str, add: int = 0) -> int:
    """Characters of results a user got within BUDGET_TIME (protects the model's context)."""
    now = time.time()
    with LOCK:
        lst = [(t, n) for t, n in _used.get(who, []) if now - t < BUDGET_TIME]
        if add:
            lst.append((now, add))
        _used[who] = lst
        return sum(n for _, n in lst)


def number(v):
    """Amount from DocuWare: number, or text like 1.234,56 / 1234.56 / 1 234,56 €."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = re.sub(r"[^\d,.\-]", "", str(v))
    if not t:
        return None
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def raw_fields(doc: dict) -> dict:
    """DB name and label (lower case) -> value."""
    out = {}
    for f in doc.get("Fields") or []:
        v = value_of(f)
        for k in (f.get("FieldName"), f.get("FieldLabel")):
            if k:
                out[k.lower()] = v
    return out


def t_report(dw_user: str, args: dict):
    """Counts and sums in DocuWare itself, page by page: only the totals go back to the chat."""
    fc = cabinet_id(dw_user, args["archiv_id"])
    names = field_names(dw_user, fc)
    db = lambda n: names.get((n or "").strip().lower(), (n or "").strip())
    group = db(args.get("gruppieren_nach"))
    sumf = db(args.get("summe_feld"))
    for n in (args.get("gruppieren_nach"), args.get("summe_feld"), args.get("datum_feld")):
        if n and n.strip().lower() not in names and n.strip().upper() not in ("DWSTOREDATETIME",):
            raise DWError(f"Feld „{n}“ gibt es im Archiv nicht. Vorhanden: "
                          + ", ".join(sorted({v for v in names.values()}))[:1500])
    base = []
    if (args.get("suchtext") or "").strip():
        base.append({"DBName": "DocuWareFulltext", "Value": [args["suchtext"].strip()]})
    lists = {}
    for k, v in (args.get("felder") or {}).items():
        if isinstance(v, list):
            lists[db(k)] = [str(x) for x in v if str(x).strip()]
        else:
            base.append({"DBName": db(k), "Value": [str(v)]})
    if args.get("von") or args.get("bis"):
        base.append({"DBName": db(args.get("datum_feld")) or "DWSTOREDATETIME",
                     "Value": [args.get("von") or "", args.get("bis") or ""]})
    if not base and not lists:
        raise DWError("Bitte Feldwerte, einen Zeitraum (datum_feld mit von/bis) oder einen Suchtext angeben.")
    # a list of values: one query per value (DocuWare combines conditions with And)
    variants = [base]
    for k, vals in lists.items():
        variants = [c + [{"DBName": k, "Value": [v]}] for c in variants for v in vals] if vals else variants
    seen, groups, docs, no_value, limited, plain = set(), {}, 0, 0, False, False
    top = max(0, min(int(args.get("top") or 0), 10))
    datef = db(args.get("datum_feld")) if args.get("datum_feld") else ""
    want = [f for f in (group, sumf, datef if top else "") if f]
    for cond in variants:
        start = 0
        while True:
            q = {"Condition": cond, "Operation": "And", "Count": PAGE, "Start": start, "ForceRefresh": True}
            if want and not plain:
                q["Fields"] = want
            try:
                data = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc)}/Query/DialogExpression", q)
            except DWError as e:
                if plain or not want or " 400" not in str(e):
                    raise
                plain = True  # this DocuWare does not take the field selection: all fields then
                continue
            items = data.get("Items") or []
            for d in items:
                if d.get("Id") in seen:
                    continue
                seen.add(d.get("Id"))
                docs += 1
                rf = raw_fields(d)
                key = str(rf.get(group.lower()) if group else "gesamt")
                if group and rf.get(group.lower()) in (None, ""):
                    key = "(leer)"
                g = groups.setdefault(key, {"anzahl": 0, "summe": 0.0, "top": []})
                g["anzahl"] += 1
                if sumf:
                    n = number(rf.get(sumf.lower()))
                    if n is None:
                        no_value += 1
                    else:
                        g["summe"] += n
                        if top:
                            g["top"].append((n, d.get("Id"), d.get("Title") or "", rf.get(datef.lower()) if datef else None))
                            if len(g["top"]) > top * 4:  # keep the list short while counting
                                g["top"] = sorted(g["top"], key=lambda x: -x[0])[:top]
            if len(items) < PAGE:
                break
            start += PAGE
            if len(seen) >= MAX_DOCS:
                limited = True
                break
        if limited:
            break
    def biggest(v):
        return [{"betrag": round(n, 2), "titel": t[:80], **({"datum": dt} if dt else {}), "dokument_id": i,
                 "link": open_link(fc, i)} for n, i, t, dt in sorted(v["top"], key=lambda x: -x[0])[:top]]
    rows = sorted(({"gruppe": k, "anzahl": v["anzahl"], **({"summe": round(v["summe"], 2)} if sumf else {}),
                    **({"groesste": biggest(v)} if top and sumf else {})}
                   for k, v in groups.items()), key=lambda r: (-r.get("summe", 0), -r["anzahl"]))
    out = {"dokumente": docs, "ergebnis": rows[:200]}
    if sumf:
        out["summe_gesamt"] = round(sum(v["summe"] for v in groups.values()), 2)
        if no_value:
            out["ohne_betrag"] = no_value
        if docs and no_value == docs:
            out["hinweis"] = f"Feld {sumf} hatte bei keinem Dokument eine Zahl: Feldnamen mit docuware_felder prüfen."
    if len(rows) > 200:
        out["weitere_gruppen"] = len(rows) - 200
    if limited:
        out["begrenzt"] = f"Nur die ersten {MAX_DOCS} Dokumente ausgewertet; Zeitraum oder Filter enger fassen."
    return out


def t_document(dw_user: str, args: dict):
    fc, did = cabinet_id(dw_user, args["archiv_id"]), args["dokument_id"]
    maxc = max(1000, min(int(args.get("max_zeichen") or 8000), 40000))
    doc = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc)}/Documents/{urllib.parse.quote(str(did))}")
    out = {"titel": doc.get("Title") or "", "felder": fields_of(doc), "seiten": doc.get("TotalPages"),
           "link": open_link(fc, did), "text": ""}
    if args.get("text", True):
        parts = []
        for s in doc.get("Sections") or []:
            try:
                ts = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc)}/Sections/{urllib.parse.quote(s['Id'])}/Textshot")
                parts.append(textshot_text(ts))
            except DWError as e:
                parts.append(f"[kein Text für {s.get('OriginalFileName') or s.get('Id')}: {e}]")
            if sum(len(p) for p in parts) > maxc:
                break
        text = "\n\n".join(p for p in parts if p)
        out["text"] = text[:maxc] + ("\n[… gekürzt]" if len(text) > maxc else "")
        if not text:
            out["text"] = "[DocuWare hat für dieses Dokument keinen Volltext (OCR)]"
    return out


def t_file(dw_user: str, args: dict):
    """The document as PDF behind a download link (and for mail drafts: formica-anhang-hinzufuegen)."""
    if not FILES or not FILES_URL:
        raise DWError("Dateien können nicht bereitgestellt werden: in Formica die Lösung „Dateien erzeugen“ "
                      "einschalten. Bis dahin den Link zum Öffnen in DocuWare verwenden.")
    import secrets
    fc, did = cabinet_id(dw_user, args["archiv_id"]), str(args["dokument_id"])
    doc = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc)}/Documents/{urllib.parse.quote(did)}")
    data, ctype = api(dw_user, f"/FileCabinets/{urllib.parse.quote(fc)}/Documents/{urllib.parse.quote(did)}"
                      "/FileDownload?targetFileType=PDF&keepAnnotations=true", accept="application/pdf, */*", raw=True)
    if len(data) > MAX_FILE:
        raise DWError(f"Dokument zu groß ({len(data) // 1048576} MB, höchstens {MAX_FILE // 1048576} MB): "
                      "in DocuWare öffnen: " + open_link(fc, did))
    ext = "pdf" if "pdf" in (ctype or "").lower() or data[:5] == b"%PDF-" else "zip" if data[:2] == b"PK" else "bin"
    base = (args.get("dateiname") or doc.get("Title") or f"Dokument {did}").strip()
    base = re.sub(r"\.(pdf|zip|bin)$", "", re.sub(r"[^\w\-. äöüÄÖÜß]", "_", base), flags=re.I)[:80].strip(" .") or "Dokument"
    name = f"{base}.{ext}"
    token = secrets.token_urlsafe(18)
    d = os.path.join(FILES, token)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)
    url = f"{FILES_URL}/{token}/{name}".replace(" ", "%20")
    return {"dateiname": name, "groesse_kb": len(data) // 1024, "download_url": url, "markdown": f"[{name}]({url})",
            "hinweis": "Link als Markdown-Link weitergeben. An einen Outlook-Entwurf anhängen: "
                       "formica-anhang-hinzufuegen mit der Entwurfs-ID und diesem download_url."}


TOOLS = {
    "docuware_archive": (t_cabinets, "Listet die DocuWare-Archive (File Cabinets), auf die der Benutzer zugreifen darf.",
                         {"type": "object", "properties": {}}),
    "docuware_felder": (t_fields, "Zeigt die Indexfelder eines Archivs (Name, Bezeichnung, Typ), um gezielt nach "
                        "Feldwerten zu suchen.",
                        {"type": "object", "properties": {"archiv_id": {"type": "string"}}, "required": ["archiv_id"]}),
    "docuware_suche": (t_search, "Sucht einzelne Dokumente in DocuWare per Volltext und/oder Indexfeldern (z. B. "
                       "Lieferant, Rechnungsnummer), neueste zuerst. NICHT für Summen, Anzahlen, Kosten oder "
                       "Übersichten über viele Dokumente: dafür docuware_auswertung. Ohne archiv_id in allen Archiven. Liefert Archiv, "
                       "Dokument-ID, Titel, Indexwerte und einen Link zum Öffnen in DocuWare.",
                       {"type": "object", "properties": {
                           "suchtext": {"type": "string", "description": "Volltextsuche, z. B. Firmenname oder Nummer"},
                           "archiv_id": {"type": "string", "description": "optional: Id oder Name des Archivs"},
                           "felder": {"type": "object", "description": "optional: Feldname (DB-Name) -> Wert, "
                                      "Platzhalter * erlaubt", "additionalProperties": {"type": "string"}},
                           "von": {"type": "string", "description": "optional: abgelegt ab (JJJJ-MM-TT)"},
                           "bis": {"type": "string", "description": "optional: abgelegt bis (JJJJ-MM-TT)"},
                           "anzahl": {"type": "integer", "description": "höchstens so viele Treffer (Standard 10)"},
                           "nur_felder": {"type": "array", "items": {"type": "string"},
                                          "description": "optional: nur diese Indexfelder zurückgeben (spart Platz)"}}}),
    "docuware_auswertung": (t_report, "Wertet viele Dokumente direkt in DocuWare aus und liefert nur Ergebnisse: "
                            "Anzahl und Summe eines Betragsfelds, gruppiert nach einem Feld (z. B. Kosten pro "
                            "Kostenstelle, Rechnungen pro Lieferant), gefiltert nach Feldwerten und Zeitraum. "
                            "Für Summen, Anzahlen und Übersichten immer dieses Werkzeug statt docuware_suche nehmen. "
                            "Feldnamen vorher mit docuware_felder ermitteln. Ein Aufruf genügt auch für mehrere "
                            "Werte: Liste in felder angeben.",
                            {"type": "object", "properties": {
                                "archiv_id": {"type": "string"},
                                "gruppieren_nach": {"type": "string", "description": "Feldname, z. B. KOSTENSTELLE"},
                                "summe_feld": {"type": "string", "description": "Betragsfeld, z. B. NETTOBETRAG"},
                                "felder": {"type": "object", "description": "Filter: Feldname -> Wert oder Liste von "
                                           "Werten (jeder Wert einzeln, Platzhalter * erlaubt)"},
                                "datum_feld": {"type": "string", "description": "Datumsfeld für den Zeitraum, z. B. "
                                               "RECHNUNGSDATUM (sonst DWSTOREDATETIME = Ablagedatum)"},
                                "von": {"type": "string", "description": "JJJJ-MM-TT"},
                                "bis": {"type": "string", "description": "JJJJ-MM-TT"},
                                "suchtext": {"type": "string", "description": "optional: Volltext"},
                                "top": {"type": "integer", "description": "optional: so viele größte Belege pro "
                                        "Gruppe mitliefern (Betrag, Titel, Datum, Link), höchstens 10. Gut zum "
                                        "Nachprüfen großer Summen."}},
                             "required": ["archiv_id"]}),
    "docuware_datei": (t_file, "Stellt ein DocuWare-Dokument als PDF-Datei bereit (Download-Link für den Chat, "
                       "z. B. ein Werkszeugnis). Der Link kann mit formica-anhang-hinzufuegen an einen "
                       "Outlook-Entwurf gehängt werden.",
                       {"type": "object", "properties": {
                           "archiv_id": {"type": "string"}, "dokument_id": {"type": "string"},
                           "dateiname": {"type": "string", "description": "optional: Dateiname ohne Endung"}},
                        "required": ["archiv_id", "dokument_id"]}),
    "docuware_dokument": (t_document, "Liest ein Dokument: alle Indexwerte und den erkannten Text (OCR) des Inhalts.",
                          {"type": "object", "properties": {
                              "archiv_id": {"type": "string"}, "dokument_id": {"type": "string"},
                              "text": {"type": "boolean", "description": "Volltext mitliefern (Standard ja)"},
                              "max_zeichen": {"type": "integer", "description": "Textlänge begrenzen (Standard 20000)"}},
                           "required": ["archiv_id", "dokument_id"]}),
}


# ---------------------------------------------------------------------------
# HTTP / MCP
# ---------------------------------------------------------------------------

def b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_jwt(token: str) -> dict:
    try:
        head, body, sig = token.split(".")
        if json.loads(b64url(head)).get("alg") != "HS256":
            raise ValueError("alg")
        want = hmac.new(JWT_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(want, b64url(sig)):
            raise ValueError("Signatur")
        claims = json.loads(b64url(body))
        if int(claims.get("exp") or 0) < time.time() - 30:
            raise ValueError("abgelaufen")
        return {"id": str(claims.get("sub")), "email": claims.get("email") or "", "name": claims.get("name") or ""}
    except (ValueError, KeyError, TypeError) as e:
        raise PermissionError(f"Benutzerkennung von Open WebUI ungültig ({e})")


class Handler(BaseHTTPRequestHandler):
    server_version = "formica-docuware/" + VERSION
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
        path = self.path.split("?")[0].rstrip("/")
        if path in ("", "/health"):
            return self._send(200, {"ok": True, "docuware": URL, "auth": AUTH})
        if AUTH == "oauth" and path in ("/.well-known/oauth-protected-resource",
                                        "/.well-known/oauth-protected-resource/mcp"):
            try:  # no "resource": DocuWare's Identity Service does not know resource indicators
                return self._send(200, {"authorization_servers": [identity_url()],
                                        "scopes_supported": SCOPE.split(),
                                        "bearer_methods_supported": ["header"],
                                        "resource_name": "DocuWare"})
            except DWError as e:
                log(f"Identity Service: {e}")
                return self._send(502, {"error": str(e)})
        self._send(405, {"error": "nur POST /mcp"})

    def do_DELETE(self):
        self._send(200, {})

    def prm_url(self) -> str:
        return f"http://{self.headers.get('Host') or 'docuware:8000'}/.well-known/oauth-protected-resource/mcp"

    def do_POST(self):
        # read the body first: an early answer would leave it on a kept-alive connection
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.split("?")[0].rstrip("/") != "/mcp":
            return self._send(404, {"error": "unbekannt"})
        auth = self.headers.get("Authorization") or ""
        if AUTH == "oauth":
            if not auth.lower().startswith("bearer ") or len(auth) < 20:
                return self._send(401, {"error": "Anmeldung bei DocuWare nötig"},
                                  {"WWW-Authenticate": f'Bearer resource_metadata="{self.prm_url()}"'})
            self.token = auth[7:].strip()
        elif not hmac.compare_digest(auth.encode(), f"Bearer {KEY}".encode()):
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
        extra = {"Mcp-Session-Id": "formica-docuware"} if msg.get("method") == "initialize" else {}
        self._send(200, res, extra)

    def rpc(self, m: dict):
        mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}
        if mid is None:  # notification
            return None

        def ok(result):
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        if method == "initialize":
            return ok({"protocolVersion": params.get("protocolVersion") or "2025-03-26",
                       "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "DocuWare", "version": VERSION},
                       "instructions": "DocuWare-Dokumentenarchiv (nur lesen). Erst docuware_suche, dann "
                                       "docuware_dokument für Inhalt und Indexwerte. Links zu Dokumenten angeben. "
                                       "Für Summen, Anzahlen und Übersichten über viele Dokumente "
                                       "docuware_auswertung verwenden (rechnet in DocuWare, nur das Ergebnis "
                                       "kommt zurück), nicht viele Suchen hintereinander."})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": [{"name": n, "description": d, "inputSchema": s} for n, (_f, d, s) in TOOLS.items()]})
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in TOOLS:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unbekanntes Werkzeug {name}"}}
            try:
                if AUTH == "oauth":
                    user = {"email": self.headers.get("X-OpenWebUI-User-Email") or "?"}
                    dw_user = BEARER + self.token
                else:
                    user = self.user()
                    dw_user = dw_user_for(user)
                who = hashlib.sha256(dw_user.encode()).hexdigest()[:16]
                if name in ("docuware_suche", "docuware_dokument") and used(who) > BUDGET:
                    log(f"{name} für {user.get('email')}: Ergebnismenge begrenzt")
                    return ok({"content": [{"type": "text", "text": (
                        "Nicht ausgeführt: In den letzten Minuten wurden schon sehr viele Suchergebnisse geladen, "
                        "weitere passen nicht mehr in den Chat. Für Summen, Anzahlen oder Übersichten "
                        "docuware_auswertung verwenden (ein Aufruf, rechnet in DocuWare). Sonst mit dem "
                        "vorhandenen Ergebnis antworten oder den Benutzer bitten, die Frage einzugrenzen.")}],
                        "isError": True})
                result = TOOLS[name][0](dw_user, args)
                text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                if name in ("docuware_suche", "docuware_dokument"):
                    used(who, len(text))
                log(f"{name} für {user.get('email')}" + ("" if AUTH == "oauth" else f" als {dw_user}"))
                return ok({"content": [{"type": "text", "text": text}]})
            except (DWError, PermissionError, KeyError, ValueError) as e:
                log(f"{name}: {e}")
                return ok({"content": [{"type": "text", "text": f"Fehler: {e}"}], "isError": True})
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unbekannt: {method}"}}

    def user(self) -> dict:
        tok = self.headers.get("X-OpenWebUI-User-Jwt")
        if JWT_SECRET:
            if not tok:
                raise PermissionError("Open WebUI schickt keine Benutzerkennung.")
            return verify_jwt(tok)
        return {"id": self.headers.get("X-OpenWebUI-User-Id") or "",
                "email": self.headers.get("X-OpenWebUI-User-Email") or ""}


def main() -> None:
    if AUTH == "oauth":
        if not URL:
            sys.exit("DW_URL ist nötig")
        log(f"DocuWare-MCP {VERSION} für {URL}, Anmeldung per App-Registrierung (jeder Benutzer selbst), Port {PORT}")
    else:
        if not (URL and USER and PASS and KEY):
            sys.exit("DW_URL, DW_USER, DW_PASS und DW_KEY sind nötig")
        log(f"DocuWare-MCP {VERSION} für {URL}, Zuordnung per {MATCH}, Port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
