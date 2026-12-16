#!/usr/bin/env python3
"""Formica Hermes bridge: Open WebUI <-> Hermes Agent, one Hermes profile per user.

Open WebUI sends each chat request with a signed user token (FORWARD_USER_INFO_HEADER_JWT).
The bridge checks it, finds the user's Hermes profile (creates it on first use: own memory,
skills, sessions and key) and passes the request on to the Hermes gateway at
/p/<profile>/v1/... (Hermes serves every profile from one gateway, "multiplexing").

Modes (environment HB_MODE):
  deploy   Hermes runs next to it (Formica): the bridge creates and configures profiles
           in the shared data volume (HERMES_HOME).
  connect  an existing Hermes: profiles are not created here; users are mapped by e-mail
           to a profile and its key (HB_MAPPING) or share the default profile.

Commands:
  bridge.py            serve (port HB_PORT, default 8650)
  bridge.py --init     (deploy, as root, before Hermes starts) write the gateway's API
                       server settings, the model from Formica and the profile policies
  bridge.py --list     the user -> profile list as JSON

Only the standard library is needed; ruamel.yaml (in the Hermes image) keeps the
comments of config.yaml when the bridge edits it.
"""

import base64
import hashlib
import hmac
import http.client
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import importlib.util

# Hermes' own DocuWare/Microsoft 365 connections (connectors.py next to this file; python -I does not put
# the script's folder on sys.path)
_spec = importlib.util.spec_from_file_location("connectors", Path(__file__).with_name("connectors.py"))
conn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(conn)

ENV = os.environ.get
HOME = Path(ENV("HERMES_HOME") or "/opt/data")
STATE = HOME / "formica"
USERS = STATE / "users.json"
HERMES_BIN = ENV("HB_HERMES_BIN") or "/opt/hermes/.venv/bin/hermes"
HERMES_UID = int(ENV("HB_UID") or 10000)
MODE = ENV("HB_MODE") or "deploy"
PER_USER = (ENV("HB_USERS") or "per_user") == "per_user"
KEY = ENV("HB_KEY") or ""
JWT_SECRET = ENV("HB_JWT_SECRET") or ""
MODEL_NAME = ENV("HB_MODEL_NAME") or "Hermes"
HERMES_URL = (ENV("HB_HERMES_URL") or "http://hermes:8642").rstrip("/")
HERMES_KEY = ENV("HB_HERMES_KEY") or ""
TERMINAL = ENV("HB_TERMINAL") or "admins"  # admins | all | none
# container: shell, code and file tools of each profile run in its own work container (Hermes' terminal
# backend docker, in Formica's own Docker daemon); the profile's workspace is mounted at /workspace
SANDBOX = ENV("HB_SANDBOX") == "container"
SANDBOX_IMAGE = ENV("HB_SANDBOX_IMAGE") or "nousresearch/hermes-sandbox:desktop"
SANDBOX_MEMORY = int(ENV("HB_SANDBOX_MEMORY") or 4096)   # MB
SANDBOX_CPUS = float(ENV("HB_SANDBOX_CPUS") or 2)
SANDBOX_NET = ENV("HB_SANDBOX_NET") or "all"            # all | packages (through the proxy) | none
EGRESS_PROXY = "http://hermes-egress:3128"
FALLBACK = ENV("HB_FALLBACK") or "deny"  # connect + per_user, unmapped users: deny | shared
LLM_URL = (ENV("HB_LLM_URL") or "").rstrip("/")
LLM_KEY = ENV("HB_LLM_KEY") or ""
LLM_MODEL = ENV("HB_LLM_MODEL") or ""
CONTEXT = ENV("HB_CONTEXT") or ""
SEARXNG = ENV("HB_SEARXNG") or ""
HINDSIGHT_URL = (ENV("HB_HINDSIGHT_URL") or "").rstrip("/")  # long-term memory (Hindsight), empty = off
HINDSIGHT_KEY = ENV("HB_HINDSIGHT_KEY") or ""
IMAGE_URL = (ENV("HB_IMAGE_URL") or "").rstrip("/")  # Formica's image source (OpenAI images API)
IMAGE_KEY = ENV("HB_IMAGE_KEY") or ""
IMAGE_MODEL = ENV("HB_IMAGE_MODEL") or ""
IMAGES = ENV("HB_IMAGES") or "formica"  # formica: Formica sets Hermes' image tool | own: left alone
IMAGE_KEY_ENV = "FORMICA_IMAGE_KEY"
BANK_TEMPLATE = "hermes-{profile}"  # one Hindsight bank per Hermes profile, so per user
# tools that reach the container's file system: profiles do not sandbox them
RISKY_TOOLSETS = ["terminal", "code_execution", "file"]
RESERVED = {"hermes", "default", "test", "tmp", "root", "sudo"}
LOCK = threading.Lock()
_alias_cache: dict = {}
# Files Hermes makes (images, documents) reach the chat as a MEDIA:<path> tag. The bridge turns the tag into a
# link under this prefix; Caddy passes /formica-hermes/* of the Open WebUI site to the bridge.
MEDIA_PREFIX = (ENV("HB_MEDIA_PREFIX") or "/formica-hermes").rstrip("/")
PREVIEW_URL = (ENV("HB_PREVIEW_URL") or "").rstrip("/")  # Gotenberg (LibreOffice), office files -> PDF
OFFICE_EXT = {".docx", ".doc", ".odt", ".rtf", ".xlsx", ".xls", ".ods", ".csv", ".pptx", ".ppt", ".odp"}
HTML_EXT = {".html", ".htm"}
MEDIA_MAX = 200 * 1024 * 1024
# Hermes' own hint for API clients says: plain text, images only up to 5 MB, other files as a bare path.
# Behind Formica the client is Open WebUI and the bridge delivers any file, so this replaces that hint.
DELIVERY_HINT = (
    "Rendering note from the chat front end (Open WebUI via Formica): Markdown IS rendered here (headings, "
    "lists, tables, code blocks are fine). Every file you create for the user (documents, spreadsheets, "
    "images, diagrams, archives, any type and size) is delivered by writing MEDIA:/absolute/path/to/file on its "
    "own line in your final answer: images appear inline, all other files as a download link. Do this for each "
    "deliverable instead of only naming its path, and mention it once, not in code blocks."
    + (" Your shell, code and file tools run in your own work container: save every deliverable under "
       "/workspace (e.g. MEDIA:/workspace/report.xlsx). Files elsewhere, such as /tmp, cannot be delivered; copy "
       "them to /workspace first." if SANDBOX else "")
    + (" Office documents get a view link as PDF automatically. If the user wants a real PDF file, convert with: "
       f"curl -sf -F files=@IN.docx {PREVIEW_URL}/forms/libreoffice/convert -o OUT.pdf" if PREVIEW_URL else ""))
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}


