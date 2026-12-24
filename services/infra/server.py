"""Formica Infrastruktur: read-only chat tools for Proxmox VE, Grafana (with Prometheus behind it), LibreNMS and
Forgejo, as one MCP server (streamable HTTP, JSON answers). Standard library only.

Read-only twice over: the tokens should only have read rights (PVEAuditor, Viewer, global-read, read:repository),
and this server can only send GET requests to a fixed list of API paths. There is no pass-through: every tool
is a function here. The connections with their tokens live in /config/connections.json (written by Formica,
not visible to Open WebUI or the model). Every call goes to /log/calls.jsonl: who, which tool, which connection,
the arguments; never the results.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ENV = os.environ.get
VERSION = "1.0"
PORT = int(ENV("INFRA_PORT") or 8000)
MCP_KEY = ENV("INFRA_MCP_KEY") or ""
JWT_SECRET = ENV("INFRA_JWT_SECRET") or ""
CONF = Path(ENV("INFRA_CONFIG") or "/config/connections.json")
ACCESS = Path(ENV("INFRA_ACCESS") or "/config/access.json")
CALLS = Path(ENV("INFRA_LOG") or "/log/calls.jsonl")
MAX_CHARS = int(ENV("INFRA_MAX_CHARS") or 16000)  # per answer: lists are cut, the model's context is precious
TIMEOUT = 25
_lock = threading.Lock()
_cache = {"conf": None, "mtime": 0.0, "access": {}, "amtime": 0.0}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------------------
# configuration and access
# ---------------------------------------------------------------------------

def connections() -> list[dict]:
    try:
        m = CONF.stat().st_mtime
        if m != _cache["mtime"]:
            _cache.update(conf=json.loads(CONF.read_text()).get("connections") or [], mtime=m)
    except (OSError, ValueError):
        _cache["conf"] = _cache["conf"] or []
    return [c for c in _cache["conf"] or [] if c.get("enabled", True) and c.get("url")]


def user_of(uid: str) -> dict | None:
    try:
        m = ACCESS.stat().st_mtime
        if m != _cache["amtime"]:
            _cache.update(access=json.loads(ACCESS.read_text()).get("users") or {}, amtime=m)
    except (OSError, ValueError):
        pass
    return _cache["access"].get(uid)


def visible(user: dict, kind: str | None = None) -> list[dict]:
    """The connections this user may use (admins all; else the connection's groups, or the hub's)."""
    out = []
    for c in connections():
        if kind and c.get("type") != kind:
            continue
        groups = {g.lower() for g in c.get("groups") or []}
        if user.get("admin") or not groups or groups & set(user.get("groups") or []):
            out.append(c)
    return out


def b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwt_user(token: str) -> str:
    head, body, sig = token.split(".")
    want = hmac.new(JWT_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    if json.loads(b64url(head)).get("alg") != "HS256" or not hmac.compare_digest(want, b64url(sig)):
        raise PermissionError("Benutzerkennung ungültig")
    claims = json.loads(b64url(body))
    if int(claims.get("exp") or 0) < time.time() - 30:
        raise PermissionError("Benutzerkennung abgelaufen")
    return str(claims.get("sub") or claims.get("id") or "")


def mcp_user(h) -> dict | None:
    """Who calls: Open WebUI (service key + signed user) or the Hermes bridge (key derived for that user)."""
    auth = (h.headers.get("Authorization") or "")[7:].strip()
    uid = h.headers.get("X-Infra-User") or ""
    via = "chat"
    if uid and MCP_KEY and hmac.compare_digest(
            auth, hmac.new(MCP_KEY.encode(), ("hermes:" + uid).encode(), hashlib.sha256).hexdigest()):
        via = "hermes"
    elif MCP_KEY and hmac.compare_digest(auth, MCP_KEY) and JWT_SECRET and h.headers.get("X-OpenWebUI-User-Jwt"):
        try:
            uid = jwt_user(h.headers["X-OpenWebUI-User-Jwt"])
        except (PermissionError, ValueError, KeyError):
            return None
    else:
        return None
    u = user_of(uid)
    return {"id": uid, "via": via, **u} if u else None


# ---------------------------------------------------------------------------
# HTTP to the systems: GET only
# ---------------------------------------------------------------------------

def _ctx(c: dict) -> ssl.SSLContext:
    if not c.get("verify_tls", True):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context()
    if c.get("ca_pem"):
        ctx.load_verify_locations(cadata=c["ca_pem"])
    elif os.path.exists("/etc/formica/ca-bundle.pem"):
        ctx.load_verify_locations(cafile="/etc/formica/ca-bundle.pem")
    return ctx


def _auth(c: dict) -> dict:
    t, tok = c.get("type"), c.get("token") or ""
    if t == "proxmox":
        return {"Authorization": "PVEAPIToken=" + tok}  # user@realm!tokenid=uuid
    if t == "grafana":
        return {"Authorization": "Bearer " + tok}
    if t == "librenms":
        return {"X-Auth-Token": tok}
    if t == "forgejo":
        return {"Authorization": "token " + tok}
    return {}


def get(c: dict, path: str, query: dict | None = None):
    """One GET to the connection's API. The path is built here from fixed parts only (ids are quoted)."""
    base = c["url"].rstrip("/")
    prefix = {"proxmox": "/api2/json", "grafana": "", "librenms": "/api/v0", "forgejo": "/api/v1"}[c["type"]]
    q = "?" + urllib.parse.urlencode({k: v for k, v in (query or {}).items() if v not in (None, "")}) if query else ""
    req = urllib.request.Request(base + prefix + path + q, method="GET",
                                 headers={"Accept": "application/json", "User-Agent": f"Formica-Infra/{VERSION}",
                                          **_auth(c)})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ctx(c)) as r:
            data = json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        body = e.read()[:300].decode("utf-8", "replace")
        if e.code in (401, 403):
            raise PermissionError(f"{c['name']}: keine Berechtigung ({e.code}). Rechte des Tokens prüfen. {body}")
        raise ValueError(f"{c['name']}: HTTP {e.code} {body}")
    except (urllib.error.URLError, OSError) as e:
        raise ValueError(f"{c['name']}: nicht erreichbar ({getattr(e, 'reason', e)})")
    return data.get("data") if c["type"] == "proxmox" and isinstance(data, dict) else data


def q(s) -> str:
    return urllib.parse.quote(str(s), safe="")


def pick(user: dict, kind: str, name: str | None) -> dict:
    cs = visible(user, kind)
    if not cs:
        raise PermissionError(f"Keine {KIND_DE[kind]}-Verbindung freigegeben.")
    if name:
        for c in cs:
            if c["name"].lower() == str(name).lower() or c["id"] == name:
                return c
        raise ValueError(f"Verbindung „{name}“ unbekannt. Vorhanden: " + ", ".join(c["name"] for c in cs))
    if len(cs) > 1:
        raise ValueError("Mehrere Verbindungen, bitte „verbindung“ angeben: " + ", ".join(c["name"] for c in cs))
    return cs[0]


KIND_DE = {"proxmox": "Proxmox", "grafana": "Grafana", "librenms": "LibreNMS", "forgejo": "Forgejo"}


def gb(n) -> float:
    return round((n or 0) / 2**30, 1)


def pct(a, b) -> float | None:
    return round(100 * a / b, 1) if b else None


def ago(ts) -> str:
    if not ts:
        return ""
    d = time.time() - float(ts)
    return f"vor {int(d // 86400)} Tagen" if d >= 86400 else f"vor {int(d // 3600)} Std." if d >= 3600 else f"vor {int(d // 60)} Min."


def when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts))) if ts else ""


# ---------------------------------------------------------------------------
# Proxmox VE
# ---------------------------------------------------------------------------

def _guests(c: dict) -> list[dict]:
    return [r for r in get(c, "/cluster/resources", {"type": "vm"}) or [] if r.get("type") in ("qemu", "lxc")]


def _guest(c: dict, vmid) -> dict:
    vmid = int(vmid)
    g = next((r for r in _guests(c) if int(r.get("vmid") or 0) == vmid), None)
    if not g:
        raise ValueError(f"Gast {vmid} nicht gefunden")
    return g