def log(msg: str) -> None:
    print(f"[bridge] {msg}", flush=True)


# ---------------------------------------------------------------------------
# small file helpers
# ---------------------------------------------------------------------------

def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def env_set(path: Path, values: dict) -> None:
    """Sets (or with None removes) KEY=value lines in a .env file, keeps the rest."""
    lines = path.read_text().splitlines() if path.exists() else []
    out, seen = [], set()
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if k in values:
            seen.add(k)
            if values[k] is not None:
                out.append(f"{k}={values[k]}")
            continue
        out.append(line)
    out += [f"{k}={v}" for k, v in values.items() if k not in seen and v is not None]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n")
    os.chmod(path, 0o600)


def env_get(path: Path, key: str) -> str:
    try:
        for line in path.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def yaml_update(path: Path, changes: dict) -> None:
    """Sets dotted keys in a YAML file (``None`` removes). Uses ruamel.yaml round-trip
    (keeps comments) when available, else a plain JSON-compatible YAML dump."""
    try:
        from ruamel.yaml import YAML  # type: ignore

        y = YAML()
        y.preserve_quotes = True
        data = y.load(path.read_text()) if path.exists() and path.read_text().strip() else None
        if data is None:
            from ruamel.yaml.comments import CommentedMap  # type: ignore

            data = CommentedMap()
        for dotted, value in changes.items():
            node = data
            parts = dotted.split(".")
            for p in parts[:-1]:
                if p not in node or not isinstance(node[p], dict):
                    node[p] = type(data)()
                node = node[p]
            if value is None:
                node.pop(parts[-1], None)
            else:
                node[parts[-1]] = value
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            y.dump(data, f)
    except ImportError:
        data = {}
        if path.exists() and path.read_text().strip():
            try:
                data = json.loads(path.read_text())
            except ValueError:
                raise RuntimeError(f"{path}: YAML bearbeiten braucht ruamel.yaml (im Hermes-Image enthalten)")
        for dotted, value in changes.items():
            node = data
            parts = dotted.split(".")
            for p in parts[:-1]:
                node = node.setdefault(p, {})
            if value is None:
                node.pop(parts[-1], None)
            else:
                node[parts[-1]] = value
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))  # JSON is valid YAML


def chown_tree(path: Path) -> None:
    if os.geteuid() != 0:
        return
    for root, dirs, files in os.walk(path):
        for n in [root] + [os.path.join(root, x) for x in dirs + files]:
            try:
                os.lchown(n, HERMES_UID, HERMES_UID)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# profiles (deploy mode)
# ---------------------------------------------------------------------------

def model_block() -> dict:
    if not (LLM_URL and LLM_MODEL):
        return {}
    out = {"model.provider": "custom", "model.base_url": LLM_URL, "model.default": LLM_MODEL,
           "model.api_key": LLM_KEY or "none"}
    if CONTEXT.isdigit():
        out["model.context_length"] = int(CONTEXT)
    return out


def image_setup(pdir: Path) -> None:
    """Hermes' image tool on Formica's image source: OpenAI provider with its base URL (MyrmidLM, the local
    image service or an external API). Without one, Formica's earlier setting is removed again; settings
    the admin made in Hermes himself stay untouched."""
    mark = pdir / ".formica-images"
    if IMAGES == "formica" and IMAGE_URL:
        yaml_update(pdir / "config.yaml", {"image_gen.provider": "openai", "image_gen.openai.base_url": IMAGE_URL,
                                           "image_gen.openai.model": IMAGE_MODEL or None,
                                           "image_gen.openai.key_env": IMAGE_KEY_ENV})
        env_set(pdir / ".env", {IMAGE_KEY_ENV: IMAGE_KEY or "none"})
        mark.write_text(IMAGE_URL + "\n")
    elif mark.exists():
        yaml_update(pdir / "config.yaml", {"image_gen.provider": None, "image_gen.openai": None})
        env_set(pdir / ".env", {IMAGE_KEY_ENV: None})
        mark.unlink()


SANDBOX_KEYS = ("terminal.backend", "terminal.docker_image", "terminal.docker_volumes", "terminal.docker_extra_args",
                "terminal.docker_env", "terminal.docker_network", "terminal.container_cpu",
                "terminal.container_memory", "terminal.container_persistent")


def sandbox_block(ws: Path) -> dict:
    """Hermes' docker backend for one profile: its own container (Hermes keys it by profile), only its
    workspace mounted. The daemon's containers share its network (DNS of the compose network works only
    there); with the restricted network that is Hermes' internal one, so the only way out is the proxy."""
    if not SANDBOX:
        return {k: None for k in SANDBOX_KEYS}
    env = {"PYTHONUNBUFFERED": "1"}
    if SANDBOX_NET == "packages":
        # Hermes hands these values to its docker client too (to forward them into the container): the
        # client itself then honours HTTPS_PROXY for the daemon, so the daemon must be excluded here
        no = "localhost,127.0.0.1,hermes-sandbox,docpreview"  # docpreview: PDF conversion for the user
        env.update({"HTTP_PROXY": EGRESS_PROXY, "HTTPS_PROXY": EGRESS_PROXY, "http_proxy": EGRESS_PROXY,
                    "https_proxy": EGRESS_PROXY, "NO_PROXY": no, "no_proxy": no})
    return {"terminal.backend": "docker", "terminal.docker_image": SANDBOX_IMAGE,
            "terminal.docker_volumes": [f"{ws}:/workspace"],
            "terminal.docker_extra_args": [] if SANDBOX_NET == "none" else ["--network=host"],
            "terminal.docker_network": SANDBOX_NET != "none", "terminal.docker_env": env,
            "terminal.container_cpu": SANDBOX_CPUS, "terminal.container_memory": SANDBOX_MEMORY,
            "terminal.container_persistent": True}


def policy_block(profile_dir: Path, role: str) -> dict:
    full = TERMINAL == "all" or (TERMINAL == "admins" and role == "admin")
    ws = profile_dir / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    # home_mode profile: git/ssh/CLI logins of tool calls live in the profile, not in a shared HOME
    profile = profile_dir.name if profile_dir.parent.name == "profiles" and PER_USER and MODE == "deploy" else None
    return {"agent.disabled_toolsets": None if full else list(RISKY_TOOLSETS),
            "terminal.cwd": "/workspace" if SANDBOX else str(ws),
            "terminal.home_mode": "profile", **sandbox_block(ws), **conn.mcp_block(profile)}


def own_memory_bank(pdir: Path, name: str) -> None:
    """A cloned Hindsight config still points at the source's memory bank (Hermes docs,
    profiles): give the user's profile its own bank, so memories never mix."""
    for f in [pdir / "hindsight" / "config.json", pdir / "hindsight.json"]:
        if f.exists():
            try:
                d = json.loads(f.read_text())
            except ValueError:
                continue
            d["bank_id"] = name
            if "profile" in d:
                d["profile"] = name
            f.write_text(json.dumps(d, indent=2))
            log(f"{name}: eigene Hindsight-Bank")


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:40] or "user"


def new_profile_name(email: str, uid: str, taken: set) -> str:
    base = "u-" + slug(email.split("@")[0] if email else uid)
    name = base
    if name in taken or name in RESERVED or (HOME / "profiles" / name).exists():
        name = f"{base}-{hashlib.sha1(uid.encode()).hexdigest()[:6]}"
    return name[:64]


def create_profile(name: str, role: str) -> str:
    """Creates a Hermes profile from the default profile (model, SOUL, skills), with an
    empty memory, its own API key and the tool policy for the user's role."""
    pdir = HOME / "profiles" / name
    ok = False
    if Path(HERMES_BIN).exists() and not pdir.exists():
        try:
            r = subprocess.run([HERMES_BIN, "profile", "create", name, "--clone"], capture_output=True,
                               text=True, timeout=180, env={**os.environ, "HERMES_HOME": str(HOME)})
            ok = r.returncode == 0 and pdir.is_dir()
            if not ok:
                log(f"hermes profile create {name}: Code {r.returncode}: {(r.stderr or r.stdout)[-300:]}")
        except (OSError, subprocess.SubprocessError) as e:
            log(f"hermes profile create {name}: {e}")
    if not ok:  # by hand: what --clone copies, without channels
        pdir.mkdir(parents=True, exist_ok=True)
        for f in ("config.yaml", "SOUL.md"):
            if (HOME / f).exists() and not (pdir / f).exists():
                shutil.copy2(HOME / f, pdir / f)
        for d in ("hindsight", "plugins"):
            if (HOME / d).is_dir() and not (pdir / d).exists():
                shutil.copytree(HOME / d, pdir / d, symlinks=True)
        if (HOME / "skills").is_dir() and not (pdir / "skills").exists():
            shutil.copytree(HOME / "skills", pdir / "skills", symlinks=True)
        if (HOME / ".env").exists() and not (pdir / ".env").exists():
            drop = re.compile(r"^(API_SERVER_|TELEGRAM_|DISCORD_|SLACK_|WHATSAPP_|SIGNAL_|MATRIX_|WEBHOOK_|"
                              r"MSGRAPH_|WECOM_|EMAIL_|SMS_|MATTERMOST_|HOMEASSISTANT_TOKEN|GATEWAY_)")
            keep = [ln for ln in (HOME / ".env").read_text().splitlines() if not drop.match(ln)]
            (pdir / ".env").write_text("\n".join(keep) + "\n")
        if not (pdir / "SOUL.md").exists():
            (pdir / "SOUL.md").write_text("")
        yaml_update(pdir / "config.yaml", {"gateway.multiplex_profiles": None, "platforms": None})
    # own, empty memory (a clone copies the default profile's MEMORY.md / USER.md)
    for f in ("MEMORY.md", "USER.md"):
        try:
            (pdir / "memories" / f).unlink()
        except OSError:
            pass
    own_memory_bank(pdir, name)
    if HINDSIGHT_URL:
        hindsight_profile(pdir)
    key = secrets.token_hex(24)
    env_set(pdir / ".env", {"API_SERVER_KEY": key})
    yaml_update(pdir / "config.yaml", {**model_block(), **policy_block(pdir, role)})
    image_setup(pdir)
    return key


def wait_served(name: str, key: str, timeout: int = 90) -> bool:
    """The gateway serves a new profile at /p/<name>/ once it has seen its directory."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            st, body = hermes_get(f"/p/{name}/v1/models", key)
            if st == 200:
                return True
        except OSError:
            pass
        time.sleep(2)
    return False


def profile_of_uid(uid: str) -> str | None:
    rec = read_json(USERS, {}).get(uid)
    return rec["profile"] if rec and (HOME / "profiles" / rec["profile"]).is_dir() else None


def profile_for(user: dict) -> tuple[str, str]:
    """(path prefix, key) of the user's Hermes profile; '' prefix = default profile."""
    if not PER_USER:
        return "", HERMES_KEY
    email = (user.get("email") or "").strip().lower()
    if MODE == "connect":
        mapping = json.loads(ENV("HB_MAPPING") or "{}")
        m = mapping.get(email)
        if m:
            return f"/p/{m['profile']}", m.get("key") or HERMES_KEY
        if FALLBACK == "shared":
            return "", HERMES_KEY
        raise PermissionError(f"Für {email or 'diesen Benutzer'} ist in Formica kein Hermes-Profil zugeordnet.")
    uid = user["id"]
    role = user.get("role") or "user"
    with LOCK:
        users = read_json(USERS, {})
        rec = users.get(uid)
        if rec and (HOME / "profiles" / rec["profile"]).is_dir():
            if rec.get("role") != role:  # role changed in Open WebUI: tool policy follows
                pdir = HOME / "profiles" / rec["profile"]
                yaml_update(pdir / "config.yaml", policy_block(pdir, role))
                rec["role"] = role
                write_json(USERS, users)
            if rec.get("email") != email or rec.get("name") != user.get("name"):
                rec.update(email=email, name=user.get("name") or "")
                write_json(USERS, users)
            return f"/p/{rec['profile']}", rec["key"]
        name = new_profile_name(email, uid, {r["profile"] for r in users.values()})
        log(f"neues Profil {name} für {email or uid} ({role})")
        key = create_profile(name, role)
        users[uid] = {"profile": name, "key": key, "email": email, "name": user.get("name") or "",
                      "role": role, "created": int(time.time())}
        write_json(USERS, users)
    if not wait_served(name, key):
        raise TimeoutError(f"Hermes bedient das neue Profil {name} noch nicht. Bitte gleich noch einmal senden.")
    return f"/p/{name}", key