def pve_uebersicht(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    res = get(c, "/cluster/resources") or []
    nodes = [{"knoten": r.get("node"), "status": r.get("status"), "cpu_prozent": round(100 * (r.get("cpu") or 0), 1),
              "kerne": r.get("maxcpu"), "ram_gb": gb(r.get("mem")), "ram_max_gb": gb(r.get("maxmem")),
              "laufzeit_tage": round((r.get("uptime") or 0) / 86400, 1)} for r in res if r.get("type") == "node"]
    guests = [r for r in res if r.get("type") in ("qemu", "lxc")]
    stor = [r for r in res if r.get("type") == "storage"]
    st = {}
    try:
        for s in get(c, "/cluster/status") or []:
            if s.get("type") == "cluster":
                st = {"name": s.get("name"), "quorum": bool(s.get("quorate")), "knoten": s.get("nodes")}
    except ValueError:
        pass
    return {"verbindung": c["name"], "cluster": st, "knoten": nodes,
            "gaeste": {"vms": sum(1 for g in guests if g["type"] == "qemu"), "container": sum(1 for g in guests if g["type"] == "lxc"),
                       "laufen": sum(1 for g in guests if g.get("status") == "running"),
                       "gestoppt": sum(1 for g in guests if g.get("status") != "running")},
            "speicher_voll": [{"speicher": s.get("storage"), "knoten": s.get("node"), "belegt_prozent": pct(s.get("disk"), s.get("maxdisk"))}
                              for s in stor if (pct(s.get("disk"), s.get("maxdisk")) or 0) >= 80]}


def pve_gaeste(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    out = []
    for g in sorted(_guests(c), key=lambda r: int(r.get("vmid") or 0)):
        if a.get("status") and g.get("status") != a["status"]:
            continue
        if a.get("knoten") and g.get("node") != a["knoten"]:
            continue
        if a.get("suche") and str(a["suche"]).lower() not in (str(g.get("name")) + " " + str(g.get("tags") or "")).lower():
            continue
        out.append({"vmid": g.get("vmid"), "name": g.get("name"), "typ": "VM" if g["type"] == "qemu" else "LXC",
                    "knoten": g.get("node"), "status": g.get("status"), "cpu_kerne": g.get("maxcpu"),
                    "ram_gb": gb(g.get("maxmem")), "disk_gb": gb(g.get("maxdisk")), "tags": g.get("tags") or "",
                    "laufzeit_tage": round((g.get("uptime") or 0) / 86400, 1), "vorlage": bool(g.get("template"))})
    return {"verbindung": c["name"], "anzahl": len(out), "gaeste": out}


def _nics(conf: dict) -> list[dict]:
    out = []
    for k, v in sorted(conf.items()):
        if re.fullmatch(r"net\d+", k):
            parts = dict(p.split("=", 1) for p in str(v).split(",") if "=" in p)
            out.append({"karte": k, "bridge": parts.get("bridge"), "vlan": parts.get("tag"),
                        "firewall": parts.get("firewall") == "1", "ip": parts.get("ip")})
    return out


def pve_gast_details(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    g = _guest(c, a.get("vmid"))
    kind = g["type"]
    conf = get(c, f"/nodes/{q(g['node'])}/{kind}/{int(g['vmid'])}/config") or {}
    disks = {k: v for k, v in conf.items() if re.fullmatch(r"(scsi|virtio|sata|ide|efidisk|tpmstate|rootfs|mp)\d*", k)}
    snaps = []
    try:
        snaps = [{"name": s.get("name"), "zeit": when(s.get("snaptime")), "beschreibung": (s.get("description") or "")[:120]}
                 for s in get(c, f"/nodes/{q(g['node'])}/{kind}/{int(g['vmid'])}/snapshot") or [] if s.get("name") != "current"]
    except ValueError:
        pass
    fw = {}
    try:
        fw = get(c, f"/nodes/{q(g['node'])}/{kind}/{int(g['vmid'])}/firewall/options") or {}
    except ValueError:
        pass
    return {"verbindung": c["name"], "vmid": g["vmid"], "name": g.get("name"), "typ": "VM" if kind == "qemu" else "LXC",
            "knoten": g["node"], "status": g.get("status"),
            "cpu": {"kerne": conf.get("cores"), "sockel": conf.get("sockets"), "typ": conf.get("cpu")},
            "ram_mb": conf.get("memory"), "autostart": conf.get("onboot") == 1, "betriebssystem": conf.get("ostype"),
            "unprivilegiert": conf.get("unprivileged") == 1 if kind == "lxc" else None,
            "disks": disks, "netzwerk": _nics(conf), "firewall_gast": bool(fw.get("enable")),
            "agent": conf.get("agent"), "beschreibung": (conf.get("description") or "")[:500],
            "snapshots": snaps, "tags": conf.get("tags") or ""}


def pve_firewall_pruefen(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    cluster = {}
    try:
        cluster = get(c, "/cluster/firewall/options") or {}
    except ValueError:
        pass
    probleme, ok = [], 0
    for g in _guests(c):
        if g.get("template"):
            continue
        kind, node, vmid = g["type"], g["node"], int(g["vmid"])
        try:
            conf = get(c, f"/nodes/{q(node)}/{kind}/{vmid}/config") or {}
            fw = get(c, f"/nodes/{q(node)}/{kind}/{vmid}/firewall/options") or {}
        except ValueError as e:
            probleme.append({"vmid": vmid, "name": g.get("name"), "fehler": str(e)[:120]})
            continue
        nics_off = [n["karte"] for n in _nics(conf) if not n["firewall"]]
        if nics_off or not fw.get("enable"):
            probleme.append({"vmid": vmid, "name": g.get("name"), "knoten": node, "status": g.get("status"),
                             "firewall_gast_aus": not fw.get("enable"), "karten_ohne_firewall": nics_off})
        else:
            ok += 1
    return {"verbindung": c["name"], "cluster_firewall_an": bool(cluster.get("enable")), "in_ordnung": ok,
            "auffaellig": probleme,
            "hinweis": "Die Regeln greifen nur, wenn die Firewall im Rechenzentrum (Cluster), am Gast und an der "
                       "Netzwerkkarte (firewall=1) eingeschaltet ist."}


def pve_backup_pruefen(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    jobs = get(c, "/cluster/backup") or []
    guests = [g for g in _guests(c) if not g.get("template")]
    covered = set()
    for j in jobs:
        if not j.get("enabled", 1):
            continue
        if j.get("all"):
            ex = {int(x) for x in str(j.get("exclude") or "").split(",") if x.strip().isdigit()}
            covered |= {int(g["vmid"]) for g in guests if int(g["vmid"]) not in ex and (not j.get("node") or j["node"] == g["node"])}
        else:
            covered |= {int(x) for x in str(j.get("vmid") or "").split(",") if x.strip().isdigit()}
        if j.get("pool"):
            try:
                pool = get(c, f"/pools/{q(j['pool'])}") or {}
                covered |= {int(m["vmid"]) for m in pool.get("members") or [] if m.get("vmid")}
            except ValueError:
                pass
    last = {}
    try:
        for t in get(c, "/cluster/tasks") or []:
            if t.get("type") == "vzdump" and t.get("status") == "OK":
                for vid in re.findall(r"\d+", str(t.get("id") or "")):
                    last[int(vid)] = max(last.get(int(vid), 0), int(t.get("endtime") or 0))
    except ValueError:
        pass
    ohne = [{"vmid": g["vmid"], "name": g.get("name"), "knoten": g["node"], "status": g.get("status")}
            for g in guests if int(g["vmid"]) not in covered]
    return {"verbindung": c["name"],
            "jobs": [{"id": j.get("id"), "aktiv": bool(j.get("enabled", 1)), "zeitplan": j.get("schedule"),
                      "ziel": j.get("storage"), "alle": bool(j.get("all")), "gaeste": j.get("vmid") or "",
                      "pool": j.get("pool") or "", "aufbewahrung": j.get("prune-backups") or "",
                      "notiz": j.get("comment") or ""} for j in jobs],
            "ohne_backup_job": ohne,
            "letzte_erfolgreiche_sicherung": {str(k): when(v) for k, v in sorted(last.items())},
            "hinweis": "Letzte Sicherung aus der Aufgabenliste von Proxmox (nur die jüngsten Aufgaben). Proxmox Backup "
                       "Server selbst ist nicht angebunden."}


def pve_speicher(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    out = [{"speicher": s.get("storage"), "knoten": s.get("node"), "typ": s.get("plugintype"), "status": s.get("status"),
            "belegt_gb": gb(s.get("disk")), "gesamt_gb": gb(s.get("maxdisk")), "belegt_prozent": pct(s.get("disk"), s.get("maxdisk")),
            "geteilt": bool(s.get("shared"))}
           for s in get(c, "/cluster/resources", {"type": "storage"}) or []]
    out.sort(key=lambda s: -(s["belegt_prozent"] or 0))
    return {"verbindung": c["name"], "speicher": out}


def _nodes(c: dict) -> list[str]:
    return [n.get("node") for n in get(c, "/nodes") or [] if n.get("status") == "online"]


def pve_ceph(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    last = None
    for n in _nodes(c):
        try:
            st = get(c, f"/nodes/{q(n)}/ceph/status") or {}
        except ValueError as e:
            last = e
            continue
        h = st.get("health") or {}
        pg = (st.get("pgmap") or {})
        osd = st.get("osdmap") or {}
        osd = osd.get("osdmap", osd)
        return {"verbindung": c["name"], "abgefragt_auf": n, "zustand": h.get("status"),
                "meldungen": {k: (v.get("summary") or {}).get("message") for k, v in (h.get("checks") or {}).items()},
                "osds": {"gesamt": osd.get("num_osds"), "up": osd.get("num_up_osds"), "in": osd.get("num_in_osds")},
                "pgs": {"gesamt": pg.get("num_pgs"), "zustaende": {s.get("state_name"): s.get("count") for s in pg.get("pgs_by_state") or []}},
                "belegt_prozent": pct(pg.get("bytes_used"), pg.get("bytes_total")),
                "belegt_tb": round((pg.get("bytes_used") or 0) / 2**40, 2), "gesamt_tb": round((pg.get("bytes_total") or 0) / 2**40, 2)}
    raise ValueError(f"Ceph-Status nicht abrufbar ({last or 'kein Knoten online'})")


def pve_aufgaben(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    hours = max(1, min(int(a.get("stunden") or 24), 24 * 14))
    cut = time.time() - hours * 3600
    tasks = [t for t in get(c, "/cluster/tasks") or [] if float(t.get("starttime") or 0) >= cut]
    bad = [t for t in tasks if t.get("status") not in (None, "OK") and t.get("endtime")]
    return {"verbindung": c["name"], "zeitraum_stunden": hours, "aufgaben": len(tasks),
            "fehlgeschlagen": [{"zeit": when(t.get("starttime")), "knoten": t.get("node"), "art": t.get("type"),
                                "ziel": t.get("id"), "benutzer": t.get("user"), "ergebnis": str(t.get("status"))[:200]}
                               for t in bad],
            "laufen": [{"seit": when(t.get("starttime")), "knoten": t.get("node"), "art": t.get("type"), "ziel": t.get("id")}
                       for t in tasks if not t.get("endtime")]}


def pve_updates(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    out = []
    for n in _nodes(c):
        item = {"knoten": n}
        try:
            ups = get(c, f"/nodes/{q(n)}/apt/update") or []
            item["offene_updates"] = len(ups)
            item["wichtige"] = [f"{u.get('Package')} {u.get('OldVersion')} → {u.get('Version')}" for u in ups
                                if re.match(r"(proxmox|pve|qemu|lxc|ceph|kernel|linux)", str(u.get("Package") or ""))][:25]
        except (ValueError, PermissionError) as e:
            item["updates"] = f"nicht abrufbar: {str(e)[:120]}"
        try:
            ver = get(c, f"/nodes/{q(n)}/version") or {}
            item["version"] = ver.get("version")
        except ValueError:
            pass
        try:
            certs = get(c, f"/nodes/{q(n)}/certificates/info") or []
            item["zertifikate"] = [{"datei": x.get("filename"), "gueltig_bis": when(x.get("notafter")),
                                    "tage_uebrig": int((float(x.get("notafter") or 0) - time.time()) // 86400)}
                                   for x in certs]
        except ValueError:
            pass
        out.append(item)
    return {"verbindung": c["name"], "knoten": out}


def pve_alte_snapshots(user, a):
    c = pick(user, "proxmox", a.get("verbindung"))
    days = max(1, min(int(a.get("tage") or 30), 3650))
    cut = time.time() - days * 86400
    out = []
    for g in _guests(c):
        try:
            for s in get(c, f"/nodes/{q(g['node'])}/{g['type']}/{int(g['vmid'])}/snapshot") or []:
                if s.get("name") != "current" and s.get("snaptime") and float(s["snaptime"]) < cut:
                    out.append({"vmid": g["vmid"], "gast": g.get("name"), "snapshot": s.get("name"),
                                "angelegt": when(s.get("snaptime")), "alter": ago(s.get("snaptime"))})
        except ValueError:
            continue
    return {"verbindung": c["name"], "aelter_als_tage": days, "snapshots": sorted(out, key=lambda x: x["angelegt"])}


# ---------------------------------------------------------------------------
# Grafana (and Prometheus through its data source proxy)
# ---------------------------------------------------------------------------

def grafana_dashboards(user, a):
    c = pick(user, "grafana", a.get("verbindung"))
    res = get(c, "/api/search", {"type": "dash-db", "query": a.get("suche") or "", "limit": 200}) or []
    return {"verbindung": c["name"], "dashboards": [{"titel": d.get("title"), "uid": d.get("uid"), "ordner": d.get("folderTitle") or "Allgemein",
                                                      "tags": d.get("tags") or [], "link": c["url"].rstrip("/") + (d.get("url") or "")} for d in res]}


def grafana_dashboard(user, a):
    c = pick(user, "grafana", a.get("verbindung"))
    d = get(c, f"/api/dashboards/uid/{q(a.get('uid') or '')}") or {}
    dash = d.get("dashboard") or {}
    panels = []

    def walk(ps):
        for p in ps or []:
            if p.get("type") == "row":
                walk(p.get("panels"))
                continue
            panels.append({"titel": p.get("title"), "art": p.get("type"),
                           "abfragen": [t.get("expr") or t.get("query") or t.get("rawSql") or "" for t in p.get("targets") or []][:5]})
    walk(dash.get("panels"))
    return {"verbindung": c["name"], "titel": dash.get("title"), "variablen": [v.get("name") for v in (dash.get("templating") or {}).get("list") or []],
            "panels": panels}


def grafana_alarme(user, a):
    c = pick(user, "grafana", a.get("verbindung"))
    alerts = get(c, "/api/alertmanager/grafana/api/v2/alerts", {"active": "true", "silenced": "false", "inhibited": "false"}) or []
    return {"verbindung": c["name"], "aktiv": len(alerts),
            "alarme": [{"name": (x.get("labels") or {}).get("alertname"), "seit": x.get("startsAt"),
                        "schwere": (x.get("labels") or {}).get("severity"),
                        "zusammenfassung": (x.get("annotations") or {}).get("summary") or (x.get("annotations") or {}).get("description"),
                        "labels": {k: v for k, v in (x.get("labels") or {}).items() if k not in ("alertname", "__alert_rule_uid__")}}
                       for x in alerts]}


def _prom_source(c: dict, name: str | None) -> dict:
    ds = [d for d in get(c, "/api/datasources") or [] if d.get("type") == "prometheus"]
    if not ds:
        raise ValueError("Keine Prometheus-Datenquelle in Grafana (oder keine Leserechte auf Datenquellen)")
    if name:
        for d in ds:
            if d.get("name", "").lower() == str(name).lower() or d.get("uid") == name:
                return d
        raise ValueError("Datenquelle unbekannt. Vorhanden: " + ", ".join(d.get("name") for d in ds))
    return next((d for d in ds if d.get("isDefault")), ds[0])


def prometheus_abfrage(user, a):
    c = pick(user, "grafana", a.get("verbindung"))
    expr = str(a.get("promql") or "").strip()
    if not expr or len(expr) > 2000:
        raise ValueError("promql angeben (höchstens 2000 Zeichen)")
    d = _prom_source(c, a.get("datenquelle"))
    minutes = max(0, min(int(a.get("minuten") or 0), 7 * 24 * 60))
    base = f"/api/datasources/proxy/uid/{q(d['uid'])}/api/v1/"
    if minutes:
        end = time.time()
        step = max(15, int(minutes * 60 / 60))  # about 60 points
        res = get(c, base + "query_range", {"query": expr, "start": int(end - minutes * 60), "end": int(end), "step": step}) or {}
    else:
        res = get(c, base + "query", {"query": expr}) or {}
    data = (res.get("data") or {})
    out = []
    for r in (data.get("result") or [])[:50]:
        m = r.get("metric") or {}
        if "values" in r:
            vals = r["values"]
            nums = [float(v[1]) for v in vals if v[1] not in ("NaN", "+Inf", "-Inf")]
            out.append({"serie": m, "punkte": len(vals), "min": min(nums) if nums else None, "max": max(nums) if nums else None,
                        "letzter": nums[-1] if nums else None, "verlauf": [[when(v[0]), v[1]] for v in vals[::max(1, len(vals) // 12)]]})
        else:
            out.append({"serie": m, "wert": (r.get("value") or [None, None])[1]})
    return {"verbindung": c["name"], "datenquelle": d.get("name"), "abfrage": expr, "zeitraum_minuten": minutes,
            "ergebnisse": len(data.get("result") or []), "serien": out}


# ---------------------------------------------------------------------------
# LibreNMS
# ---------------------------------------------------------------------------

def librenms_geraete(user, a):
    c = pick(user, "librenms", a.get("verbindung"))
    r = get(c, "/devices", {"type": "down" if a.get("nur_ausgefallen") else "all"}) or {}
    out = []
    for d in r.get("devices") or []:
        s = (str(d.get("hostname")) + " " + str(d.get("sysName")) + " " + str(d.get("os")) + " " + str(d.get("location") or "")).lower()
        if a.get("suche") and str(a["suche"]).lower() not in s:
            continue
        out.append({"id": d.get("device_id"), "name": d.get("sysName") or d.get("hostname"), "adresse": d.get("hostname"),
                    "status": "erreichbar" if d.get("status") in (1, "1", True) else "ausgefallen",
                    "os": d.get("os"), "hardware": d.get("hardware"), "version": d.get("version"),
                    "standort": d.get("location"), "laufzeit_tage": round((d.get("uptime") or 0) / 86400, 1),
                    "deaktiviert": bool(d.get("disabled")), "ignoriert": bool(d.get("ignore"))})
    return {"verbindung": c["name"], "anzahl": len(out), "geraete": out}


def librenms_alarme(user, a):
    c = pick(user, "librenms", a.get("verbindung"))
    r = get(c, "/alerts", {"state": 1}) or {}
    rules = {}
    try:
        rules = {x.get("id"): x for x in (get(c, "/rules") or {}).get("rules") or []}
    except (ValueError, PermissionError):
        pass
    out = []
    for x in r.get("alerts") or []:
        rule = rules.get(x.get("rule_id")) or {}
        out.append({"geraet": x.get("hostname") or x.get("device_id"), "regel": rule.get("name") or x.get("rule_id"),
                    "schwere": x.get("severity") or rule.get("severity"), "seit": x.get("timestamp"),
                    "bestaetigt": x.get("state") == 2})
    return {"verbindung": c["name"], "aktiv": len(out), "alarme": out}


def librenms_ports(user, a):
    c = pick(user, "librenms", a.get("verbindung"))
    host = str(a.get("geraet") or "").strip()
    if not host:
        raise ValueError("geraet angeben (Hostname, IP oder ID)")
    r = get(c, f"/devices/{q(host)}/ports", {"columns": "ifName,ifAlias,ifOperStatus,ifAdminStatus,ifSpeed,ifInErrors,ifOutErrors,ifVlan"}) or {}
    ports = r.get("ports") or []
    if a.get("nur_down"):
        ports = [p for p in ports if p.get("ifOperStatus") != "up" and p.get("ifAdminStatus") == "up"]
    return {"verbindung": c["name"], "geraet": host, "ports": [
        {"name": p.get("ifName"), "beschreibung": p.get("ifAlias"), "status": p.get("ifOperStatus"),
         "admin": p.get("ifAdminStatus"), "mbit": int(p.get("ifSpeed") or 0) // 1_000_000 if p.get("ifSpeed") else None,
         "vlan": p.get("ifVlan"), "fehler_ein": p.get("ifInErrors"), "fehler_aus": p.get("ifOutErrors")} for p in ports]}


def librenms_ereignisse(user, a):
    c = pick(user, "librenms", a.get("verbindung"))
    host = str(a.get("geraet") or "").strip()
    path = f"/logs/eventlog/{q(host)}" if host else "/logs/eventlog"
    r = get(c, path, {"limit": max(1, min(int(a.get("anzahl") or 50), 200))}) or {}
    return {"verbindung": c["name"], "ereignisse": [{"zeit": x.get("datetime"), "geraet": x.get("hostname") or x.get("device_id"),
                                                      "art": x.get("type"), "meldung": str(x.get("message"))[:300]}
                                                     for x in r.get("logs") or []]}


# ---------------------------------------------------------------------------
# Forgejo
# ---------------------------------------------------------------------------

def _repo(a) -> str:
    r = str(a.get("repo") or "").strip().strip("/")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", r) or any(x in (".", "..") for x in r.split("/")):
        raise ValueError("repo als besitzer/name angeben, z. B. homelab/infra")
    o, n = r.split("/")
    return f"{q(o)}/{q(n)}"


def git_repos(user, a):
    c = pick(user, "forgejo", a.get("verbindung"))
    r = get(c, "/repos/search", {"q": a.get("suche") or "", "limit": 50}) or {}
    return {"verbindung": c["name"], "repos": [{"repo": x.get("full_name"), "beschreibung": x.get("description"),
                                                 "standardzweig": x.get("default_branch"), "geaendert": x.get("updated_at"),
                                                 "privat": x.get("private"), "link": x.get("html_url")} for x in r.get("data") or []]}


def git_dateien(user, a):
    c = pick(user, "forgejo", a.get("verbindung"))
    repo = _repo(a)
    ref = str(a.get("ref") or "")
    if not ref:
        ref = (get(c, f"/repos/{repo}") or {}).get("default_branch") or "main"
    t = get(c, f"/repos/{repo}/git/trees/{q(ref)}", {"recursive": "true", "per_page": 10000}) or {}
    pfad = str(a.get("pfad") or "").strip("/")
    files = [x.get("path") for x in t.get("tree") or [] if x.get("type") == "blob" and (not pfad or x.get("path", "").startswith(pfad))]
    if a.get("suche"):
        files = [f for f in files if str(a["suche"]).lower() in f.lower()]
    return {"verbindung": c["name"], "repo": a.get("repo"), "ref": ref, "anzahl": len(files), "dateien": files[:400],
            "gekuerzt": bool(t.get("truncated")) or len(files) > 400}


def git_datei_lesen(user, a):
    c = pick(user, "forgejo", a.get("verbindung"))
    repo = _repo(a)
    parts = [p for p in str(a.get("pfad") or "").strip("/").split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError("pfad ohne . und ..")
    path = "/".join(q(p) for p in parts)
    if not path:
        raise ValueError("pfad angeben")
    d = get(c, f"/repos/{repo}/contents/{path}", {"ref": a.get("ref") or ""}) or {}
    if isinstance(d, list):
        return {"verbindung": c["name"], "ordner": a.get("pfad"), "eintraege": [x.get("name") + ("/" if x.get("type") == "dir" else "") for x in d]}
    raw = base64.b64decode(d.get("content") or "") if d.get("encoding") == "base64" else (d.get("content") or "").encode()
    if b"\0" in raw[:4000]:
        return {"verbindung": c["name"], "pfad": d.get("path"), "hinweis": "Binärdatei, nicht als Text lesbar", "groesse": d.get("size")}
    text = raw.decode("utf-8", "replace")
    return {"verbindung": c["name"], "pfad": d.get("path"), "groesse": d.get("size"), "link": d.get("html_url"),
            "inhalt": text[:MAX_CHARS - 2000], "gekuerzt": len(text) > MAX_CHARS - 2000}


def git_commits(user, a):
    c = pick(user, "forgejo", a.get("verbindung"))
    repo = _repo(a)
    r = get(c, f"/repos/{repo}/commits", {"sha": a.get("ref") or "", "path": a.get("pfad") or "",
                                           "limit": max(1, min(int(a.get("anzahl") or 20), 100)), "stat": "false",
                                           "verification": "false", "files": "false"}) or []
    return {"verbindung": c["name"], "repo": a.get("repo"), "commits": [
        {"sha": (x.get("sha") or "")[:10], "zeit": ((x.get("commit") or {}).get("author") or {}).get("date"),
         "autor": ((x.get("commit") or {}).get("author") or {}).get("name"),
         "nachricht": str((x.get("commit") or {}).get("message") or "").strip()[:300]} for x in r]}


def git_issues(user, a):
    c = pick(user, "forgejo", a.get("verbindung"))
    repo = _repo(a)
    r = get(c, f"/repos/{repo}/issues", {"state": a.get("status") or "open", "type": "issues", "q": a.get("suche") or "",
                                          "limit": 50}) or []
    return {"verbindung": c["name"], "repo": a.get("repo"), "issues": [
        {"nummer": x.get("number"), "titel": x.get("title"), "status": x.get("state"), "autor": (x.get("user") or {}).get("login"),
         "labels": [lb.get("name") for lb in x.get("labels") or []], "geaendert": x.get("updated_at"),
         "text": str(x.get("body") or "")[:500], "link": x.get("html_url")} for x in r]}


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------

V = {"verbindung": {"type": "string", "description": "Name der Verbindung (nur nötig, wenn es mehrere gibt)"}}
S = lambda props=None, req=None: {"type": "object", "properties": {**V, **(props or {})}, **({"required": req} if req else {})}  # noqa: E731
TOOLS = {
    "pve_uebersicht": ("proxmox", pve_uebersicht, "Proxmox: Cluster, Knoten mit CPU/RAM, Anzahl Gäste, fast volle Speicher.", S()),
    "pve_gaeste": ("proxmox", pve_gaeste, "Proxmox: alle VMs und Container mit Status, Knoten, Ressourcen und Tags. Filter optional.",
                   S({"status": {"type": "string", "enum": ["running", "stopped"]}, "knoten": {"type": "string"},
                      "suche": {"type": "string", "description": "Teil von Name oder Tag"}})),
    "pve_gast_details": ("proxmox", pve_gast_details, "Proxmox: Konfiguration eines Gastes (Disks, Netzwerk mit Firewall je Karte, Autostart, Snapshots).",
                         S({"vmid": {"type": "integer"}}, ["vmid"])),
    "pve_firewall_pruefen": ("proxmox", pve_firewall_pruefen, "Proxmox: bei welchen Gästen die Firewall am Gast oder an einer Netzwerkkarte aus ist.", S()),
    "pve_backup_pruefen": ("proxmox", pve_backup_pruefen, "Proxmox: Backup-Jobs, Gäste ohne Backup-Job, letzte erfolgreiche Sicherung.", S()),
    "pve_speicher": ("proxmox", pve_speicher, "Proxmox: alle Speicher mit Belegung, vollste zuerst.", S()),
    "pve_ceph": ("proxmox", pve_ceph, "Proxmox: Zustand von Ceph (HEALTH, Meldungen, OSDs, PGs, Belegung).", S()),
    "pve_aufgaben": ("proxmox", pve_aufgaben, "Proxmox: fehlgeschlagene und laufende Aufgaben (Backups, Migrationen …) der letzten Stunden.",
                     S({"stunden": {"type": "integer", "description": "Zeitraum, Standard 24"}})),
    "pve_updates": ("proxmox", pve_updates, "Proxmox: Version, offene Updates und Ablauf der Zertifikate je Knoten.", S()),
    "pve_alte_snapshots": ("proxmox", pve_alte_snapshots, "Proxmox: Snapshots, die älter als N Tage sind.",
                           S({"tage": {"type": "integer", "description": "Standard 30"}})),
    "grafana_dashboards": ("grafana", grafana_dashboards, "Grafana: Dashboards mit Ordner und Link.", S({"suche": {"type": "string"}})),
    "grafana_dashboard": ("grafana", grafana_dashboard, "Grafana: Panels eines Dashboards mit ihren Abfragen (PromQL), z. B. als Vorlage für prometheus_abfrage.",
                          S({"uid": {"type": "string"}}, ["uid"])),
    "grafana_alarme": ("grafana", grafana_alarme, "Grafana: aktive Alarme.", S()),
    "prometheus_abfrage": ("grafana", prometheus_abfrage, "Prometheus über Grafana: PromQL-Abfrage, jetzt oder über die letzten N Minuten (zusammengefasst).",
                           S({"promql": {"type": "string"}, "minuten": {"type": "integer", "description": "0 = aktueller Wert"},
                              "datenquelle": {"type": "string"}}, ["promql"])),
    "librenms_geraete": ("librenms", librenms_geraete, "LibreNMS: Netzwerkgeräte mit Status, OS, Standort; optional nur ausgefallene.",
                         S({"suche": {"type": "string"}, "nur_ausgefallen": {"type": "boolean"}})),
    "librenms_alarme": ("librenms", librenms_alarme, "LibreNMS: aktive Alarme.", S()),
    "librenms_ports": ("librenms", librenms_ports, "LibreNMS: Ports eines Geräts (Status, Geschwindigkeit, VLAN, Fehler).",
                       S({"geraet": {"type": "string"}, "nur_down": {"type": "boolean"}}, ["geraet"])),
    "librenms_ereignisse": ("librenms", librenms_ereignisse, "LibreNMS: Ereignisprotokoll, für ein Gerät oder alle.",
                            S({"geraet": {"type": "string"}, "anzahl": {"type": "integer"}})),
    "git_repos": ("forgejo", git_repos, "Forgejo: Repositories suchen.", S({"suche": {"type": "string"}})),
    "git_dateien": ("forgejo", git_dateien, "Forgejo: Dateien eines Repos auflisten (optional Ordner oder Suchbegriff).",
                    S({"repo": {"type": "string", "description": "besitzer/name"}, "ref": {"type": "string"},
                       "pfad": {"type": "string"}, "suche": {"type": "string"}}, ["repo"])),
    "git_datei_lesen": ("forgejo", git_datei_lesen, "Forgejo: eine Datei lesen (oder einen Ordner auflisten).",
                        S({"repo": {"type": "string"}, "pfad": {"type": "string"}, "ref": {"type": "string"}}, ["repo", "pfad"])),
    "git_commits": ("forgejo", git_commits, "Forgejo: letzte Commits, optional für einen Pfad.",
                    S({"repo": {"type": "string"}, "pfad": {"type": "string"}, "ref": {"type": "string"}, "anzahl": {"type": "integer"}}, ["repo"])),
    "git_issues": ("forgejo", git_issues, "Forgejo: Issues eines Repos.",
                   S({"repo": {"type": "string"}, "status": {"type": "string", "enum": ["open", "closed", "all"]},
                      "suche": {"type": "string"}}, ["repo"])),
}


def shrink(obj) -> str:
    """JSON for the model, cut to MAX_CHARS: long lists lose their tail (with a note), not their structure."""
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= MAX_CHARS:
        return text
    def cut(o, n):
        if isinstance(o, list) and len(o) > n:
            return o[:n] + [f"… {len(o) - n} weitere (Filter nutzen)"]
        if isinstance(o, list):
            return [cut(x, n) for x in o]
        if isinstance(o, dict):
            return {k: cut(v, n) for k, v in o.items()}
        if isinstance(o, str) and len(o) > 2000:
            return o[:2000] + " …"
        return o
    for n in (100, 50, 25, 10, 5):
        text = json.dumps(cut(obj, n), ensure_ascii=False, separators=(",", ":"))
        if len(text) <= MAX_CHARS:
            return text
    return text[:MAX_CHARS] + " … (gekürzt)"


def record(user: dict, tool: str, args: dict, ok: bool, ms: int, err: str = "") -> None:
    e = {"t": int(time.time()), "user": user.get("email") or user.get("id"), "via": user.get("via") or "chat", "tool": tool,
         "verbindung": args.get("verbindung") or "", "args": {k: v for k, v in args.items() if k != "verbindung"},
         "ok": ok, "ms": ms, "fehler": err[:300]}
    try:
        with _lock:
            CALLS.parent.mkdir(parents=True, exist_ok=True)
            if CALLS.exists() and CALLS.stat().st_size > 4 * 2**20:
                os.replace(CALLS, CALLS.with_suffix(".jsonl.1"))
            with open(CALLS, "a", encoding="utf-8") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    except OSError as ex:
        log(f"Protokoll: {ex}")


def mcp_rpc(user: dict, m: dict):
    mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}
    if mid is None:
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        names = ", ".join(f"{c['name']} ({KIND_DE[c['type']]})" for c in visible(user))
        return ok({"protocolVersion": params.get("protocolVersion") or "2025-03-26",
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "Formica Infrastruktur", "version": VERSION},
                   "instructions": "Nur lesender Zugriff auf die Infrastruktur. Verbindungen: " + (names or "keine")
                                   + ". Für Änderungen (Neustart, Konfiguration) gibt es keine Werkzeuge: dem Benutzer "
                                     "sagen, was zu tun wäre."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        kinds = {c["type"] for c in visible(user)}
        return ok({"tools": [{"name": n, "description": d, "inputSchema": sc}
                             for n, (k, _f, d, sc) in TOOLS.items() if k in kinds]})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in TOOLS or not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unbekanntes Werkzeug {name}"}}
        t0 = time.time()
        try:
            res = TOOLS[name][1](user, args)
            record(user, name, args, True, int((time.time() - t0) * 1000))
            return ok({"content": [{"type": "text", "text": shrink(res)}]})
        except (PermissionError, KeyError, ValueError, TypeError) as e:
            record(user, name, args, False, int((time.time() - t0) * 1000), str(e))
            return ok({"content": [{"type": "text", "text": f"Fehler: {e}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unbekannt: {method}"}}


def test_connection(c: dict) -> dict:
    """For Formica's "Verbindung testen": reach the system, show what the token may do."""
    t = c.get("type")
    try:
        if t == "proxmox":
            ver = get(c, "/version") or {}
            perms = get(c, "/access/permissions") or {}
            root = perms.get("/") or {}
            writes = sorted(p for p in root if p.endswith((".Allocate", ".Modify", ".PowerMgmt", ".Migrate", ".Config.Disk",
                                                         ".Snapshot", ".Backup", ".Console")) and root.get(p))
            return {"ok": True, "info": f"Proxmox VE {ver.get('version')}", "write_rights": writes}
        if t == "grafana":
            u = get(c, "/api/user") if not c.get("token", "").startswith("glsa_") else None
            h = get(c, "/api/health") or {}
            org = get(c, "/api/org") or {}
            role = (u or {}).get("orgRole") if u else ""
            return {"ok": True, "info": f"Grafana {h.get('version') or ''}, Organisation {org.get('name') or '?'}"
                    + (f", Rolle {role}" if role else ""), "write_rights": [role] if role in ("Editor", "Admin") else []}
        if t == "librenms":
            r = get(c, "/system") or {}
            sysinfo = (r.get("system") or [{}])[0] if isinstance(r.get("system"), list) else r.get("system") or {}
            return {"ok": True, "info": f"LibreNMS {sysinfo.get('local_ver') or ''}".strip(), "write_rights": []}
        if t == "forgejo":
            v = get(c, "/version") or {}
            u = get(c, "/user") or {}
            return {"ok": True, "info": f"Forgejo {v.get('version')}, Benutzer {u.get('login')}",
                    "write_rights": ["Administrator"] if u.get("is_admin") else []}
    except (PermissionError, ValueError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "unbekannte Art"}


class Handler(BaseHTTPRequestHandler):
    server_version = "FormicaInfra"

    def log_message(self, *a):
        pass

    def send(self, code: int, body) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] == "/health":
            return self.send(200, {"ok": True, "connections": len(connections())})
        self.send(404, {"error": "not found"})

    def do_DELETE(self):
        self.send_response(204)
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if 0 < n < 2**20 else b""
        if path == "/test":  # Formica only (same key), with the connection in the body
            if not (MCP_KEY and hmac.compare_digest((self.headers.get("Authorization") or "")[7:].strip(), MCP_KEY)):
                return self.send(401, {"error": "key"})
            try:
                c = json.loads(raw or b"{}")
                return self.send(200, test_connection(c))
            except ValueError:
                return self.send(400, {"error": "JSON"})
        if path != "/mcp":
            return self.send(404, {"error": "not found"})
        user = mcp_user(self)
        if not user:
            return self.send(401, {"error": "Schlüssel, Benutzerkennung oder Freigabe fehlt"})
        try:
            msg = json.loads(raw or b"{}")
        except ValueError:
            return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON"}})
        out = [r for r in (mcp_rpc(user, m) for m in (msg if isinstance(msg, list) else [msg])) if r is not None]
        if not out:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        self.send(200, out if isinstance(msg, list) else out[0])


if __name__ == "__main__":
    log(f"Formica Infrastruktur {VERSION}: {len(connections())} Verbindung(en), Port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