# ---------------------------------------------------------------------------
# identity: the signed token from Open WebUI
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
            raise ValueError("signature")
        claims = json.loads(b64url(body))
        if int(claims.get("exp") or 0) < time.time() - 30:
            raise ValueError("expired")
        return {"id": str(claims["sub"]), "email": claims.get("email") or "", "name": claims.get("name") or "",
                "role": claims.get("role") or "user"}
    except (ValueError, KeyError, TypeError) as e:
        raise PermissionError(f"Benutzerkennung von Open WebUI ungültig ({e})")


def user_of(h) -> dict:
    tok = h.headers.get("X-OpenWebUI-User-Jwt")
    if JWT_SECRET:
        if not tok:
            raise PermissionError("Open WebUI schickt keine Benutzerkennung (ENABLE_FORWARD_USER_INFO_HEADERS).")
        return verify_jwt(tok)
    uid = h.headers.get("X-OpenWebUI-User-Id")
    if not uid:
        raise PermissionError("Open WebUI schickt keine Benutzerkennung (ENABLE_FORWARD_USER_INFO_HEADERS).")
    return {"id": uid, "email": h.headers.get("X-OpenWebUI-User-Email") or "",
            "name": urllib.parse.unquote(h.headers.get("X-OpenWebUI-User-Name") or ""),
            "role": h.headers.get("X-OpenWebUI-User-Role") or "user"}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def hermes_get(path: str, key: str) -> tuple[int, bytes]:
    u = urllib.parse.urlsplit(HERMES_URL)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=15)
    try:
        conn.request("GET", u.path.rstrip("/") + path, headers={"Authorization": f"Bearer {key}"})
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def alias(prefix: str, key: str) -> str:
    """The model name the profile's API server advertises (it must be sent back as is)."""
    if prefix in _alias_cache:
        return _alias_cache[prefix]
    try:
        st, body = hermes_get(prefix + "/v1/models", key)
        if st == 200:
            data = json.loads(body).get("data") or []
            if data:
                _alias_cache[prefix] = data[0]["id"]
                return data[0]["id"]
    except (OSError, ValueError, KeyError):
        pass
    return "hermes-agent"


def has_text(content) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(p, dict) and ((p.get("type") in ("text", "input_text") and str(p.get("text") or "").strip())
                                            or p.get("type") in ("image_url", "input_image")) for p in content)
    return False


def shape(msgs: list) -> str:
    """Roles and content kinds of a request, without the content (for the log)."""
    out = []
    for m in msgs if isinstance(msgs, list) else []:
        c = m.get("content") if isinstance(m, dict) else None
        kind = (f"text{len(c)}" if isinstance(c, str) else
                "parts[" + ",".join(str(p.get("type")) for p in c if isinstance(p, dict)) + "]" if isinstance(c, list)
                else type(c).__name__)
        out.append(f"{m.get('role') if isinstance(m, dict) else '?'}:{kind}")
    return " ".join(out)


def tidy_messages(msgs: list) -> list:
    """Hermes takes the LAST message as the new user turn and only knows system/user/assistant. Open WebUI
    can send a 'developer' system message, tool results, or an empty assistant placeholder at the end."""
    out = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "developer":
            m = {**m, "role": "system"}
        elif role not in ("system", "user", "assistant"):
            continue
        out.append(m)
    while out and out[-1].get("role") != "system" and not (out[-1].get("role") == "user" and has_text(out[-1].get("content"))):
        if out[-1].get("role") == "user":  # an empty user turn: nothing to answer, leave it to Hermes
            break
        out.pop()
    return out


def is_task(body: dict) -> bool:
    """Open WebUI's side tasks (title, tags, follow-ups, queries) start with '### Task:'.
    They go to the plain model, so they neither wait for the agent nor fill its memory."""
    msgs = body.get("messages") or []
    last = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    if not last:
        return False
    c = last.get("content")
    if isinstance(c, list):
        c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
    return isinstance(c, str) and c.lstrip().startswith("### Task:")


# ---------------------------------------------------------------------------
# files: MEDIA:<path> tags become links the browser can open
# ---------------------------------------------------------------------------
# Hermes resolves the tags only in non-streamed answers, and then only images up to 5 MB, inlined as base64.
# Open WebUI streams, so the tag arrives as text. The bridge rewrites it: images as a picture in the chat,
# other files as a download link. The link carries the path and an HMAC over it (no state, no guessing); the
# bridge serves only files inside the profile the answer came from, never secrets.

MEDIA_RE = re.compile(r"""MEDIA:\s*([`"']?)(/[^\s`"'<>)\]]+)\1""", re.IGNORECASE)
SECRET_NAMES = {"auth.json", "users.json", "config.yaml", "config.json", ".netrc", "id_rsa", "id_ed25519"}


def media_roots(prefix: str) -> list[Path]:
    if prefix.startswith("/p/"):
        return [HOME / "profiles" / prefix[3:]]
    return [HOME]  # one shared profile: the default one (not the others, not Formica's state; see media_ok)


def media_ok(path: Path, prefix: str) -> bool:
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not real.is_file() or real.stat().st_size > MEDIA_MAX:
        return False
    name = real.name.lower()
    if name in SECRET_NAMES or name.startswith(".env") or real.suffix.lower() in (".key", ".pem", ".p12", ".pfx"):
        return False
    for root in media_roots(prefix):
        root = root.resolve()
        if real == root or root not in real.parents:
            continue
        rel = real.relative_to(root).parts
        if not prefix and rel and rel[0] in ("profiles", "formica"):
            continue
        return True
    return False


def media_sign(real: str) -> str:
    p = base64.urlsafe_b64encode(real.encode()).rstrip(b"=").decode()
    mac = base64.urlsafe_b64encode(hmac.new(KEY.encode(), real.encode(), hashlib.sha256).digest()[:18]).decode()
    return f"{p}.{mac}"


def media_unsign(tok: str) -> str:
    p, _, mac = tok.partition(".")
    try:
        real = base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return ""
    want = base64.urlsafe_b64encode(hmac.new(KEY.encode(), real.encode(), hashlib.sha256).digest()[:18]).decode()
    return real if KEY and hmac.compare_digest(mac.encode(), want.encode()) else ""


def sandbox_path(raw: str, prefix: str) -> str:
    """A path inside the profile's work container (/workspace/...) -> the same file in Hermes' data."""
    if SANDBOX and (raw == "/workspace" or raw.startswith("/workspace/")):
        root = HOME / "profiles" / prefix[3:] if prefix.startswith("/p/") else HOME
        return str(root / "workspace") + raw[len("/workspace"):]
    return raw


def media_link(raw: str, prefix: str, quiet: bool = False) -> str | None:
    path = Path(sandbox_path(raw.rstrip(".,;:!?"), prefix))
    if quiet and not path.is_file():
        return None  # a folder or a path that is only mentioned: stays text
    if not media_ok(path, prefix):
        if not quiet:
            log(f"Datei nicht freigegeben (fehlt, zu groß, gesperrt oder außerhalb des Profils {prefix or 'Standard'}): {path}")
        return None
    log(f"Datei im Chat: {path}")
    real = str(path.resolve())
    name = path.name
    url = f"{MEDIA_PREFIX}/media/{media_sign(real)}/{urllib.parse.quote(name)}"
    label = name.replace("[", "(").replace("]", ")")
    ext = path.suffix.lower()
    if ext in IMAGE_EXT:
        return f"\n\n![{label}]({url})\n\n"
    if ext in HTML_EXT or (ext in OFFICE_EXT and PREVIEW_URL):
        return f"[{label}]({url}) ([ansehen]({url}?view=1))"
    return f"[{label}]({url})"


# Hermes often just names the path of a file it made (its own hint for API clients tells it to). A bare
# path inside Hermes' data that the user may have becomes a link as well.
PATH_RE = re.compile(r"""`?(%s/[^\s`"'<>()\[\]]+)`?""" % re.escape(str(HOME)))


def missing(raw: str, orig: str) -> str:
    """A file Hermes names but the user cannot get: a clear note instead of a dead MEDIA line."""
    name = Path(raw.rstrip(".,;:!?")).name
    if SANDBOX and not raw.startswith("/workspace"):
        return (f"\n\n*(Datei „{name}“ liegt außerhalb des Arbeitsordners und kann nicht übergeben werden. "
                "Schreiben Sie: „Kopiere sie nach /workspace und gib sie mir als Download.“)*\n\n")
    return f"\n\n*(Datei „{name}“ nicht gefunden oder nicht freigegeben.)*\n\n"


def rewrite_media(text: str, prefix: str) -> str:
    if "media:" in text.lower():
        text = MEDIA_RE.sub(lambda m: media_link(m.group(2), prefix) or missing(m.group(2), m.group(0)), text)
    if str(HOME) + "/" in text:
        text = PATH_RE.sub(lambda m: (media_link(m.group(1), prefix, quiet=True) or m.group(0)).strip(), text)
    return text


def media_hold(text: str) -> int:
    """Where a MEDIA tag may still be arriving (index to hold back from), else len(text)."""
    low = text.lower()
    i = low.rfind("media:")
    if i >= 0 and not re.search(r"\s", text[i + 6:].lstrip(" `\"'")) and \
            (len(text[i + 6:].strip(" `\"'")) == 0 or text[i + 6:].lstrip(" `\"'").startswith("/")):
        return i
    home = str(HOME) + "/"
    j = max(text.rfind(" "), text.rfind("\n"), text.rfind("\t")) + 1
    tail = text[j:].lstrip("`")
    if tail.startswith("/") and (tail.startswith(home) or home.startswith(tail)):
        return j  # a path of Hermes' data may still be arriving
    for n in range(5, 0, -1):  # "M", "ME", ... "MEDIA" at the very end
        if low.endswith("media:"[:n]):
            return len(text) - n
    return len(text)


class SSERewriter:
    """Rewrites the content deltas of an OpenAI chat stream (events separated by a blank line), holding back
    a tag that is split over chunks until it is complete."""

    def __init__(self, prefix: str):
        self.prefix = prefix
        self.buf = b""
        self.pending = ""
        self.template = None

    def _flush_event(self) -> bytes:
        if not self.pending:
            return b""
        out = rewrite_media(self.pending, self.prefix)
        self.pending = ""
        t = dict(self.template or {"object": "chat.completion.chunk"})
        t["choices"] = [{"index": 0, "delta": {"content": out}, "finish_reason": None}]
        return b"data: " + json.dumps(t, ensure_ascii=False).encode() + b"\n\n"

    def _event(self, ev: bytes) -> bytes:
        lines = ev.split(b"\n")
        data = [ln for ln in lines if ln.startswith(b"data:")]
        if len(data) != 1:
            return ev + b"\n\n"
        payload = data[0][5:].strip()
        if payload == b"[DONE]":
            return self._flush_event() + ev + b"\n\n"
        try:
            obj = json.loads(payload)
            choice = (obj.get("choices") or [None])[0]
        except (ValueError, AttributeError, IndexError):
            return ev + b"\n\n"
        if not isinstance(choice, dict):
            return ev + b"\n\n"
        self.template = {k: v for k, v in obj.items() if k not in ("choices", "usage")}
        delta = choice.get("delta") or {}
        content = delta.get("content")
        if isinstance(content, str):
            text = self.pending + content
            cut = media_hold(text)
            self.pending = text[cut:]
            delta["content"] = rewrite_media(text[:cut], self.prefix)
        head = self._flush_event() if choice.get("finish_reason") else b""
        if isinstance(content, str) and not delta["content"] and len(delta) == 1 and not choice.get("finish_reason"):
            return b""  # everything held back for now
        new = b"data: " + json.dumps(obj, ensure_ascii=False).encode()
        return head + b"\n".join(new if ln.startswith(b"data:") else ln for ln in lines) + b"\n\n"

    def feed(self, chunk: bytes) -> bytes:
        self.buf += chunk.replace(b"\r\n", b"\n")
        out = []
        while b"\n\n" in self.buf:
            ev, self.buf = self.buf.split(b"\n\n", 1)
            out.append(self._event(ev) if ev.strip() else b"")
        return b"".join(out)

    def close(self) -> bytes:
        tail = self._event(self.buf.rstrip(b"\n")) if self.buf.strip() else b""
        self.buf = b""
        return self._flush_event() + tail


PREVIEW_DIR = HOME / "formica" / "preview"


def office_pdf(src: Path) -> Path:
    """The file as PDF from Gotenberg, cached per content version (path, size, time) for a week."""
    st = src.stat()
    key = hashlib.sha256(f"{src}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:24]
    out = PREVIEW_DIR / key / (src.stem + ".pdf")
    if out.exists():
        return out
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in PREVIEW_DIR.glob("*/*.pdf"):  # keep the cache small
        if now - old.stat().st_mtime > 7 * 86400:
            shutil.rmtree(old.parent, ignore_errors=True)
    boundary = "formica" + secrets.token_hex(12)
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
            f"filename=\"{urllib.parse.quote(src.name)}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    data = head + src.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(PREVIEW_URL + "/forms/libreoffice/convert", data=data, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=150) as r:
            pdf = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Gotenberg {e.code}: {e.read()[:200].decode('utf-8', 'replace')}") from None
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"Dokumentvorschau nicht erreichbar ({e})") from None
    if not pdf.startswith(b"%PDF"):
        raise RuntimeError("Gotenberg lieferte kein PDF")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part")
    tmp.write_bytes(pdf)
    tmp.replace(out)
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "formica-hermes-bridge"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code: int, obj: dict) -> None:
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _err(self, code: int, msg: str) -> None:
        self._json(code, {"error": {"message": msg, "type": "hermes_bridge"}})

    def _auth(self) -> bool:
        got = (self.headers.get("Authorization") or "")[7:].strip()
        return bool(KEY) and hmac.compare_digest(got.encode(), KEY.encode())

    def _raw(self, code: int, headers: dict, body: bytes) -> None:
        self.send_response(code)
        if body:
            self.send_header("Content-Type", "text/html; charset=utf-8")
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _oauth(self, path: str) -> None:
        parts = path.split("/")  # /oauth/<service>/<start|callback>
        if len(parts) != 4 or parts[2] not in conn.SERVICES:
            return self._err(404, "not found")
        cookie = self.headers.get("Cookie") or ""
        if parts[3] == "start":
            return self._raw(*conn.start(parts[2], cookie, profile_of_uid))
        if parts[3] == "callback":
            q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
            return self._raw(*conn.callback(parts[2], q, cookie))
        return self._err(404, "not found")

    def do_DELETE(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path.startswith("/mcp/"):
            return conn.handle_mcp(self, path[5:], "DELETE")
        self._err(404, "not found")

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/health":
            return self._json(200, {"ok": True})
        if path.startswith("/oauth/"):
            return self._oauth(path)
        if path.startswith("/mcp/"):
            return conn.handle_mcp(self, path[5:], "GET")
        if path.startswith("/media/"):
            return self._media(path, view="view=1" in self.path.partition("?")[2].split("&"))
        if not self._auth():
            return self._err(401, "invalid api key")
        if path in ("/v1/models", "/models"):
            return self._json(200, {"object": "list", "data": [
                {"id": MODEL_NAME, "object": "model", "created": 0, "owned_by": "hermes"}]})
        self._err(404, "not found")

    def _media(self, path: str, view: bool = False) -> None:
        parts = path.split("/")
        real = media_unsign(parts[2]) if len(parts) >= 3 else ""
        if not real or not Path(real).is_file():
            log(f"Abruf abgelehnt: {'Signatur ungültig' if not real else 'Datei fehlt: ' + real}")
            return self._err(404, "Datei nicht (mehr) vorhanden")
        p = Path(real)
        ext = p.suffix.lower()
        name = p.name
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        inline = ctype.startswith("image/") or ctype in ("application/pdf", "text/plain")
        csp = "default-src 'none'; style-src 'unsafe-inline'" if ctype == "image/svg+xml" else ""
        if view and ext in OFFICE_EXT and PREVIEW_URL:
            try:
                p = office_pdf(p)
            except Exception as e:  # noqa: BLE001 - shown in the browser tab
                log(f"Vorschau {name}: {e}")
                return self._err(502, f"Vorschau nicht möglich: {e}")
            ctype, inline, name = "application/pdf", True, p.name
        elif view and ext in HTML_EXT:
            # a page Hermes wrote, shown on Open WebUI's host: as an opaque origin (no access to its
            # cookies or storage), without network calls back, without forms or navigating the tab
            ctype, inline = "text/html; charset=utf-8", True
            csp = ("sandbox allow-scripts allow-modals; default-src * data: blob: 'unsafe-inline' 'unsafe-eval'; "
                   "connect-src 'none'; form-action 'none'")
        size = p.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", ("inline" if inline else "attachment")
                         + "; filename*=UTF-8''" + urllib.parse.quote(name))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        if csp:
            self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        try:
            with p.open("rb") as f:
                shutil.copyfileobj(f, self.wfile, 65536)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path.startswith("/mcp/"):  # Hermes profiles, with their own key
            return conn.handle_mcp(self, path[5:], "POST")
        if not self._auth():
            return self._err(401, "invalid api key")
        if path not in ("/v1/chat/completions", "/chat/completions"):
            return self._err(404, "not found")
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._err(400, "invalid JSON")
        if is_task(body) and LLM_URL and LLM_MODEL:
            return self._forward(LLM_URL + "/chat/completions", LLM_KEY or "none", {**body, "model": LLM_MODEL})
        try:
            user = user_of(self)
            prefix, key = profile_for(user)
        except PermissionError as e:
            return self._err(403, str(e))
        except TimeoutError as e:
            return self._err(503, str(e))
        except Exception as e:  # noqa: BLE001 - shown in the chat
            log(f"Profil: {e}")
            return self._err(500, f"Hermes-Profil konnte nicht angelegt werden: {e}")
        body["model"] = alias(prefix, key)
        # Hermes brings its own tools; Open WebUI's (web search, memory, skills ...) would only confuse it
        for k in ("tools", "tool_choice", "parallel_tool_calls"):
            body.pop(k, None)
        if isinstance(body.get("messages"), list):
            body["messages"] = tidy_messages(body["messages"])
        if MODE == "deploy" and isinstance(body.get("messages"), list):
            body["messages"] = [{"role": "system", "content": DELIVERY_HINT}] + body["messages"]
        self._forward(HERMES_URL + prefix + "/v1/chat/completions", key, body, media=prefix)

    def _forward(self, url: str, key: str, body: dict, media: str | None = None) -> None:
        u = urllib.parse.urlsplit(url)
        conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=1800)
        try:
            try:
                conn.request("POST", u.path, body=json.dumps(body).encode(),
                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                      "Accept": self.headers.get("Accept") or "*/*"})
                r = conn.getresponse()
            except OSError as e:
                return self._err(502, f"Hermes nicht erreichbar ({u.hostname}): {e}")
            ctype = r.getheader("Content-Type") or ""
            if r.status == 400:
                raw = r.read()
                log(f"Hermes lehnt die Anfrage ab ({raw[:200].decode('utf-8', 'replace')}); "
                    f"Nachrichten: {shape(body.get('messages'))}")
                self.send_response(400)
                self.send_header("Content-Type", ctype or "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            # files Hermes made: only where the bridge can read them (deployed here, same volume)
            local = media is not None and MODE == "deploy" and r.status == 200
            if local and "json" in ctype:
                raw = r.read()
                try:
                    obj = json.loads(raw)
                    for ch in obj.get("choices") or []:
                        msg = ch.get("message") or {}
                        if isinstance(msg.get("content"), str):
                            msg["content"] = rewrite_media(msg["content"], media)
                    raw = json.dumps(obj, ensure_ascii=False).encode()
                except (ValueError, AttributeError):
                    pass
                self.send_response(r.status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            sse = SSERewriter(media) if local and "event-stream" in ctype else None
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() in ("content-type", "cache-control", "x-hermes-session-id"):
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def put(data: bytes) -> None:
                if data:
                    self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    self.wfile.flush()
            try:
                while True:
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    put(sse.feed(chunk) if sse else chunk)
                if sse:
                    put(sse.close())
                self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# init and list
# ---------------------------------------------------------------------------

def hindsight_profile(pdir: Path) -> None:
    """Hindsight as the profile's memory provider: the server from Formica, a bank per profile."""
    env_set(pdir / ".env", {"HINDSIGHT_API_URL": HINDSIGHT_URL, "HINDSIGHT_API_KEY": HINDSIGHT_KEY or None})
    yaml_update(pdir / "config.yaml", {"memory.provider": "hindsight"})
    f = pdir / "hindsight" / "config.json"
    d = read_json(f, {})
    d.update({"mode": "local_external", "api_url": HINDSIGHT_URL, "bank_id_template": BANK_TEMPLATE})
    d.pop("api_key", None)  # the key lives in .env
    d.setdefault("bank_id", "hermes-" + (pdir.name if pdir != HOME else "default"))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d, indent=2))
    if pdir != HOME and (HOME / "plugins" / "hindsight").is_dir() and not (pdir / "plugins" / "hindsight").exists():
        shutil.copytree(HOME / "plugins" / "hindsight", pdir / "plugins" / "hindsight", symlinks=True)


def hindsight_off(pdir: Path) -> None:
    """Formica's Hindsight was switched off: drop it where Formica had set it."""
    if env_get(pdir / ".env", "HINDSIGHT_API_URL") == read_json(STATE / "hindsight.json", {}).get("url"):
        env_set(pdir / ".env", {"HINDSIGHT_API_URL": None, "HINDSIGHT_API_KEY": None})
        yaml_update(pdir / "config.yaml", {"memory.provider": None})


PYLIB = HOME / "formica-pylib"  # on Hermes' PYTHONPATH (Formica sets it): plugin packages that survive restarts
HINDSIGHT_PKGS = (("hindsight-client", (0, 10, 1), (2,)), ("hindsight-embed", (0, 10, 3), (2,)),
                  ("aiohttp-retry", (2, 8, 3), (3,)))


def _version(v: str) -> tuple | None:
    return tuple(int(x) for x in v.split(".")) if re.fullmatch(r"\d+(\.\d+)*", v) else None


def _pypi_wheel(name: str, low: tuple = (0,), high: tuple = (10 ** 6,)):
    """(version, file) of the newest pure-Python wheel of a package within [low, high)."""
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=30) as r:
        meta = json.loads(r.read())
    ok = sorted(((_version(v), v) for v in meta.get("releases", {}) if _version(v) and low <= _version(v) < high),
                reverse=True)
    return next(((v, f) for _, v in ok for f in meta["releases"][v]
                 if f.get("packagetype") == "bdist_wheel" and f["filename"].endswith("-none-any.whl")), None)


def _missing_in_hermes(dists: list[str]) -> list[str]:
    """Which distributions Hermes' own environment lacks (asked of Hermes' interpreter)."""
    py = Path(HERMES_BIN).with_name("python")
    if not py.exists() or not dists:
        return []
    code = ("import importlib.metadata as m, json, sys\nout=[]\nfor d in json.loads(sys.argv[1]):\n"
            "    try: m.version(d)\n    except m.PackageNotFoundError: out.append(d)\nprint(json.dumps(out))")
    r = subprocess.run([str(py), "-I", "-c", code, json.dumps(dists)], capture_output=True, text=True, timeout=60)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return []


def _requires(dist_info: Path) -> list[str]:
    out = []
    for ln in (dist_info / "METADATA").read_text(errors="replace").splitlines():
        if ln.startswith("Requires-Dist:") and "extra ==" not in ln:
            out.append(re.split(r"[\s;<>=!~\[(]", ln.split(":", 1)[1].strip(), maxsplit=1)[0])
    return out


def hindsight_deps() -> None:
    """The Hindsight plugin's own Python packages. Hermes would build them into /opt/data/installs at every
    start, which fails behind the restricted network; this step has free internet and puts pure-Python wheels
    into PYLIB (on Hermes' PYTHONPATH): the plugin packages and whatever of their dependencies Hermes'
    environment lacks, never a second copy of something Hermes ships."""
    import io
    import zipfile
    stamp = PYLIB / ".formica.json"
    want = {}
    try:
        for name, low, high in HINDSIGHT_PKGS:
            hit = _pypi_wheel(name, low, high)
            if not hit:
                log(f"Hindsight-Pakete: kein passendes Paket {name}")
                return
            want[name] = hit
    except (OSError, ValueError) as e:
        log(f"Hindsight-Pakete: PyPI nicht erreichbar ({e})")
        return
    if read_json(stamp, {}).get("top") == {n: v for n, (v, _) in want.items()}:
        return
    tmp = PYLIB.with_name(PYLIB.name + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    done = set()
    for _round in range(4):  # the packages, then missing dependencies (of dependencies)
        for name, (ver, f) in list(want.items()):
            if name in done:
                continue
            with urllib.request.urlopen(f["url"], timeout=120) as r:
                data = r.read()
            if hashlib.sha256(data).hexdigest() != f.get("digests", {}).get("sha256"):
                log(f"Hindsight-Pakete: Prüfsumme von {name} stimmt nicht")
                shutil.rmtree(tmp, ignore_errors=True)
                return
            zipfile.ZipFile(io.BytesIO(data)).extractall(tmp)
            done.add(name)
        reqs = sorted({r for d in tmp.glob("*.dist-info") for r in _requires(d)})
        here = {d.name.split("-")[0].lower().replace("_", "-") for d in tmp.glob("*.dist-info")}
        missing = [r for r in _missing_in_hermes(reqs) if r.lower().replace("_", "-") not in here]
        if not missing:
            break
        for r in missing:
            hit = _pypi_wheel(r)
            if not hit:
                log(f"Hindsight-Pakete: {r} fehlt Hermes und hat kein reines Python-Paket")
                continue
            want[r] = hit
    write_json(tmp / ".formica.json", {"top": {n: want[n][0] for n, _, _ in HINDSIGHT_PKGS},
                                       "all": {n: v for n, (v, _) in want.items()}})
    shutil.rmtree(PYLIB, ignore_errors=True)
    tmp.rename(PYLIB)
    chown_tree(PYLIB)
    log("Hindsight-Pakete bereit: " + ", ".join(f"{n} {v}" for n, (v, _) in want.items()))


def install_hindsight_plugin() -> None:
    """Hindsight is a plugin from the Hermes catalog; installed once into the data volume."""
    if (HOME / "plugins" / "hindsight").is_dir():
        return
    if not Path(HERMES_BIN).exists():
        log("Hindsight-Plugin: hermes nicht gefunden")
        return
    try:
        r = subprocess.run([HERMES_BIN, "plugins", "install", "hindsight", "--enable"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=900,
                           env={**os.environ, "HERMES_HOME": str(HOME), "HERMES_DOCKER_EXEC_AS_ROOT": "1"})
        log(f"Hindsight-Plugin installiert (Code {r.returncode}) {(r.stdout + r.stderr)[-300:].strip()}")
    except (OSError, subprocess.SubprocessError) as e:
        log(f"Hindsight-Plugin: {e}")


def init() -> None:
    """Before the gateway starts: API server on, the model from Formica, one gateway for
    all profiles; the same model and tool policy for every user profile."""
    HOME.mkdir(parents=True, exist_ok=True)
    env_set(HOME / ".env", {"API_SERVER_ENABLED": "true", "API_SERVER_HOST": "0.0.0.0", "API_SERVER_PORT": "8642",
                            "API_SERVER_KEY": HERMES_KEY, "SEARXNG_URL": SEARXNG or None})
    yaml_update(HOME / "config.yaml", {**model_block(), "gateway.multiplex_profiles": True})
    image_setup(HOME)
    if not PER_USER:  # one shared profile: the default one gets the work container
        (HOME / "workspace").mkdir(parents=True, exist_ok=True)
        yaml_update(HOME / "config.yaml", {"terminal.cwd": "/workspace" if SANDBOX else None,
                                           **sandbox_block(HOME / "workspace")})
    if conn.CONN and os.geteuid() == 0:  # the bridge's token store (own volume): only the bridge user
        conn.TOKENS.mkdir(parents=True, exist_ok=True)
        os.chown(conn.TOKENS, HERMES_UID, HERMES_UID)
        os.chmod(conn.TOKENS, 0o700)
    if SANDBOX:  # Hermes' temporary mounts (TMPDIR) must lie in the volume the work containers' daemon sees
        (HOME / "tmp").mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(HOME / "tmp", HERMES_UID, HERMES_UID)
    users = read_json(USERS, {})
    STATE.mkdir(parents=True, exist_ok=True)
    if HINDSIGHT_URL:
        install_hindsight_plugin()
        try:
            hindsight_deps()
        except Exception as e:  # noqa: BLE001 - memory then stays the built-in one
            log(f"Hindsight-Pakete: {e}")
        hindsight_profile(HOME)
    else:
        hindsight_off(HOME)
    for rec in users.values():
        pdir = HOME / "profiles" / rec["profile"]
        if pdir.is_dir():
            yaml_update(pdir / "config.yaml", {**model_block(), **policy_block(pdir, rec.get("role") or "user")})
            if SEARXNG:
                env_set(pdir / ".env", {"SEARXNG_URL": SEARXNG})
            hindsight_profile(pdir) if HINDSIGHT_URL else hindsight_off(pdir)
            image_setup(pdir)
    write_json(STATE / "hindsight.json", {"url": HINDSIGHT_URL})
    for p in [HOME / ".env", HOME / "config.yaml", STATE, HOME / "hindsight", HOME / "plugins", HOME / "installs"] \
            + [HOME / "profiles" / r["profile"] for r in users.values()]:
        if p.exists():
            chown_tree(p) if p.is_dir() else (os.lchown(p, HERMES_UID, HERMES_UID) if os.geteuid() == 0 else None)
    log(f"init: Bilder {IMAGE_URL + ' (' + (IMAGE_MODEL or '-') + ')' if IMAGES == 'formica' and IMAGE_URL else 'eigene Einstellung von Hermes'}")
    log(f"init: Modell {LLM_MODEL or '(unverändert)'}, {len(users)} Benutzerprofile, "
        f"Gedächtnis {'Hindsight ' + HINDSIGHT_URL if HINDSIGHT_URL else 'eingebaut'}")


def main() -> None:
    if "--init" in sys.argv:
        return init()
    if "--connections" in sys.argv:
        print(json.dumps(conn.connections()))
        return
    if "--disconnect" in sys.argv:
        i = sys.argv.index("--disconnect")
        svc, profile = sys.argv[i + 1], sys.argv[i + 2]
        print(json.dumps({"ok": conn.forget(svc, profile)}))
        return
    if "--list" in sys.argv:
        users = read_json(USERS, {})
        print(json.dumps([{k: v for k, v in r.items() if k != "key"} | {"id": uid} for uid, r in users.items()]))
        return
    port = int(ENV("HB_PORT") or 8650)
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    log(f"auf Port {port}, Hermes {HERMES_URL}, {'pro Benutzer ein Profil' if PER_USER else 'ein gemeinsames Profil'}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
