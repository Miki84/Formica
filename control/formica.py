#!/usr/bin/env python3
"""Formica: the control panel of a self-hosted AI workplace.

Formica runs Open WebUI with a document knowledge base (PostgreSQL, Qdrant,
Docling, an embedding model) behind its own reverse proxy (Caddy), on top of
any OpenAI-compatible backend, first of all a MyrmidLM cluster.

Everything is configured in the web interface. Formica keeps its settings in
config.json, writes compose.yaml and the Caddyfile from them and runs
`docker compose`. The generated files are plain and readable: what you see in
stack/ is exactly what runs.

  formica.py serve     the control panel (port 8095)
  formica.py render    only write stack/ from config.json
  formica.py token     show the setup token

Standard library only, like MyrmidLM.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("FORMICA_HOME", "/opt/formica"))
CONFIG = HOME / "config.json"
STACK = HOME / "stack"
TOKEN_FILE = HOME / "setup-token"
PROJECT = "formica"
PORT = int(os.environ.get("FORMICA_PORT", "8095"))


def version() -> str:
    for p in (HERE / "VERSION", HERE.parent / "VERSION"):
        if p.exists():
            return p.read_text().strip()
    return "dev"


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


EVENTS_MAX = 2000


def event(text: str, level: str = "info", source: str = "formica") -> None:
    """A line for the event log (cockpit, Ereignisse): what happened, kept on disk."""
    log(text)
    try:
        f = HOME / "events.jsonl"
        with f.open("a") as fh:
            fh.write(json.dumps({"t": time.time(), "level": level, "source": source, "text": text},
                                ensure_ascii=False) + "\n")
        if f.stat().st_size > 600_000:  # keep the newest lines
            lines = f.read_text().splitlines()[-EVENTS_MAX:]
            f.write_text("\n".join(lines) + "\n")
    except OSError:
        pass


def read_events(limit: int = 200, q: str = "", level: str = "") -> list[dict]:
    f = HOME / "events.jsonl"
    if not f.exists():
        return []
    out = []
    for line in reversed(f.read_text().splitlines()):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if level and e.get("level") != level:
            continue
        if q and q.lower() not in (e.get("text", "") + " " + e.get("source", "")).lower():
            continue
        out.append(e)
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# Versions: tested together. Formica only moves them with a new release.
# --------------------------------------------------------------------------

IMAGES = {
    "caddy": "caddy:2",
    "caddy-dns": "formica-caddy-dns:local",  # built from app/services/caddy-dns (Hetzner DNS for Let's Encrypt)
    "open-webui": "ghcr.io/open-webui/open-webui:v0.13.5",
    "postgres": "postgres:17",
    "qdrant": "qdrant/qdrant:latest",
    "docling": "ghcr.io/docling-project/docling-serve-cpu:latest",
    "embeddings": "ghcr.io/ggml-org/llama.cpp:server",
    "searxng": "searxng/searxng:latest",
    "whisper": "ghcr.io/speaches-ai/speaches:latest-cpu",
    "n8n": "docker.n8n.io/n8nio/n8n:latest",
    "files": "formica-files:local",          # built from app/services/files
    "images": "ghcr.io/leejet/stable-diffusion.cpp:master-vulkan",
    "images-model": "curlimages/curl:latest",
    "hermes": "nousresearch/hermes-agent:latest",
    "hermes-bridge-slim": "python:3.12-slim",
    # own Docker daemon for the users' work containers of Hermes (terminal backend docker), not the server's
    "hermes-sandbox": "docker:28-dind",  # bridge without a local Hermes (mode connect)
    "docpreview": "gotenberg/gotenberg:8",
    "m365": "formica-m365:local",
    "m365read": "python:3.12-slim",
    "m365guard": "python:3.12-slim",  # app/services/m365guard/guard.py: checks mail-writing calls  # app/services/m365read/server.py: files and attachments as text
    "hermes-egress": "python:3.12-slim",  # app/services/egress/proxy.py: Hermes' allow-list proxy
    "radar": "python:3.12-slim",  # runs app/services/radar/radar.py (standard library only)
    "docuware": "python:3.12-slim",  # runs app/services/docuware/server.py (standard library only)  # built from services/m365 (npm release, pinned)
    "terminal": "ghcr.io/open-webui/open-terminal:0.19.1",  # full image: the only one with multi-user mode
    "hindsight": "images.hindsight.ai/hindsight:latest",
    "hindsight-db": "pgvector/pgvector:pg17",
    # Langfuse v4 (MIT) with its own databases, as in Langfuse's docker-compose.yml
    "langfuse-web": "docker.langfuse.com/langfuse/langfuse:4",
    "langfuse-worker": "docker.langfuse.com/langfuse/langfuse-worker:4",
    "langfuse-db": "postgres:17",
    "langfuse-clickhouse": "clickhouse/clickhouse-server:26.3.62.3",
    "langfuse-redis": "redis:7",
    "langfuse-minio": "cgr.dev/chainguard/minio",
    "guard": "formica-guard:local",
    "infra": "python:3.12-slim",  # runs app/services/infra/server.py (standard library only)  # built from app/services/guard (Presidio + spaCy de_core_news_md)
}
IMAGES_CUDA = "ghcr.io/leejet/stable-diffusion.cpp:master-cuda"

MODULES = [
    # name, label, what it does, can be switched off
    ("caddy", "Reverse Proxy (Caddy)", "Zugriff im Browser, HTTPS und Zertifikate", False),
    ("open-webui", "Open WebUI", "Chat, Benutzer, Wissensdatenbanken", False),
    ("postgres", "PostgreSQL", "Benutzer, Chats und Einstellungen von Open WebUI", False),
    ("qdrant", "Qdrant", "Vektordatenbank für die Dokumente", False),
    ("embeddings", "Embeddings (bge-m3)", "Wandelt Texte und Fragen in Vektoren um", False),
    ("docling", "Docling", "Liest PDFs, Office-Dateien, Tabellen und Scans", True),
    ("searxng", "SearXNG", "Metasuchmaschine für die Websuche in Open WebUI", True),
    ("whisper", "Whisper (speaches)", "Spracherkennung für die Spracheingabe im Chat", True),
    ("n8n", "n8n", "Workflows und Automatisierung", True),
    ("files", "Dateien erzeugen", "Excel, Word, PDF und CSV aus dem Chat", True),
    ("images", "Bilder erzeugen (sd-server)", "Stable Diffusion über stable-diffusion.cpp", True),
    ("images-model", "Bildmodell laden", "Lädt das Bildmodell einmalig herunter", True),
    ("hermes-init", "Hermes einrichten", "Schreibt Modell und API-Server in die Hermes-Konfiguration", True),
    ("hermes", "Hermes Agent", "KI-Agent mit Werkzeugen, Gedächtnis und Skills (ein Profil je Benutzer)", True),
    ("hermes-egress", "Hermes-Proxy", "Weg nach außen für Hermes: nur freigegebene Domains (Paketquellen)", True),
    ("hermes-bridge", "Hermes-Bridge", "Verbindet Open WebUI mit Hermes, ordnet jedem Benutzer sein Profil zu", True),
    ("docuware", "DocuWare", "MCP-Server für das DocuWare-Archiv, je Benutzer mit dessen DocuWare-Rechten", True),
    ("m365", "Microsoft 365", "MCP-Server für Outlook, Kalender, OneDrive und SharePoint, je Benutzer mit dessen Rechten", True),
    ("m365guard", "Microsoft-365-Wächter", "Prüft Schreibzugriffe auf Mails: Entwürfe ja, Senden nur an den Benutzer selbst", True),
    ("m365read", "Microsoft-365-Dokumente", "Liest Dateien aus OneDrive/SharePoint und Mail-Anhänge als Text (über Docling)", True),
    ("docpreview", "Dokumentvorschau", "Gotenberg (LibreOffice): zeigt Word, Excel und PowerPoint von Hermes als PDF an", True),
    ("terminal", "Open Terminal", "Arbeitsrechner für das Modell im Chat: Shell, Dateien, Python (je Benutzer ein eigenes Konto)", True),
    ("radar", "Ausschreibungs-Radar", "Holt öffentliche Ausschreibungen, bewertet sie mit dem Sprachmodell, Portal unter /radar/", True),
    ("hindsight-db", "Hindsight-Datenbank", "PostgreSQL mit pgvector für das Langzeitgedächtnis", True),
    ("hindsight", "Hindsight", "Langzeitgedächtnis für Hermes (Fakten, Personen, Zusammenhänge), mit Oberfläche", True),
    ("infra", "Infrastruktur-Werkzeuge", "MCP-Server: Proxmox, Grafana/Prometheus, LibreNMS und Forgejo, nur lesend", True),
    ("guard", "Datenschutz-Prüfung", "Presidio: findet personenbezogene Daten und Prompt-Injections, maskiert vor dem Modell", True),
    ("langfuse-web", "Langfuse", "Oberfläche und Annahme der Traces", True),
    ("langfuse-worker", "Langfuse-Worker", "Verarbeitet die Traces im Hintergrund", True),
    ("langfuse-db", "Langfuse-Datenbank", "PostgreSQL für Benutzer, Projekte und Einstellungen", True),
    ("langfuse-clickhouse", "ClickHouse", "Datenbank der Traces", True),
    ("langfuse-redis", "Redis", "Warteschlange von Langfuse", True),
    ("langfuse-minio", "MinIO", "Ablage der eingehenden Ereignisse", True),
]

# Solutions (what the cockpit shows): a solution or a bundle of services.
CATALOG = [
    {"id": "chat", "label": "Chat & RAG", "icon": "chat", "core": True,
     "desc": "Open WebUI mit Wissensdatenbank: Chat, Benutzer, Dokumente",
     "services": ["open-webui", "postgres", "qdrant", "embeddings", "docling", "caddy"]},
    {"id": "websearch", "label": "Websuche", "icon": "search",
     "desc": "SearXNG: Open WebUI kann im Internet suchen", "services": ["searxng"]},
    {"id": "whisper", "label": "Whisper", "icon": "mic",
     "desc": "Spracheingabe im Chat (Speech-to-Text)", "services": ["whisper"]},
    {"id": "files", "label": "Dateien erzeugen", "icon": "file",
     "desc": "Excel, Word, PDF und CSV direkt aus dem Chat", "services": ["files"]},
    {"id": "images", "label": "Bilder erzeugen", "icon": "image",
     "desc": "Bilder aus Text (Stable Diffusion), im Chat über das Bild-Symbol", "services": ["images-model", "images"]},
    {"id": "hermes", "label": "Hermes Agent", "icon": "agent",
     "desc": "KI-Agent (Nous Research) im Chat als eigenes Modell, mit eigenem Gedächtnis und Skills je Benutzer",
     "services": ["hermes-init", "hermes", "hermes-bridge", "hermes-egress", "docpreview"]},
    {"id": "hindsight", "label": "Hindsight (Gedächtnis)", "icon": "brain",
     "desc": "Langzeitgedächtnis für Hermes: merkt sich Fakten und Zusammenhänge, eine Bank je Benutzer",
     "services": ["hindsight-db", "hindsight"], "web": ("hindsight", 9999),
     "routing": {"type": "port", "port": 9999, "sub": "memory"}},
    {"id": "docuware", "label": "DocuWare", "icon": "archive",
     "desc": "Dokumente im DocuWare-Archiv suchen und lesen, nur lesend, jeder Benutzer mit seinen DocuWare-Rechten",
     "services": ["docuware"]},
    {"id": "m365", "label": "Microsoft 365", "icon": "mail",
     "desc": "Outlook, Kalender, OneDrive und SharePoint im Chat, nur lesend, jeder Benutzer mit seinen eigenen Rechten",
     "services": ["m365", "m365guard", "m365read"]},
    {"id": "terminal", "label": "Open Terminal", "icon": "terminal",
     "desc": "Arbeitsrechner für das Modell im Chat: Dateien bearbeiten, Python und Shell ausführen, nur für gewählte Gruppen",
     "services": ["terminal"]},
    {"id": "radar", "label": "Ausschreibungs-Radar", "icon": "radar",
     "desc": "Öffentliche Ausschreibungen aus ganz Deutschland, gefiltert und vom Sprachmodell bewertet, im Portal für gewählte Gruppen",
     "services": ["radar"]},
    {"id": "genui", "label": "Interaktive Antworten (OpenUI)", "icon": "spark",
     "desc": "Generative UI: Diagramme, Tabellen, Formulare und Karten direkt im Chat (Werkzeug für Open WebUI)",
     "services": []},
    {"id": "infra", "label": "Infrastruktur (MCP-Hub)", "icon": "server",
     "desc": "Proxmox, Grafana/Prometheus, LibreNMS und Forgejo im Chat, nur lesend; Schlüssel bleiben hier, nur für gewählte Gruppen, jeder Aufruf protokolliert",
     "services": ["infra"]},
    {"id": "guard", "label": "Datenschutz-Prüfung", "icon": "shield",
     "desc": "Personenbezogene Daten (Namen, IBAN, E-Mail, Telefon …) maskieren, bevor das Modell sie sieht; Prompt-Injections melden oder sperren; je Gruppe einstellbar, auch für MyrmidLM",
     "services": ["guard"]},
    {"id": "langfuse", "label": "Langfuse (Nachvollziehbarkeit)", "icon": "chart",
     "desc": "Jede Antwort mit Modell, Dauer, Token und Benutzer, auf Wunsch mit Frage und Antwort; Auswertungen und Bewertungen, nur für gewählte Gruppen",
     "services": ["langfuse-db", "langfuse-clickhouse", "langfuse-redis", "langfuse-minio", "langfuse-worker", "langfuse-web"],
     "web": ("langfuse-web", 3000), "routing": {"type": "port", "port": 3300, "sub": "langfuse"}},
    {"id": "n8n", "label": "n8n", "icon": "flow",
     "desc": "Workflows und Automatisierung", "services": ["n8n"], "web": ("n8n", 5678),
     "routing": {"type": "port", "port": 5678, "sub": "n8n"}},
]
CATALOG_BY_ID = {c["id"]: c for c in CATALOG}
IMAGE_MODELS = {
    "sd15": {"label": "Stable Diffusion 1.5 (klein, kommerzielle Nutzung erlaubt)",
             "url": "https://huggingface.co/stable-diffusion-v1-5/stable-diffusion-v1-5/resolve/main/v1-5-pruned-emaonly-fp16.safetensors",
             "file": "v1-5-pruned-emaonly-fp16.safetensors", "steps": 20, "cfg": 7.0, "size": "512x512"},
    "sd-turbo": {"label": "SD Turbo (schnell, Lizenz vor kommerzieller Nutzung prüfen)",
                 "url": "https://huggingface.co/stabilityai/sd-turbo/resolve/main/sd_turbo.safetensors",
                 "file": "sd_turbo.safetensors", "steps": 4, "cfg": 1.0, "size": "512x512"},
    "sdxl-turbo": {"label": "SDXL Turbo (bessere Bilder, GPU empfohlen, Lizenz prüfen)",
                   "url": "https://huggingface.co/stabilityai/sdxl-turbo/resolve/main/sd_xl_turbo_1.0_fp16.safetensors",
                   "file": "sd_xl_turbo_1.0_fp16.safetensors", "steps": 4, "cfg": 1.0, "size": "512x512"},
}
# OpenUI (Generative UI): the Open WebUI tool of the OpenUI team and the renderer bundle (MIT).
# Both are fetched at install time from pinned versions and checked against these hashes.
OPENUI = {
    "version": "0.2.4",
    "bundle": "https://registry.npmjs.org/@openuidev/browser-bundle/-/browser-bundle-0.2.4.tgz",
    "files": {"openui-bundle.min.js": "dc8e5b21473ed0666df7b94b0f6e8d3e227c57a3b48eaf356af610771bc626d2",
              "openui-styles.css": "cf8b366371332394ca5975748eba94cf7b8281565aba2e62ba27106055aeeb1c"},
    "tool": "https://raw.githubusercontent.com/thesysdev/openwebui-plugin/"
            "670511f87eb0a79824f91f3e2eca5e23b16581e1/tool.py",
    "tool_sha256": "8b36a20c3f046a2d95b23884445098e0f0d3789ec393502e038f3e3490b1862c",
    "tool_id": "openui",
    "path": "/formica-openui",  # where Caddy serves the bundle (next to Open WebUI)
}
WHISPER_MODELS = ["Systran/faster-whisper-small", "Systran/faster-whisper-medium",
                  "deepdml/faster-whisper-large-v3-turbo-ct2", "Systran/faster-distil-whisper-large-v3"]


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULTS = {
    "general": {
        "name": "Formica",
        "host": "",              # DNS name or IP the users type in the browser
        "access": "http",        # http | internal | acme | proxy
        "http_port": 80,
        "https_port": 443,
        "acme_email": "",
        "sub_domain": "",          # subdomains below this domain (e.g. domain.de for *.domain.de); empty = below the host
        "internal_ca": "",         # PEM of the company's own CAs: trusted by Open WebUI and Formica's services
        "acme_challenge": "http",  # http (ports 80/443 open to the internet) | dns (no open port, DNS API)
        "dns_provider": "hetzner",
        "dns_token": "",           # API token of the DNS provider (Hetzner Console, read/write)
        "trusted_proxies": "",   # access=proxy: IPs of the company proxy
        "admin_route": "none",   # Formica's own interface through Caddy (HTTPS): none | port | subdomain
        "admin_port": 8443,
        "admin_sub": "formica",
    },
    "security": {
        # Open WebUI's audit log: off | metadata (who did what when, which model, no contents) | request (with
        # request bodies up to 2 KB, secrets masked; chats themselves stay out). Personal data of employees:
        # off by default, the works council / data protection decide.
        "audit": "off",
        "audit_days": 90,        # rotated audit files older than this are deleted
        # Hermes' way out: all (as before 0.9.3) | packages (model, images, memory + package sources through an
        # allow-list proxy; the LAN and everything else blocked) | none (model, images, memory only)
        "hermes_net": "packages",
        "hermes_domains": "",    # more domains for "packages", comma separated
    },
    "cleanup": {
        "auto": True,            # after "Images aktualisieren", after a Formica update and when the disk runs full
    },
    "backup": {
        "enabled": False,        # nightly by schedule
        "time": "02:30",
        "keep_local": 7,         # backup sets kept on this server
        "before_update": True,   # a backup before every Formica update
        "password": "",          # encrypts the archives (AES-256, openssl); empty = unencrypted
        "target": "none",        # none | sftp | smb | s3 | webdav: copy every set there
        "host": "", "port": 0, "user": "", "secret": "", "path": "",
        "domain": "",            # smb
        "s3_provider": "Other", "s3_endpoint": "", "s3_region": "", "s3_bucket": "",
        "keep_remote": 30,
    },
    "sso": {                     # sign-in of the Formica admins with Microsoft Entra ID (OpenID Connect)
        "enabled": False,
        "tenant": "",            # directory (tenant) ID
        "client_id": "",
        "client_secret": "",
        "base_url": "",          # the address admins open Formica under, https://… (redirect: …/auth/callback)
        "admin_group": "",       # object ID of an Entra group whose members are admins (optional)
        "viewer_group": "",      # object ID of a group whose members may only look (optional)
    },
    "backend": {
        "url": "",               # e.g. http://192.168.2.243:8080/v1 (MyrmidLM master)
        "key": "",
        "dashboard": "auto",     # MyrmidLM dashboard for the monitor: auto (port 8090), a URL, or off
    },
    "rag": {
        "embedding_source": "local",   # local (container here) | backend (MyrmidLM /v1/embeddings) | custom
        "embedding_url": "",           # custom: OpenAI-compatible base URL (…/v1)
        "embedding_key": "",
        "embedding_model": "gpustack/bge-m3-GGUF:Q8_0",
        "embedding_gpu": False,        # local: on an NVIDIA GPU of this server (driver + container toolkit)
        "chunk_size": 1000,
        "chunk_overlap": 150,
        "top_k": 8,
        "hybrid": False,
        "docling": True,
        "docling_workers": 2,
        "ocr": "auto",           # auto | force | off
    },
    "chat": {
        # Side tasks (search queries, titles, tags) go to the model as extra
        # requests. With one model they wait in line and push the chat out of
        # its prompt cache: a small model of their own keeps the chat fast.
        "task_model": "",         # empty: the chat model itself
        # Open WebUI's code interpreter runs Python in the browser (Pyodide): files it writes exist only
        # there, not on the server. Off: models use "Dateien erzeugen" or Hermes for files.
        "code_interpreter": False,
        "agentic": True,          # web search and image tools on by default in every new chat
        "memories": True,         # Open WebUI's memory per user (model saves and recalls on its own)
        "skills": True,           # Formica's starter skills (created once, then the admins' to edit)
        "query_generation": False,
        "title": True,
        "tags": False,
        "follow_ups": True,
        "autocomplete": False,
    },
    "solutions": {},          # {id: {"enabled", "routing": {"type", "port", "sub"}, "settings": {}}}
    "users": {
        "signup": True,           # users may register, the admin unlocks them
        "default_role": "pending",
        "sso": False,             # sign-in with Microsoft Entra ID in Open WebUI
        "sso_own_app": False,     # an own app registration (else the one of the Formica admins)
        "sso_tenant": "", "sso_client_id": "", "sso_client_secret": "",
        "sso_only": False,        # hide the password form (local accounts only through the admin panel)
        "sso_groups": False,      # take over the Entra groups (needs the groups claim)
        "sso_roles": False,       # access only with an app role "user" or "admin" (admin = Open WebUI admin)
        "sso_domains": "",        # allowed e-mail domains, comma-separated; empty = all of the tenant
    },
}

RAG_TEMPLATE = """### Task:
Respond to the user query using only the provided context, incorporating inline citations in the format [id] **only when the <source> tag includes an explicit id attribute** (e.g., <source id="1">).

### Guidelines:
- If the answer isn't present in the context, clearly state that the documents don't contain this information. Do not answer from your own general knowledge.
- If uncertain, ask the user for clarification.
- Respond in the same language as the user's query.
- If the context is unreadable or of poor quality, inform the user and provide the best possible answer.
- When information comes from a table, reproduce the relevant values exactly (numbers, units, dates).
- If sources contradict each other, point this out and name both sources.
- **Only include inline citations using [id] (e.g., [1], [2]) when the <source> tag includes an id attribute.**
- Do not cite if the <source> tag does not contain an id attribute.
- Do not use XML tags in your response.
- Ensure citations are concise and directly related to the information provided.

### Output:
Provide a clear and direct response to the user's query, including inline citations in the format [id] only when the <source> tag with id attribute is present in the context.

<context>
{{CONTEXT}}
</context>
"""

_lock = threading.RLock()


def _merge(base: dict, over: dict) -> dict:
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def bare_host(v: str) -> str:
    """https://ki.domain.de/ -> ki.domain.de (the field wants a name, a pasted URL is common)."""
    v = (v or "").strip()
    v = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", v)
    return v.split("/", 1)[0].split("?", 1)[0].strip().strip(".").lower()


def normalize_names(cfg: dict) -> bool:
    g, changed = cfg["general"], False
    for k in ("host", "sub_domain"):
        v = bare_host(g.get(k, ""))
        if ":" in v and not v.startswith("["):
            v = v.split(":", 1)[0]  # the ports have their own fields
        if v != g.get(k, ""):
            g[k], changed = v, True
    v = (cfg["sso"].get("base_url") or "").strip().rstrip("/")
    if v != cfg["sso"].get("base_url", ""):
        cfg["sso"]["base_url"], changed = v, True
    return changed


def load_config() -> dict:
    with _lock:
        raw = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
        cfg = _merge(DEFAULTS, raw)
        sec = cfg.setdefault("secrets", {})
        changed = False
        for k in ("pg_password", "qdrant_key", "webui_secret", "searxng_secret", "files_key",
                  "hermes_key", "hermes_bridge_key", "hermes_jwt", "hindsight_db", "hindsight_key",
                  "hindsight_ui", "docuware_key", "terminal_key", "m365read_key", "radar_key",
                  "guard_key", "infra_key", "langfuse_db", "langfuse_ch", "langfuse_redis", "langfuse_minio", "langfuse_salt",
                  "langfuse_auth", "langfuse_admin"):
            if not sec.get(k):
                sec[k] = secrets.token_hex(24)  # hex: safe inside URLs
                changed = True
        for k, make in (("langfuse_enc", lambda: secrets.token_hex(32)),  # Langfuse wants exactly 64 hex
                        ("langfuse_pk", lambda: "pk-lf-" + secrets.token_hex(16)),
                        ("langfuse_sk", lambda: "sk-lf-" + secrets.token_hex(24))):
            if not sec.get(k):
                sec[k] = make()
                changed = True
        if cfg.get("admin") and not cfg.get("admins"):  # up to 0.4.5: one password, no user name
            cfg["admins"] = [{"user": "admin", "name": "Admin", "email": "", "role": "admin", "pw": cfg["admin"]}]
            changed = True
        if "admin" in cfg:
            cfg.pop("admin")
            changed = True
        if normalize_names(cfg):  # up to 0.9.4 a pasted https://… stayed in the host field
            changed = True
        dws = ((cfg.get("solutions") or {}).get("docuware") or {}).get("settings")
        if isinstance(dws, dict) and "auth" not in dws and dws.get("user"):
            dws["auth"] = "trusted"  # set up before 0.11: keep the service account until switched
            changed = True
        if changed or not CONFIG.exists():
            save_config(cfg)
        return cfg


def save_config(cfg: dict) -> None:
    with _lock:
        HOME.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        tmp.replace(CONFIG)


def public_config(cfg: dict) -> dict:
    """What the browser may see: no secrets, the backend key masked."""
    out = {k: v for k, v in cfg.items() if k not in ("secrets", "admin", "admins")}
    out["general"] = dict(cfg["general"])
    out["general"]["dns_token_set"] = bool(out["general"].get("dns_token"))
    out["general"]["dns_token"] = ""
    out["backend"] = dict(cfg["backend"])
    key = out["backend"].get("key", "")
    out["backend"]["key"] = ""
    out["backend"]["key_set"] = bool(key)
    out["rag"] = dict(cfg["rag"])
    out["rag"]["embedding_key_set"] = bool(out["rag"].get("embedding_key"))
    out["rag"]["embedding_key"] = ""
    out["backup"] = dict(cfg["backup"])
    for k in ("password", "secret"):
        out["backup"][k + "_set"] = bool(out["backup"].get(k))
        out["backup"][k] = ""
    out["users"] = dict(cfg["users"])
    out["users"]["sso_client_secret_set"] = bool(out["users"].get("sso_client_secret"))
    out["users"]["sso_client_secret"] = ""
    out["sso"] = dict(cfg["sso"])
    out["sso"]["client_secret_set"] = bool(out["sso"].get("client_secret"))
    out["sso"]["client_secret"] = ""
    sols = {}
    for sid, sc in (cfg.get("solutions") or {}).items():  # keys of connected services, the M365 app secret
        sc = dict(sc or {})
        st = dict(sc.get("settings") or {})
        for k in ("key", "client_secret", "password"):
            if st.get(k):
                st[k], st[k + "_set"] = "", True
        if isinstance(st.get("tools"), list):
            st["tools"] = [{**t, "key": ""} for t in st["tools"] if isinstance(t, dict)]
        sc["settings"] = st
        sols[sid] = sc
    out["solutions"] = sols
    return out


def normalize_backend_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if not re.match(r"^https?://", url):
        url = "http://" + url
    # a full endpoint pasted in (…/v1/embeddings, …/v1/chat/completions): keep the base
    url = re.sub(r"/(embeddings|chat/completions|completions|models)$", "", url).rstrip("/")
    if not url.endswith("/v1"):
        url += "/v1"
    return url


def dashboard_url(cfg: dict) -> str:
    d = (cfg["backend"].get("dashboard") or "auto").strip()
    if d == "off":
        return ""
    if d != "auto":
        return d.rstrip("/") if re.match(r"^https?://", d) else "http://" + d.rstrip("/")
    u = urllib.parse.urlparse(cfg["backend"]["url"] or "")
    return f"{u.scheme}://{u.hostname}:8090" if u.hostname else ""


def whisper_backend(cfg: dict) -> bool:
    """Speech recognition from the model backend (MyrmidLM /v1/audio/transcriptions) instead of the container."""
    return solution_conf(cfg, "whisper")["settings"].get("source") == "backend"


def embedding_endpoint(cfg: dict) -> tuple[str, str, str]:
    """(base URL, key, model name) Open WebUI uses for the embeddings."""
    r = cfg["rag"]
    if r["embedding_source"] == "backend":
        return cfg["backend"]["url"], cfg["backend"]["key"] or "none", "bge-m3"
    if r["embedding_source"] == "custom":
        return normalize_backend_url(r["embedding_url"]), r["embedding_key"] or "none", "bge-m3"
    return "http://embeddings:8080/v1", "none", "bge-m3"


# Ausschreibungs-Radar: categories with CPV code prefixes (Common Procurement Vocabulary) and keywords
# (found in title and description, also inside compound words); a notice counts when one of them fits.
RADAR_DEFAULTS = {
    "categories": [
        {"name": "Stahlbau", "cpv": ["45223100", "45223110", "45262400", "44212"],
         "keywords": ["Stahlbau", "Stahlkonstruktion", "Stahltragwerk", "Stahlhalle"]},
        {"name": "Modulbau", "cpv": ["45223800", "44211"],
         "keywords": ["Modulbau", "Modulgebäude", "Raummodul", "Containeranlage", "Systembau"]},
        {"name": "Parkhausbau", "cpv": ["45213312", "45223300"],
         "keywords": ["Parkhaus", "Parkdeck", "Parkpalette", "Tiefgarage"]},
        {"name": "Hallenbau", "cpv": ["45213250", "45213251", "45213252", "45212225", "45213220"],
         "keywords": ["Lagerhalle", "Produktionshalle", "Logistikhalle", "Industriehalle", "Sporthalle", "Hallenbau",
                      "Gewerbehalle"]},
        {"name": "Brückenbau", "cpv": ["452211", "45221100", "45221110", "45221111", "45221113"],
         "keywords": ["Brücke", "Brückenbau", "Überführung", "Fußgängersteg", "Radwegbrücke"]},
        {"name": "Fassade", "cpv": ["45443", "45262650", "45421160"],
         "keywords": ["Fassade", "Vorhangfassade", "Pfosten-Riegel", "Glasfassade", "Metallfassade"]},
        {"name": "Generalunternehmer", "cpv": [],
         "keywords": ["Generalunternehmer", "GU-Leistung", "Generalübernehmer", "schlüsselfertig"]},
    ],
    "min_value": 100000,     # notices without a value stay in (marked as unknown)
    "works_only": True,      # construction works only: no planning services, cleaning, supplies
    "exclude": "Reinigung, Begrünung",  # words in the title that drop a notice
    "profile": "",           # what the company builds and can take on: the model rates every notice against it
    "model": "",             # empty: the model of Hermes, else the chat's task model
    "interval_hours": 6, "days_back": 14,
    "view_groups": "",       # Open WebUI groups (from Entra) that see the portal; empty = admins only
    "edit_groups": "",       # groups that set status and notes; admins always
    "chat_tool": True,       # tools radar_suche/radar_details/... in the chat and for Hermes
    "analysis": True,        # in-depth check by the user's Hermes (button in the portal)
    "analysis_prompt": "",   # empty: the built-in one ({id} = the notice)
    "platforms": True,       # Hermes' proxy may reach the tender platforms the notices link to
    "research": True,        # web research (press, council, planner) by the radar via SearXNG, for Hermes
    # Bauprojekte: construction projects from news and press releases (search patterns x regions, RSS feeds)
    "projects_enabled": True,
    "projects_regions": ["Hessen", "Thüringen", "Nordrhein-Westfalen", "Niedersachsen"],
    "projects_queries": "\n".join([
        "Neubau Logistikzentrum", "Neubau Logistikhalle", "Neubau Produktionshalle", "Spatenstich Halle",
        "Parkhaus Neubau geplant", "Parkhaus soll gebaut werden", "neues Gewerbegebiet", "Gewerbegebiet Erschließung",
        "Bebauungsplan Gewerbegebiet beschlossen", "Ansiedlung Unternehmen Neubau", "Werk Neubau investiert Millionen",
        "Möbelhaus Neubau", "Fachmarktzentrum geplant", "Rechenzentrum Neubau geplant",
        "Firmensitz Erweiterung Neubau Halle", "site:presseportal.de Neubau Halle"]),
    "projects_feeds": "",
    "projects_interval": 12,
}


def radar_analysis(cfg: dict) -> bool:
    rd, hm = solution_conf(cfg, "radar"), solution_conf(cfg, "hermes")
    return bool(rd["enabled"] and rd["settings"].get("analysis", True) and hm["enabled"]
                and hm["settings"].get("mode", "deploy") == "deploy")


RADAR_ACCESS_SQL = """WITH RECURSIVE m(user_id, group_id) AS (
  SELECT user_id, group_id FROM group_member
  UNION SELECT m.user_id, g.parent_group_id FROM m JOIN "group" g ON g.id = m.group_id
  WHERE g.parent_group_id IS NOT NULL)
SELECT u.id, u.role, coalesce(u.name, ''), coalesce(u.email, ''),
  coalesce(string_agg(DISTINCT lower(g.name), '|'), '') FROM "user" u
  LEFT JOIN m ON m.user_id = u.id LEFT JOIN "group" g ON g.id = m.group_id GROUP BY u.id, u.role, u.name, u.email"""


def radar_access(log=None) -> bool:
    """Who may use the radar's chat tools: from the Open WebUI groups (inherited ones too), for the radar.
    Runs at "Übernehmen" and every 10 minutes (group changes from Entra arrive at sign-in)."""
    cfg = load_config()
    rd = solution_conf(cfg, "radar")
    if not rd["enabled"]:
        return True
    view = {g.lower() for g in split_groups(rd["settings"].get("view_groups") or "")}
    edit = {g.lower() for g in split_groups(rd["settings"].get("edit_groups") or "")}
    code, out = run(compose_cmd("exec", "-T", "postgres", "psql", "-U", "openwebui", "-d", "openwebui",
                                "-At", "-F", "\t", "-c", RADAR_ACCESS_SQL), timeout=30)
    if code != 0:
        (log or print)("Ausschreibungs-Radar, Zugriffe: Datenbank von Open WebUI nicht erreichbar: " + out.strip()[-200:])
        return True
    users = {}
    for ln in out.splitlines():
        f = ln.split("\t")
        if len(f) != 5:
            continue
        uid, role, name, email, groups = f
        gs = set(filter(None, groups.split("|")))
        admin = role == "admin"
        e = admin or bool(gs & edit)
        if admin or e or gs & view:
            users[uid] = {"name": name, "email": email, "admin": admin, "view": True, "edit": e}
    path = STACK / "radar" / "access.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"users": users}, ensure_ascii=False, indent=1)
    if not path.exists() or path.read_text() != text:
        path.write_text(text)  # in place: the radar has the file mounted (a new inode would stay unseen)
        if log:
            log(f"Ausschreibungs-Radar: {len(users)} Benutzer mit Zugriff")
    return True


LANDS_DE = ("Baden-Württemberg", "Bayern", "Berlin", "Brandenburg", "Bremen", "Hamburg", "Hessen",
            "Mecklenburg-Vorpommern", "Niedersachsen", "Nordrhein-Westfalen", "Rheinland-Pfalz", "Saarland", "Sachsen",
            "Sachsen-Anhalt", "Schleswig-Holstein", "Thüringen")


def radar_model(cfg: dict) -> str:
    return (solution_conf(cfg, "radar")["settings"].get("model") or hermes_model(cfg)
            or cfg["chat"].get("task_model") or "").strip()


def solution_conf(cfg: dict, sid: str) -> dict:
    """Settings of a solution, with the catalog's defaults."""
    cat = CATALOG_BY_ID.get(sid, {})
    raw = (cfg.get("solutions") or {}).get(sid) or {}
    routing = dict(cat.get("routing") or {"type": "none", "port": 0, "sub": ""})
    routing.update(raw.get("routing") or {})
    settings = {"whisper": {"model": WHISPER_MODELS[0], "source": "local"},
                "files": {"keep_days": 7},
                "images": {"mode": "backend", "api": "openai", "model": "sd15", "size": "", "url": "", "key": "",
                           "ext_model": "", "workflow": "", "nodes": "", "backend_info": {}},
                # agent_api: Hermes as an MCP tool for Claude Code, OpenCode & co. (personal Open WebUI key)
                "hermes": {"agent_api": False, "agent_groups": "", "images": "formica", "preview": True, "mode": "deploy", "users": "per_user", "model": "", "context": "", "name": "Hermes",
                           "terminal": "admins", "url": "", "key": "", "mapping": "", "fallback": "deny",
                           # off = shell/code/files run in the Hermes container (only for trusted users);
                           # container = one work container per user in Formica's own Docker daemon
                           "sandbox": "off", "sandbox_image": SANDBOX_IMAGE, "sandbox_memory": 4,
                           "sandbox_cpus": 2, "sandbox_idle_hours": 2},
                # parallel: language model requests at once (Hindsight's default of 32 floods a local cluster)
                "hindsight": {"mode": "deploy", "model": "", "reranker": "local", "url": "", "key": "", "parallel": 2},
                "genui": {"source": "local", "default_on": True},
                # mode for everyone, stricter or looser per Open WebUI group; myrmid: reachable for MyrmidLM's
                # check hook on this server's port (with the key)
                "guard": {"mode": "mask", "groups_off": "", "groups_report": "", "groups_mask": "", "groups_block": "",
                          "admins": "", "scope": "new", "fail": "open", "notify": True, "threshold": 0.6,
                          "entities": "PERSON,EMAIL_ADDRESS,PHONE_NUMBER,IBAN_CODE,CREDIT_CARD,DE_TAX_ID,DE_VAT_ID,"
                                      "DE_ID_CARD,DE_SOCIAL_SECURITY,DATE_OF_BIRTH",
                          "allow": "", "injection": True, "patterns": "", "myrmid": False, "port": 8096},
                # groups: who sees the tools (empty = admins only); connections: [{id, type, name, url, token,
                # verify_tls, ca_pem, groups, enabled}], tokens only here and in the hub's own config file
                "infra": {"groups": "", "connections": [], "hermes": True},
                # content: metadata (model, time, tokens, user) or full (with question and answer);
                # groups: only these Open WebUI groups (empty = all); users: email | id | none
                "langfuse": {"content": "metadata", "groups": "", "users": "email", "admin_email": ""},
                # tenders of the Bekanntmachungsservice (all German notices, national and EU), see RADAR_DEFAULTS
                "radar": json.loads(json.dumps(RADAR_DEFAULTS)),
                # workflows with an MCP Server Trigger, offered as tools in the chat: name, url, key, groups
                "n8n": {"tools": []},
                # one shared container, a Linux account per user (no security boundary between them);
                # groups: Open WebUI group names, empty = admins only; internet: all / packages / none
                "terminal": {"groups": "", "internet": "packages", "browser": False, "memory": 4, "cpus": 2},
                # trusted application user of DocuWare (on-premises 7.10+); users matched by e-mail or account name
                # auth: oauth = DocuWare app registration, every user signs in himself (recommended);
                # trusted = service account acting on behalf of the users
                "docuware": {"auth": "oauth", "client_id": "", "client_secret": "",
                             "url": "", "organization": "", "user": "", "password": "", "match": "email",
                             "ca_pem": "", "insecure": False,
                             "default_on": True,
                             # Hermes' own DocuWare app registration (every user signs in once for Hermes)
                             "hermes_client_id": "", "hermes_client_secret": ""},  # switched on in every new chat (else per chat by the user)
                # an own Entra app (empty: the one of the user sign-in), read-only areas
                "m365": {"tenant": "", "client_id": "", "client_secret": "",
                         "mail": True, "calendar": True, "files": True,
                         "default_on": True,   # switched on in every new chat (else per chat by the user)
                         "mail_write": False,  # drafts, and sending to oneself (m365guard checks)
                         # Hermes' own Entra app (same tenant): every user signs in once for Hermes
                         "hermes_client_id": "", "hermes_client_secret": ""},
                }.get(sid, {})
    settings.update(raw.get("settings") or {})
    return {"enabled": bool(cat.get("core") or raw.get("enabled")), "routing": routing, "settings": settings}


def custom_solutions(cfg: dict) -> list[dict]:
    return [c for c in (cfg.get("custom") or []) if c.get("id")]


def enabled_services(cfg: dict) -> list[str]:
    out = []
    for cat in CATALOG:
        if not solution_conf(cfg, cat["id"])["enabled"]:
            continue
        for svc in cat["services"]:
            if svc == "docling" and not cfg["rag"]["docling"]:
                continue
            if svc == "embeddings" and cfg["rag"]["embedding_source"] != "local":
                continue
            if svc == "whisper" and whisper_backend(cfg):
                continue
            if svc in ("images", "images-model") and solution_conf(cfg, "images")["settings"]["mode"] in ("external", "backend"):
                continue
            if svc in ("hermes", "hermes-init") and solution_conf(cfg, "hermes")["settings"]["mode"] == "connect":
                continue
            if svc == "hermes-egress" and hermes_restricted(cfg) != "packages":
                continue
            if svc == "docpreview" and (solution_conf(cfg, "hermes")["settings"]["mode"] == "connect"
                                        or not solution_conf(cfg, "hermes")["settings"].get("preview", True)):
                continue
            if svc in ("hindsight", "hindsight-db") and solution_conf(cfg, "hindsight")["settings"]["mode"] == "connect":
                continue
            out.append(svc)
    out += ["custom-" + c["id"] for c in custom_solutions(cfg) if c.get("enabled", True)]
    return out


def all_service_names(cfg: dict) -> list[str]:
    return list(IMAGES) + ["custom-" + c["id"] for c in custom_solutions(cfg)]


def web_routes(cfg: dict) -> list[dict]:
    """Solutions with their own web interface, reached through Caddy."""
    routes = []
    for cat in CATALOG:
        sc = solution_conf(cfg, cat["id"])
        if cat["id"] == "hindsight" and sc["settings"].get("mode") == "connect":
            continue  # runs elsewhere: no web interface here
        if cat.get("web") and sc["enabled"] and sc["routing"].get("type") in ("port", "subdomain"):
            svc, port = cat["web"]
            routes.append({"id": cat["id"], "label": cat["label"], "upstream": f"{svc}:{port}", **sc["routing"]})
    g = cfg["general"]
    if g.get("admin_route") in ("port", "subdomain"):  # Formica itself (host network, port 8095)
        routes.append({"id": "formica-admin", "label": "Formica-Verwaltung", "upstream": f"host.docker.internal:{PORT}",
                       "type": g["admin_route"], "port": int(g.get("admin_port") or 8443), "sub": g.get("admin_sub") or "formica"})
    for c in custom_solutions(cfg):
        r = c.get("routing") or {}
        if c.get("enabled", True) and c.get("port") and r.get("type") in ("port", "subdomain"):
            routes.append({"id": c["id"], "label": c.get("label") or c["id"],
                           "upstream": f"custom-{c['id']}:{int(c['port'])}", **r})
    return routes


def sub_host(cfg: dict, sub: str) -> str:
    """Full name of a subdomain route: below the setting "Subdomains unter", else below the host."""
    g = cfg["general"]
    return f"{sub}.{(g.get('sub_domain') or g['host']).strip('.')}"


def route_url(cfg: dict, r: dict) -> str:
    g = cfg["general"]
    https = g["access"] in ("internal", "acme", "cert", "proxy")
    scheme = "https" if https else "http"
    if r.get("type") == "subdomain":
        return f"{scheme}://{sub_host(cfg, r.get('sub'))}"
    return f"{'https' if g['access'] in ('internal', 'acme', 'cert') else 'http'}://{g['host']}:{int(r.get('port') or 0)}"


def backend_image_info(cfg: dict) -> dict:
    """What the model backend (MyrmidLM 2.16+) runs for pictures: model, engine,
    size and its ComfyUI workflow with Open WebUI's node mapping."""
    url, key = cfg["backend"]["url"], cfg["backend"]["key"] or "none"
    if not url:
        return {"error": "Kein Modell-Backend eingetragen (Einstellungen)."}
    req = urllib.request.Request(url.rstrip("/") + "/images/workflow", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            d = json.loads(resp.read())
        return {k: d.get(k) for k in ("model", "label", "engine", "size", "workflow", "nodes")}
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message") or f"HTTP {e.code}"
        except Exception:  # noqa: BLE001
            msg = f"HTTP {e.code}"
        if e.code == 404:
            msg = "Das Modell-Backend kennt /v1/images/workflow nicht (MyrmidLM ab 2.16.0 nötig)."
        return {"error": msg}
    except Exception as e:  # noqa: BLE001
        return {"error": f"Modell-Backend nicht erreichbar: {e}"}


def test_embeddings(cfg: dict) -> dict:
    url, key, model = embedding_endpoint(cfg)
    if cfg["rag"]["embedding_source"] == "local":
        return {"ok": None, "info": "läuft im Container auf diesem Server (Test über die Dienste-Übersicht)"}
    req = urllib.request.Request(url + "/embeddings", data=json.dumps({"input": ["Formica Test"], "model": model}).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        dim = len(data["data"][0]["embedding"])
        return {"ok": True, "url": url, "dim": dim, "ms": round((time.time() - t0) * 1000)}
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message") or f"HTTP {e.code}"
        except Exception:  # noqa: BLE001
            msg = f"HTTP {e.code}"
        return {"ok": False, "url": url, "error": msg}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "url": url, "error": f"Nicht erreichbar: {e}"}


def validate_hermes_connect(cfg: dict) -> list[str]:
    hs = solution_conf(cfg, "hermes")["settings"]
    if hermes_connect(cfg) and not (hermes_sandbox(cfg) or hs.get("terminal") == "none"):
        return ["Hermes mit DocuWare/Microsoft 365: nur mit „eigener Arbeitscontainer je Benutzer“ (oder ohne "
                "Terminal). Sonst könnten Benutzer über die Shell an die Zugänge anderer Profile kommen."]
    return []


def validate(cfg: dict) -> list[str]:
    errs = validate_hermes_connect(cfg)
    ica = (cfg["general"].get("internal_ca") or "").strip()
    if ica and not re.fullmatch(r"(?s)(\s*-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----\s*)+", ica):
        errs.append("Interne Zertifizierungsstellen: nur Zertifikate im PEM-Format (Base64, "
                    "-----BEGIN CERTIFICATE----- … -----END CERTIFICATE-----), keine Datei im DER-Format.")
    elif ica:
        try:  # a broken certificate here would break every TLS connection of Open WebUI
            ssl.create_default_context().load_verify_locations(cadata=ica)
        except (ssl.SSLError, ValueError) as e:
            errs.append(f"Interne Zertifizierungsstellen: Zertifikat nicht lesbar ({e}).")
    sec = cfg["security"]
    if sec.get("audit") not in ("off", "metadata", "request"):
        errs.append("Sicherheit: Audit-Log off, metadata oder request")
    if not 7 <= int(sec.get("audit_days") or 0) <= 3650:
        errs.append("Sicherheit: Aufbewahrung des Audit-Logs zwischen 7 und 3650 Tagen")
    if sec.get("hermes_net") not in ("all", "packages", "none"):
        errs.append("Sicherheit: Internet für Hermes all, packages oder none")
    for d in (sec.get("hermes_domains") or "").split(","):
        if d.strip() and not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", d.strip().lower()):
            errs.append(f"Sicherheit: „{d.strip()}“ ist kein Domainname")
    g = cfg["general"]
    if g["access"] == "cert":
        ci = cert_info()
        if not ci:
            errs.append("Eigenes Zertifikat: bitte zuerst Zertifikat und Schlüssel hochladen.")
        else:
            for name in [g["host"]] + [sub_host(cfg, rt["sub"]) for rt in web_routes(cfg) if rt["type"] == "subdomain"]:
                if name and not cert_covers(ci, name):
                    errs.append(f"Eigenes Zertifikat: gilt nicht für {name} (enthält {', '.join(ci['names'])})."
                                + (" Tipp: „Subdomains unter“ auf die Domäne des Wildcards setzen."
                                   if name != g["host"] else ""))
    if g["access"] not in ("http", "internal", "acme", "proxy", "cert"):
        errs.append("Unbekannte Zugriffsart.")
    if not g["host"]:
        errs.append("Bitte Hostname oder IP-Adresse eintragen, unter der Formica erreichbar ist.")
    if g["access"] == "acme" and g.get("acme_challenge") == "dns":
        if g.get("dns_provider") not in ("hetzner",):
            errs.append("Let's Encrypt über DNS: unbekannter DNS-Anbieter.")
        if not g.get("dns_token"):
            errs.append("Let's Encrypt über DNS: bitte das API-Token des DNS-Anbieters eintragen.")
    if g["access"] == "acme" and re.match(r"^\d+\.\d+\.\d+\.\d+$", g["host"] or ""):
        errs.append("Let's Encrypt braucht einen öffentlichen DNS-Namen, keine IP-Adresse.")
    if g["access"] == "proxy" and not g["trusted_proxies"].strip():
        errs.append("Bitte die IP-Adresse des vorgeschalteten Reverse Proxys angeben.")
    for k in ("http_port", "https_port"):
        if not (1 <= int(g[k]) <= 65535):
            errs.append(f"Ungültiger Port: {g[k]}")
    if not cfg["backend"]["url"]:
        errs.append("Bitte die Adresse des Modell-Backends (MyrmidLM-Master) angeben.")
    ms = user_sso(cfg)
    if ms:
        if not all((ms["tenant"], ms["client_id"], ms["secret"])):
            errs.append("Anmeldung der Benutzer mit Entra ID: Tenant, Client-ID und Geheimnis fehlen "
                        "(eigene App oder die der Formica-Verwaltung unter „Konten“).")
        if not ms["redirect"].startswith("https://"):
            errs.append("Anmeldung der Benutzer mit Entra ID: Entra ID verlangt HTTPS. Zugriffsart „Interne CA“, "
                        "„Let's Encrypt“ oder „hinter Reverse Proxy“ wählen.")
    bk = cfg["backup"]
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", bk.get("time") or ""):
        errs.append("Sicherung: Uhrzeit im Format 02:30.")
    if bk["target"] not in ("none", "sftp", "smb", "s3", "webdav"):
        errs.append("Sicherung: unbekanntes Ziel.")
    elif bk["target"] != "none":
        need = {"sftp": ("host", "user", "secret"), "smb": ("host", "user", "secret", "path"),
                "webdav": ("host",), "s3": ("user", "secret", "s3_bucket")}[bk["target"]]
        if any(not bk.get(k) for k in need):
            errs.append("Sicherung: Zugangsdaten des Ziels unvollständig.")
    so = cfg["sso"]
    if so["enabled"]:
        for k, label in (("tenant", "Verzeichnis-ID (Tenant)"), ("client_id", "Anwendungs-ID (Client)"),
                         ("client_secret", "Geheimer Clientschlüssel"), ("base_url", "Adresse der Formica-Verwaltung")):
            if not so.get(k):
                errs.append(f"Entra-ID-Anmeldung: {label} fehlt.")
        if so.get("base_url") and not re.match(r"^https://|^http://localhost", so["base_url"]):
            errs.append("Entra-ID-Anmeldung: Entra ID verlangt eine https-Adresse für die Formica-Verwaltung.")
    hc = solution_conf(cfg, "hermes")
    if hc["enabled"]:
        if hc["settings"].get("mode") == "connect" and not hc["settings"].get("url"):
            errs.append("Hermes Agent: bitte die Adresse des vorhandenen Hermes angeben.")
        if hc["settings"].get("mode") != "connect" and not hermes_model(cfg):
            errs.append("Hermes Agent: bitte das Modell aus MyrmidLM angeben, mit dem Hermes arbeitet.")
    dc = solution_conf(cfg, "hindsight")
    if dc["enabled"]:
        if dc["settings"].get("mode") == "connect" and not dc["settings"].get("url"):
            errs.append("Hindsight (Gedächtnis): bitte die Adresse des vorhandenen Hindsight angeben.")
        if dc["settings"].get("mode") != "connect" and not (dc["settings"].get("model") or hermes_model(cfg)):
            errs.append("Hindsight (Gedächtnis): kein Modell gespeichert. Auf der Hindsight-Karte das Modell aus MyrmidLM eintragen "
                        "und dort „Speichern“ klicken (oder bei Hermes ein Modell angeben, das Hindsight mitnutzt).")
    r = cfg["rag"]
    if not (200 <= int(r["chunk_size"]) <= 8000):
        errs.append("Chunk-Größe zwischen 200 und 8000.")
    if not (0 <= int(r["chunk_overlap"]) < int(r["chunk_size"])):
        errs.append("Overlap muss kleiner als die Chunk-Größe sein.")
    if r["embedding_source"] not in ("local", "backend", "custom"):
        errs.append("Unbekannte Quelle für die Embeddings.")
    if r["embedding_source"] == "custom" and not r["embedding_url"]:
        errs.append("Bitte die Adresse des Embedding-Dienstes eintragen.")
    if r["embedding_source"] == "local" and r.get("embedding_gpu") and not nvidia_runtime():
        errs.append("Embeddings auf der GPU: Docker auf diesem Server kennt keine NVIDIA-GPU. Bitte NVIDIA-Treiber und "
                    "NVIDIA Container Toolkit installieren (nvidia-ctk runtime configure --runtime=docker, Docker neu "
                    "starten) oder die GPU-Option ausschalten.")
    used_ports = {int(g["http_port"]), 8095}
    if g["access"] in ("internal", "acme", "cert"):
        used_ports.add(int(g["https_port"]))
    for rt in web_routes(cfg):
        if rt["type"] == "port":
            p = int(rt.get("port") or 0)
            if not (1 <= p <= 65535):
                errs.append(f"{rt['label']}: ungültiger Port {p}")
            elif p in used_ports:
                errs.append(f"{rt['label']}: Port {p} ist schon belegt")
            used_ports.add(p)
        elif not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", str(rt.get("sub") or "")):
            errs.append(f"{rt['label']}: ungültige Subdomain „{rt.get('sub')}“")
        elif re.match(r"^\d+\.\d+\.\d+\.\d+$", g["host"] or ""):
            errs.append(f"{rt['label']}: Subdomains brauchen einen DNS-Namen als Hostname, keine IP-Adresse")
    for c in custom_solutions(cfg):
        if not re.match(r"^[a-z0-9][a-z0-9_.\-/:@]*$", c.get("image", "")):
            errs.append(f"Eigene Lösung {c['id']}: ungültiges Image")
    for t in solution_conf(cfg, "n8n")["settings"].get("tools") or [] if solution_conf(cfg, "n8n")["enabled"] else []:
        if t.get("name") and not re.match(r"^https?://", t.get("url") or ""):
            errs.append(f"n8n-Werkzeug „{t['name']}“: MCP-Adresse des Workflows angeben (Production URL des MCP Server Trigger).")
    if solution_conf(cfg, "docuware")["enabled"]:
        dw = solution_conf(cfg, "docuware")["settings"]
        if not re.search(r"(?i)^https?://.+/docuware/platform", dw.get("url") or ""):
            errs.append("DocuWare: Adresse der Platform angeben, z. B. https://dms.domain.local/DocuWare/Platform.")
        if (dw.get("ca_pem") or "").strip():
            try:
                ssl.create_default_context().load_verify_locations(cadata=dw["ca_pem"].strip())
            except (ssl.SSLError, ValueError) as e:
                errs.append(f"DocuWare: Zertifikat nicht lesbar, nur PEM (Base64) einfügen ({e}).")
        if dw.get("auth", "oauth") == "oauth":
            if not (dw.get("client_id") and dw.get("client_secret")):
                errs.append("DocuWare: Client-ID und Client-Secret der App-Registrierung eintragen "
                            "(DocuWare-Konfiguration → Integrationen → App-Registrierung, Typ Webanwendung).")
            if not webui_url(cfg).startswith("https://"):
                errs.append("DocuWare mit App-Registrierung: braucht HTTPS für Open WebUI (Umleitung nach der Anmeldung).")
        elif not (dw.get("user") and dw.get("password")):
            errs.append("DocuWare: vertrauenswürdigen Anwendungsbenutzer und Kennwort eintragen.")
    if solution_conf(cfg, "m365")["enabled"]:
        a = m365_app(cfg)
        if g["access"] not in ("acme", "cert", "proxy") or not webui_url(cfg).startswith("https://"):
            errs.append("Microsoft 365: braucht HTTPS mit einem vertrauenswürdigen Zertifikat (Zugriff „Let’s Encrypt“, "
                        "„eigenes Zertifikat“ oder „hinter eigenem Reverse Proxy“); Entra erlaubt keine andere Umleitung.")
        if not (a["tenant"] and a["client_id"] and a["client_secret"]):
            errs.append("Microsoft 365: Tenant, Client-ID und Geheimnis eintragen (eigene App oder die der Anmeldung).")
        if not m365_areas(cfg):
            errs.append("Microsoft 365: mindestens einen Bereich (Mail, Kalender, Dateien) wählen.")
    if r["ocr"] not in ("auto", "force", "off"):
        errs.append("Unbekannte OCR-Einstellung.")
    if not (1 <= int(r["top_k"]) <= 50):
        errs.append("Top K zwischen 1 und 50.")
    return errs


# --------------------------------------------------------------------------
# Rendering: config.json -> stack/compose.yaml + stack/caddy/Caddyfile
# --------------------------------------------------------------------------

def _yaml_scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    # JSON strings are valid YAML; "$" is escaped for docker compose
    return json.dumps(str(v).replace("$", "$$"), ensure_ascii=False)


def to_yaml(obj, indent: int = 0) -> str:
    pad = "  " * indent
    lines = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = k if re.match(r"^[A-Za-z0-9_.\-]+$", k) else json.dumps(k)
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{key}:")
                lines.append(to_yaml(v, indent + 1))
            elif isinstance(v, dict):
                lines.append(f"{pad}{key}: {{}}")
            elif isinstance(v, list):
                lines.append(f"{pad}{key}: []")
            else:
                lines.append(f"{pad}{key}: {_yaml_scalar(v)}")
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, dict):
                inner = to_yaml(v, indent + 1).lstrip()
                lines.append(f"{pad}- {inner}")
            else:
                lines.append(f"{pad}- {_yaml_scalar(v)}")
    return "\n".join(lines)


def webui_url(cfg: dict) -> str:
    g = cfg["general"]
    host = g["host"] or "localhost"
    if g["access"] in ("internal", "acme", "cert"):
        port = int(g["https_port"])
        return f"https://{host}" + ("" if port == 443 else f":{port}")
    if g["access"] == "proxy":
        return f"https://{host}"  # TLS is done by the proxy in front
    port = int(g["http_port"])
    return f"http://{host}" + ("" if port == 80 else f":{port}")


CERT_DIR = STACK / "caddy" / "certs"  # own certificate (PEM), mounted into Caddy as /certs


SYSTEM_CA = Path("/etc/ssl/certs/ca-certificates.crt")  # Alpine, current Mozilla list
CA_BUNDLE = STACK / "caddy" / "ca-bundle.pem"         # for Open WebUI's calls to its own address


def ca_bundle_text(cfg: dict) -> str:
    """With an own certificate: today's public CAs plus the CA certificates of the uploaded chain. Open WebUI
    calls its own https address (sign-in of MCP tools); its image trusts an older CA list, in which newer
    roots (e.g. SwissSign 2022) are missing. '' when not needed."""
    internal = cfg["general"].get("internal_ca") or ""
    dw = solution_conf(cfg, "docuware")
    if dw.get("enabled") and (dw["settings"].get("ca_pem") or "").strip():
        # with the app registration Open WebUI itself talks to DocuWare: the certificate given on the
        # DocuWare card counts for it too
        internal = internal + "\n" + dw["settings"]["ca_pem"]
    chain = False
    if cfg["general"]["access"] == "cert" and (CERT_DIR / "cert.pem").exists():
        chain = len(re.findall(r"-----BEGIN CERTIFICATE-----", (CERT_DIR / "cert.pem").read_text(errors="replace"))) > 1
    if not SYSTEM_CA.exists() or not (chain or internal.strip()):
        return ""  # the public list of the image has to do
    return trust_bundle(internal)


def trust_bundle(extra: str = "") -> str:
    """CA list for Formica's own services that call company servers (DocuWare): today's public CAs (the
    Python images trust an older list, without e.g. SwissSign 2022), the CA certificates of the uploaded
    company certificate (its intermediates help when a server sends an incomplete chain) and own CAs."""
    parts = [SYSTEM_CA.read_text()] if SYSTEM_CA.exists() else []
    if (CERT_DIR / "cert.pem").exists():
        pems = re.findall(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----",
                          (CERT_DIR / "cert.pem").read_text(errors="replace"), re.S)
        if len(pems) > 1:
            parts.append("# Kette des eigenen Zertifikats (Formica)\n" + "\n".join(pems[1:]))
    if (extra or "").strip():
        parts.append("# Eigene Zertifizierungsstellen (Formica)\n" + extra.strip())
    return "\n".join(parts) + "\n" if parts else ""


def cert_info() -> dict | None:
    """Names, expiry and issuer of the uploaded certificate (openssl), or None."""
    crt = CERT_DIR / "cert.pem"
    if not crt.exists() or not (CERT_DIR / "key.pem").exists():
        return None
    try:
        r = subprocess.run(["openssl", "x509", "-in", str(crt), "-noout", "-enddate", "-subject", "-issuer",
                            "-ext", "subjectAltName", "-nameopt", "RFC2253"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    out = r.stdout
    names = re.findall(r"DNS:([^,\s]+)", out)
    cn = re.search(r"^subject=.*?CN=([^,\n]+)", out, re.M)
    if not names and cn:
        names = [cn.group(1)]
    end = re.search(r"notAfter=(.+)", out)
    exp = 0
    if end:
        try:
            exp = int(time.mktime(time.strptime(end.group(1).strip().replace(" GMT", ""), "%b %d %H:%M:%S %Y")))
        except ValueError:
            pass
    issuer = re.search(r"^issuer=.*?CN=([^,\n]+)", out, re.M)
    return {"names": names, "expires": exp, "issuer": issuer.group(1) if issuer else "",
            "days": int((exp - time.time()) / 86400) if exp else None}


def cert_covers(ci: dict, host: str) -> bool:
    host = host.lower()
    for n in ci["names"]:
        n = n.lower()
        if n == host or (n.startswith("*.") and host.count(".") == n.count(".") and host.endswith(n[1:])):
            return True
    return False


def install_cert(cert_pem: bytes, key_pem: bytes) -> dict:
    """Checks a certificate (with its chain) and its key and stores them for Caddy.
    A .pfx/.p12 is converted first (see /api/cert)."""
    tmp = CERT_DIR.with_name("certs.new")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    (tmp / "cert.pem").write_bytes(cert_pem)
    (tmp / "key.pem").write_bytes(key_pem)
    os.chmod(tmp / "key.pem", 0o600)

    def pub(args: list) -> str:
        r = subprocess.run(["openssl", *args, "-pubout"], capture_output=True, text=True, timeout=10)
        if r.returncode:
            raise ValueError(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "openssl")
        return r.stdout

    try:
        c = subprocess.run(["openssl", "x509", "-in", str(tmp / "cert.pem"), "-noout", "-pubkey"],
                           capture_output=True, text=True, timeout=10)
        if c.returncode:
            raise ValueError("Das Zertifikat ist kein PEM-Zertifikat.")
        k = pub(["pkey", "-in", str(tmp / "key.pem")])
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError(f"Schlüssel nicht lesbar (verschlüsselt oder kein PEM?): {e}") if "PEM-Zertifikat" not in str(e) else e
    if c.stdout.strip() != k.strip():
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError("Schlüssel und Zertifikat passen nicht zusammen.")
    shutil.rmtree(CERT_DIR, ignore_errors=True)
    tmp.rename(CERT_DIR)
    os.chmod(CERT_DIR, 0o755)
    os.chmod(CERT_DIR / "key.pem", 0o644)  # Caddy runs as root in its container; the stack dir is root-only
    return cert_info() or {}


# Microsoft 365 through ms-365-mcp-server: Open WebUI is its OAuth client, each user signs in with Entra
# and every call runs with that user's delegated, read-only Graph permissions. The server is reachable
# for browsers under M365_PATH next to Open WebUI (sign-in), for Open WebUI internally at m365:3000.
M365_PATH = "/formica-m365"
M365_ID = "m365"  # Open WebUI's tool server id; its OAuth client is "mcp:m365"
M365_TOOLS = {
    "mail": r"list-mail|get-mail|list-shared-mailbox-attachments|get-shared-mailbox-attachment|get-mailbox-settings",
    "calendar": r"list-calendar|get-calendar|calendar-view|list-calendars|get-specific-calendar-view",
    # (list|get)- in front: the pattern is anchored at the start of the tool name (up to 0.9.10 the
    # SharePoint site tools were missing because of that)
    "files": r"list-drives|get-drive|search-onedrive|list-folder-files"
             r"|(list|get)-sharepoint-site(s)?(-drive|-item|-list|-by-path|$)|search-sharepoint",
    # writing, guarded by m365guard: drafts always, sending only to the user himself
    "mail_write": r"send-mail$|send-draft-message$|update-mail-message$|create-draft-email$"
                  r"|create-reply-draft$|create-reply-all-draft$|create-forward-draft$",
}
M365_PERMISSIONS = {  # delegated Graph permissions the tools above need (ms-365-mcp-server --list-permissions)
    "mail": ["Mail.Read", "Mail.Read.Shared", "MailboxSettings.Read"],
    "calendar": ["Calendars.Read", "Calendars.Read.Shared", "Group.Read.All"],
    "files": ["Files.Read", "Sites.Read.All"],
    "mail_write": ["Mail.ReadWrite", "Mail.Send"],
}


def m365_app(cfg: dict) -> dict:
    st = solution_conf(cfg, "m365")["settings"]
    u = cfg["users"]
    own = st.get("client_id")
    return {"tenant": (st.get("tenant") if own else u.get("sso_tenant") or cfg["sso"].get("tenant")) or "",
            "client_id": own or u.get("sso_client_id") or cfg["sso"].get("client_id") or "",
            "client_secret": (st.get("client_secret") if own else
                              u.get("sso_client_secret") or cfg["sso"].get("client_secret")) or ""}


def m365_areas(cfg: dict) -> list[str]:
    st = solution_conf(cfg, "m365")["settings"]
    areas = [a for a in ("mail", "calendar", "files") if st.get(a, True)]
    if "mail" in areas and st.get("mail_write"):
        areas.append("mail_write")
    return areas


def m365_redirect(cfg: dict) -> str:
    return webui_url(cfg) + f"/oauth/clients/mcp:{M365_ID}/callback"


OWUI_GROUPS = HOME / "owui-groups.json"  # Open WebUI group name -> id, read by groups_sync


def owui_groups() -> dict:
    try:
        return json.loads(OWUI_GROUPS.read_text())
    except (OSError, ValueError):
        return {}


def n8n_tools(cfg: dict) -> list[dict]:
    """The n8n workflows offered as tools: only complete entries, with the address Open WebUI uses."""
    out = []
    for i, t in enumerate(solution_conf(cfg, "n8n")["settings"].get("tools") or []):
        url = (t.get("url") or "").strip()
        if not url or not t.get("name"):
            continue
        p = urllib.parse.urlparse(url)
        if p.path.startswith(("/mcp/", "/mcp-test/")) and (p.hostname or "") in (
                sub_host(cfg, "n8n"), cfg["general"]["host"], "localhost", "n8n"):
            # this server's n8n: inside the network, not through the proxy
            url = "http://n8n:5678" + p.path
        groups = [g.strip() for g in (t.get("groups") or "").split(",") if g.strip()]
        out.append({"id": f"n8n-{i + 1}", "name": t["name"].strip(), "url": url, "key": t.get("key") or "",
                    "desc": (t.get("desc") or "").strip(), "groups": groups})
    return out


def split_groups(text: str) -> list[str]:
    return [g.strip() for g in (text or "").split(",") if g.strip()]


# Open Terminal: package sources it may reach with internet "packages" (everything else, the LAN included, is blocked)
TERMINAL_PACKAGE_DOMAINS = ("pypi.org,files.pythonhosted.org,registry.npmjs.org,deb.debian.org,"
                            "security.debian.org,github.com,codeload.github.com,objects.githubusercontent.com,"
                            # downloads of GitHub releases (since 2025 no longer objects.githubusercontent.com)
                            "release-assets.githubusercontent.com")


def terminal_groups(cfg: dict) -> list[str]:
    t = solution_conf(cfg, "terminal")
    return split_groups(t["settings"].get("groups")) if t["enabled"] else []


def group_grants(groups: list[str]) -> list[dict]:
    """Read access for these Open WebUI groups; unknown groups give nobody access (only admins)."""
    ids = owui_groups()
    return [{"principal_type": "group", "principal_id": ids[g], "permission": "read"} for g in groups if g in ids]


def n8n_grants(groups: list[str]) -> list[dict]:
    if not groups:
        return [{"principal_type": "user", "principal_id": "*", "permission": "read"}]
    ids = owui_groups()
    # unknown groups give nobody access (only admins see the tool) until they exist in Open WebUI
    return [{"principal_type": "group", "principal_id": ids[g], "permission": "read"} for g in groups if g in ids]


M365_STATE = HOME / "m365.json"


def m365_state() -> dict:
    try:
        return json.loads(M365_STATE.read_text())
    except (OSError, ValueError):
        return {}


def m365_key(cfg: dict) -> str:
    """What the stored OAuth registration in Open WebUI depends on: changes mean registering again."""
    a = m365_app(cfg)
    # the scopes belong to the registration too: with mail_write on, Open WebUI must ask for Mail.ReadWrite/Send
    areas = ",".join(sorted(m365_areas(cfg)))
    return hashlib.sha256(f"{webui_url(cfg)}|{a['tenant']}|{a['client_id']}|{areas}".encode()).hexdigest()[:16]


def openui_local(cfg: dict) -> bool:
    """Serve the OpenUI renderer from this server (no CDN). Needs HTTPS: the tool only loads https sources."""
    gu = solution_conf(cfg, "genui")
    return gu["enabled"] and gu["settings"].get("source", "local") == "local" and webui_url(cfg).startswith("https://")


def openui_base(cfg: dict) -> str:
    if openui_local(cfg):
        return webui_url(cfg) + OPENUI["path"]
    return f"https://cdn.jsdelivr.net/npm/@openuidev/browser-bundle@{OPENUI['version']}"


def render_caddyfile(cfg: dict) -> str:
    g = cfg["general"]
    handles = []
    if "files" in enabled_services(cfg):  # downloads of "Dateien erzeugen"
        handles.append("handle_path /formica-files/* {\n\t\treverse_proxy files:8000\n\t}")
    hm = solution_conf(cfg, "hermes")
    if hm["enabled"] and hm["settings"].get("mode", "deploy") == "deploy":
        # files Hermes made (pictures, documents): the bridge serves them under signed links
        handles.append("handle /formica-hermes/media/* {\n\t\turi strip_prefix /formica-hermes\n"
                       "\t\treverse_proxy hermes-bridge:8650\n\t}")
        if hermes_agent_api(cfg):  # Hermes for Claude Code, OpenCode & co. (sign-in: Open WebUI key)
            handles.append("handle /formica-hermes/mcp {\n\t\trewrite * /agent/mcp\n"
                           "\t\treverse_proxy hermes-bridge:8650 {\n\t\t\tflush_interval -1\n\t\t}\n\t}")
        if hermes_connect(cfg):  # users' sign-in for Hermes' own DocuWare / Microsoft 365 connection
            handles.append("handle /formica-hermes/oauth/* {\n\t\turi strip_prefix /formica-hermes\n"
                           "\t\treverse_proxy hermes-bridge:8650\n\t}")
    if solution_conf(cfg, "m365")["enabled"]:
        # sign-in pages of the Microsoft 365 server for the browser, and its OAuth discovery (RFC 8414/9728)
        handles.append(f"handle {M365_PATH}/* {{\n\t\turi strip_prefix {M365_PATH}\n"
                       "\t\treverse_proxy m365:3000\n\t}")
        for wk in ("oauth-authorization-server", "oauth-protected-resource"):
            handles.append(f"handle /.well-known/{wk}{M365_PATH}* {{\n\t\trewrite * /.well-known/{wk}\n"
                           "\t\treverse_proxy m365:3000\n\t}")
    if "radar" in enabled_services(cfg):  # portal of the Ausschreibungs-Radar (sign-in via Open WebUI)
        handles.append("redir /radar /radar/")
        handles.append("handle /radar/* {\n\t\treverse_proxy radar:8000\n\t}")
    if openui_local(cfg):  # renderer of the OpenUI tool, loaded by the chat's sandboxed iframes
        handles.append(f"handle_path {OPENUI['path']}/* {{\n\t\troot * /srv/openui\n"
                       "\t\theader Cache-Control \"public, max-age=86400\"\n"
                       "\t\theader Access-Control-Allow-Origin \"*\"\n\t\tfile_server\n\t}")
    upstream = "reverse_proxy open-webui:8080" if not handles else \
        "\n\t".join(handles) + "\n\thandle {\n\t\treverse_proxy open-webui:8080\n\t}"
    glob = ["admin off"]
    if g["access"] in ("http", "proxy"):
        glob.append("auto_https off")
    if g["access"] == "proxy":
        ips = " ".join(re.split(r"[\s,;]+", g["trusted_proxies"].strip()))
        glob.append(f"servers {{\n\t\ttrusted_proxies static {ips}\n\t\tclient_ip_headers X-Forwarded-For\n\t}}")
    if g["access"] == "acme" and g["acme_email"]:
        glob.append(f"email {g['acme_email']}")
    if g["access"] == "cert":
        glob.append("auto_https disable_certs")  # own certificate: never ask a CA, keep the HTTPS redirect
    dns = g["access"] == "acme" and g.get("acme_challenge") == "dns"
    # DNS-01: Caddy writes the TXT record through the provider's API; public resolvers for the
    # check, because an internal DNS (split-brain) would not show the record
    tls_dns = (f"\ttls {{\n\t\tdns {g.get('dns_provider') or 'hetzner'} {{env.FORMICA_DNS_TOKEN}}\n"
               f"\t\tpropagation_delay 30s\n\t\tresolvers 1.1.1.1 9.9.9.9\n\t}}\n") if dns else ""
    head = "{\n" + "".join(f"\t{x}\n" for x in glob) + "}\n\n"
    if g["access"] in ("http", "proxy"):
        site = f":80 {{\n\t{upstream}\n}}\n"
    elif g["access"] == "internal":
        site = f"{g['host']} {{\n\ttls internal\n\t{upstream}\n}}\n"
    elif g["access"] == "cert":
        site = f"{g['host']} {{\n\ttls /certs/cert.pem /certs/key.pem\n\t{upstream}\n}}\n"
    else:
        site = f"{g['host']} {{\n{tls_dns}\t{upstream}\n}}\n"
    for rt in web_routes(cfg):
        up = f"reverse_proxy {rt['upstream']}"
        if rt["type"] == "port":
            p = int(rt["port"])
            addr = f":{p}" if g["access"] in ("http", "proxy") else f"{g['host']}:{p}"
        else:
            name = sub_host(cfg, rt["sub"])
            addr = f"http://{name}" if g["access"] in ("http", "proxy") else name
        tls = "\ttls internal\n" if g["access"] == "internal" else \
            "\ttls /certs/cert.pem /certs/key.pem\n" if g["access"] == "cert" else tls_dns
        site += f"\n# {rt['label']}\n{addr} {{\n{tls}\t{up}\n}}\n"
    for port, origin in hermes_relays(cfg)[1]:
        # only Hermes' internal network reaches this port (not published on the host)
        site += (f"\n# Hermes: Weg nach außen zu {origin}\nhttp://:{port} {{\n\treverse_proxy {origin} {{\n"
                 "\t\theader_up Host {upstream_hostport}\n\t\tflush_interval -1\n\t}\n}\n")
    return "# Erzeugt von Formica. Änderungen bitte in der Formica-Oberfläche.\n" + head + site


def hermes_model(cfg: dict) -> str:
    """The MyrmidLM model Hermes works with: its setting, else the chat's task model."""
    hs = solution_conf(cfg, "hermes")["settings"]
    return (hs.get("model") or cfg["chat"].get("task_model") or "").strip()


def hindsight_endpoint(cfg: dict) -> tuple[str, str]:
    """(API URL, key) of Hindsight for Hermes, or ('', '') when the solution is off."""
    hc = solution_conf(cfg, "hindsight")
    if not hc["enabled"]:
        return "", ""
    st = hc["settings"]
    if st.get("mode") == "connect":
        return (st.get("url") or "").rstrip("/"), st.get("key") or ""
    return "http://hindsight:8888", cfg["secrets"]["hindsight_key"]


def hs_parallel(st: dict) -> int:
    try:
        return max(1, min(32, int(st.get("parallel") or 2)))
    except (TypeError, ValueError):
        return 2


def hindsight_services(cfg: dict) -> dict:
    """Hindsight (Vectorize) with its own PostgreSQL + pgvector. Language model and
    embeddings come from MyrmidLM / Formica, so it needs no API key of its own."""
    s, b = cfg["secrets"], cfg["backend"]
    st = solution_conf(cfg, "hindsight")["settings"]
    emb_url, emb_key, emb_model = embedding_endpoint(cfg)
    return {
        "hindsight-db": {
            "image": IMAGES["hindsight-db"], "restart": "unless-stopped",
            "environment": {"POSTGRES_USER": "hindsight", "POSTGRES_PASSWORD": s["hindsight_db"],
                            "POSTGRES_DB": "hindsight"},
            "volumes": ["hindsight_db:/var/lib/postgresql/data"],
            "healthcheck": {"test": ["CMD-SHELL", "pg_isready -U hindsight -d hindsight"],
                            "interval": "10s", "timeout": "5s", "retries": 10},
            "networks": ["formica"]},
        "hindsight": {
            "image": IMAGES["hindsight"], "restart": "unless-stopped", "stop_grace_period": "75s",
            "depends_on": {"hindsight-db": {"condition": "service_healthy"}},
            "environment": {
                "HINDSIGHT_API_DATABASE_URL": f"postgresql://hindsight:{s['hindsight_db']}@hindsight-db:5432/hindsight",
                "HINDSIGHT_API_LLM_PROVIDER": "openai", "HINDSIGHT_API_LLM_BASE_URL": b["url"],
                "HINDSIGHT_API_LLM_API_KEY": b["key"] or "none",
                "HINDSIGHT_API_LLM_MODEL": (st.get("model") or hermes_model(cfg) or "").strip(),
                "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "openai", "HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL": emb_url,
                "HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY": emb_key, "HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL": emb_model,
                "HINDSIGHT_API_EMBEDDINGS_OPENAI_BATCH_SIZE": "16",
                "HINDSIGHT_API_RERANKER_PROVIDER": st.get("reranker") or "local",
                "HINDSIGHT_API_TENANT_EXTENSION": "hindsight_api.extensions.builtin.tenant:ApiKeyTenantExtension",
                "HINDSIGHT_API_TENANT_API_KEY": s["hindsight_key"],
                "HINDSIGHT_CP_DATAPLANE_API_KEY": s["hindsight_key"], "HINDSIGHT_CP_ACCESS_KEY": s["hindsight_ui"],
                "HINDSIGHT_API_MODEL_INIT_TIMEOUT": "900",
                # Hindsight assumes a cloud provider (32 requests at once, 2-minute timeout): on a local cluster
                # that fills every slot of the models and starves the chat and Hermes
                "HINDSIGHT_API_LLM_MAX_CONCURRENT": str(hs_parallel(st)),
                "HINDSIGHT_API_RETAIN_LLM_MAX_CONCURRENT": str(max(1, hs_parallel(st) // 2)),
                "HINDSIGHT_API_CONSOLIDATION_LLM_MAX_CONCURRENT": "1",
                "HINDSIGHT_API_LLM_TIMEOUT": "300",
                # extracting facts and consolidating is routine work: long thinking only costs time
                "HINDSIGHT_API_LLM_REASONING_EFFORT": "low"},
            "volumes": ["hindsight_cache:/home/hindsight/.cache"], "networks": ["formica"]},
    }


GUARD_ENTITIES = ["PERSON", "LOCATION", "ORGANIZATION", "EMAIL_ADDRESS", "PHONE_NUMBER", "IBAN_CODE", "CREDIT_CARD",
                  "IP_ADDRESS", "DE_TAX_ID", "DE_VAT_ID", "DE_ID_CARD", "DE_SOCIAL_SECURITY", "DATE_OF_BIRTH", "URL"]
GUARD_MODES = ("off", "report", "mask", "block")


def guard_service(cfg: dict) -> dict:
    """The check service (Presidio): for Open WebUI's filter inside the network, and on a port of this server
    for MyrmidLM's check hook when that is switched on."""
    st = solution_conf(cfg, "guard")["settings"]
    svc = {
        "build": {"context": str(HOME / "app" / "services" / "guard")},
        "image": IMAGES["guard"], "restart": "unless-stopped",
        "environment": {"GUARD_KEY": cfg["secrets"]["guard_key"],
                        "GUARD_ENTITIES": st.get("entities") or "",
                        "GUARD_THRESHOLD": str(st.get("threshold") or 0.6),
                        "GUARD_ALLOW": st.get("allow") or "",
                        "GUARD_INJECTION": "1" if st.get("injection", True) else "0",
                        "GUARD_INJECTION_PATTERNS": st.get("patterns") or ""},
        "networks": ["formica"],
        "deploy": {"resources": {"limits": {"memory": "1536m"}}},
    }
    if st.get("myrmid"):
        svc["ports"] = [f"{int(st.get('port') or 8096)}:8000"]
    return svc


def guard_myrmid_url(cfg: dict) -> str:
    st = solution_conf(cfg, "guard")["settings"]
    if not st.get("myrmid"):
        return ""
    return f"http://{cfg['general']['host'] or '<server>'}:{int(st.get('port') or 8096)}/check"


def langfuse_url(cfg: dict) -> str:
    rt = next((r for r in web_routes(cfg) if r["id"] == "langfuse"), None)
    return route_url(cfg, rt) if rt else "http://localhost:3300"


def langfuse_admin_email(cfg: dict) -> str:
    st = solution_conf(cfg, "langfuse")["settings"]
    first = next((a.get("email") for a in cfg.get("admins") or [] if a.get("email")), "")
    return (st.get("admin_email") or first or "admin@formica.local").strip()


def langfuse_services(cfg: dict) -> dict:
    """Langfuse v4 as in Langfuse's own docker-compose.yml: web, worker, PostgreSQL, ClickHouse, Redis and MinIO
    (bucket "langfuse"), all only inside Formica's network; the web interface through Caddy. Organisation,
    project, API keys and the first user are created on the first start (headless initialisation)."""
    s = cfg["secrets"]
    env = {
        "NEXTAUTH_URL": langfuse_url(cfg),
        "DATABASE_URL": f"postgresql://langfuse:{s['langfuse_db']}@langfuse-db:5432/langfuse",
        "SALT": s["langfuse_salt"], "ENCRYPTION_KEY": s["langfuse_enc"],
        "TELEMETRY_ENABLED": "false", "LANGFUSE_ENABLE_EXPERIMENTAL_FEATURES": "false",
        "CLICKHOUSE_MIGRATION_URL": "clickhouse://langfuse-clickhouse:9000",
        "CLICKHOUSE_URL": "http://langfuse-clickhouse:8123",
        "CLICKHOUSE_USER": "clickhouse", "CLICKHOUSE_PASSWORD": s["langfuse_ch"],
        "CLICKHOUSE_CLUSTER_ENABLED": "false",
        "REDIS_HOST": "langfuse-redis", "REDIS_PORT": "6379", "REDIS_AUTH": s["langfuse_redis"],
    }
    for kind, prefix in (("EVENT", "events/"), ("MEDIA", "media/")):
        env.update({f"LANGFUSE_S3_{kind}_UPLOAD_BUCKET": "langfuse", f"LANGFUSE_S3_{kind}_UPLOAD_REGION": "auto",
                    f"LANGFUSE_S3_{kind}_UPLOAD_ACCESS_KEY_ID": "minio",
                    f"LANGFUSE_S3_{kind}_UPLOAD_SECRET_ACCESS_KEY": s["langfuse_minio"],
                    f"LANGFUSE_S3_{kind}_UPLOAD_ENDPOINT": "http://langfuse-minio:9000",
                    f"LANGFUSE_S3_{kind}_UPLOAD_FORCE_PATH_STYLE": "true", f"LANGFUSE_S3_{kind}_UPLOAD_PREFIX": prefix})
    deps = {n: {"condition": "service_healthy"} for n in ("langfuse-db", "langfuse-clickhouse", "langfuse-redis",
                                                          "langfuse-minio")}
    web_env = {**env, "NEXTAUTH_SECRET": s["langfuse_auth"],
               "LANGFUSE_S3_MEDIA_UPLOAD_INTERNAL_ENDPOINT": "http://langfuse-minio:9000",
               "LANGFUSE_INIT_ORG_ID": "formica", "LANGFUSE_INIT_ORG_NAME": cfg["general"].get("name") or "Formica",
               "LANGFUSE_INIT_PROJECT_ID": "formica", "LANGFUSE_INIT_PROJECT_NAME": "Open WebUI",
               "LANGFUSE_INIT_PROJECT_PUBLIC_KEY": s["langfuse_pk"], "LANGFUSE_INIT_PROJECT_SECRET_KEY": s["langfuse_sk"],
               "LANGFUSE_INIT_USER_EMAIL": langfuse_admin_email(cfg), "LANGFUSE_INIT_USER_NAME": "Formica",
               "LANGFUSE_INIT_USER_PASSWORD": s["langfuse_admin"],
               # no self-service sign-up: further users are invited from inside Langfuse
               "AUTH_DISABLE_SIGNUP": "true"}
    return {
        "langfuse-db": {
            "image": IMAGES["langfuse-db"], "restart": "unless-stopped",
            "environment": {"POSTGRES_USER": "langfuse", "POSTGRES_PASSWORD": s["langfuse_db"], "POSTGRES_DB": "langfuse",
                            "TZ": "UTC", "PGTZ": "UTC"},
            "volumes": ["langfuse_db:/var/lib/postgresql/data"],
            "healthcheck": {"test": ["CMD-SHELL", "pg_isready -U langfuse -d langfuse"], "interval": "5s",
                            "timeout": "3s", "retries": 20},
            "networks": ["formica"]},
        "langfuse-clickhouse": {
            "image": IMAGES["langfuse-clickhouse"], "restart": "unless-stopped", "user": "101:101",
            "environment": {"CLICKHOUSE_DB": "default", "CLICKHOUSE_USER": "clickhouse",
                            "CLICKHOUSE_PASSWORD": s["langfuse_ch"]},
            "volumes": ["langfuse_clickhouse:/var/lib/clickhouse", "langfuse_clickhouse_logs:/var/log/clickhouse-server"],
            "healthcheck": {"test": ["CMD-SHELL", "wget --no-verbose --tries=1 --spider http://localhost:8123/ping || exit 1"],
                            "interval": "5s", "timeout": "5s", "retries": 20, "start_period": "5s"},
            "networks": ["formica"]},
        "langfuse-redis": {
            "image": IMAGES["langfuse-redis"], "restart": "unless-stopped",
            "command": ["--requirepass", s["langfuse_redis"], "--maxmemory-policy", "noeviction"],
            "volumes": ["langfuse_redis:/data"],
            "healthcheck": {"test": ["CMD", "redis-cli", "-a", s["langfuse_redis"], "--no-auth-warning", "ping"],
                            "interval": "3s", "timeout": "10s", "retries": 20},
            "networks": ["formica"]},
        "langfuse-minio": {
            "image": IMAGES["langfuse-minio"], "restart": "unless-stopped", "entrypoint": "sh",
            "command": ["-c", 'mkdir -p /data/langfuse && minio server --address ":9000" --console-address ":9001" /data'],
            "environment": {"MINIO_ROOT_USER": "minio", "MINIO_ROOT_PASSWORD": s["langfuse_minio"]},
            "volumes": ["langfuse_minio:/data"],
            "healthcheck": {"test": ["CMD", "mc", "ready", "local"], "interval": "2s", "timeout": "5s", "retries": 20,
                            "start_period": "2s"},
            "networks": ["formica"]},
        "langfuse-worker": {
            "image": IMAGES["langfuse-worker"], "restart": "unless-stopped", "depends_on": deps,
            "environment": env, "networks": ["formica"]},
        "langfuse-web": {
            "image": IMAGES["langfuse-web"], "restart": "unless-stopped", "depends_on": deps,
            "environment": web_env, "networks": ["formica"]},
    }


INFRA_TYPES = {"proxmox": "Proxmox VE", "grafana": "Grafana", "librenms": "LibreNMS", "forgejo": "Forgejo"}
INFRA_DIR = STACK / "infra"


def infra_connections(cfg: dict) -> list[dict]:
    return [c for c in solution_conf(cfg, "infra")["settings"].get("connections") or [] if isinstance(c, dict)]


def infra_write_config(cfg: dict) -> None:
    """The hub's connections with their tokens: a file only the hub reads (never in the compose file)."""
    internal = cfg["general"].get("internal_ca") or ""
    conns = []
    for c in infra_connections(cfg):
        own = (c.get("ca_pem") or "").strip()
        conns.append({**{k: c.get(k) for k in ("id", "type", "name", "url", "token", "enabled")},
                      "verify_tls": c.get("verify_tls", True),
                      "ca_pem": trust_bundle((own + "\n" + internal).strip()) if (own or internal) else "",
                      "groups": [g.lower() for g in split_groups(c.get("groups") or "")]})
    (INFRA_DIR / "config").mkdir(parents=True, exist_ok=True)
    (INFRA_DIR / "log").mkdir(parents=True, exist_ok=True)
    path = INFRA_DIR / "config" / "connections.json"
    text = json.dumps({"connections": conns}, ensure_ascii=False, indent=1)
    if not path.exists() or path.read_text() != text:
        path.write_text(text)  # in place: mounted into the hub
    os.chmod(path, 0o600)
    if not (INFRA_DIR / "config" / "access.json").exists():
        (INFRA_DIR / "config" / "access.json").write_text('{"users": {}}\n')


def infra_access(log=None) -> bool:
    """Who may use the hub: admins and members of its groups (inherited ones too), with their groups for the
    connections that have groups of their own."""
    cfg = load_config()
    ic = solution_conf(cfg, "infra")
    if not ic["enabled"]:
        return True
    allowed = {g.lower() for g in split_groups(ic["settings"].get("groups") or "")}
    code, out = run(compose_cmd("exec", "-T", "postgres", "psql", "-U", "openwebui", "-d", "openwebui",
                                "-At", "-F", "\t", "-c", RADAR_ACCESS_SQL), timeout=30)
    if code != 0:
        (log or print)("Infrastruktur, Zugriffe: Datenbank von Open WebUI nicht erreichbar: " + out.strip()[-200:])
        return True
    users = {}
    for ln in out.splitlines():
        f = ln.split("\t")
        if len(f) != 5:
            continue
        uid, role, name, email, groups = f
        gs = set(filter(None, groups.split("|")))
        if role == "admin" or gs & allowed:
            users[uid] = {"name": name, "email": email, "admin": role == "admin", "groups": sorted(gs)}
    path = INFRA_DIR / "config" / "access.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"users": users}, ensure_ascii=False, indent=1)
    if not path.exists() or path.read_text() != text:
        path.write_text(text)
        if log:
            log(f"Infrastruktur: {len(users)} Benutzer mit Zugriff")
    return True


def infra_service(cfg: dict) -> dict:
    infra_write_config(cfg)
    return {
        "image": IMAGES["infra"], "restart": "unless-stopped", "networks": ["formica"],
        "command": ["python3", "-u", "-I", "/app/server.py"],
        "volumes": [str(HOME / "app" / "services" / "infra") + ":/app:ro", "./infra/config:/config:ro",
                    "./infra/log:/log"],
        "environment": {"INFRA_MCP_KEY": cfg["secrets"]["infra_key"], "INFRA_JWT_SECRET": cfg["secrets"]["hermes_jwt"]},
        "read_only": True, "tmpfs": ["/tmp"],
        "deploy": {"resources": {"limits": {"memory": "256m"}}},
    }


_INFRA_TEST = r"""
import json, sys, urllib.request, os
req = urllib.request.Request("http://127.0.0.1:8000/test", data=sys.stdin.read().encode(), method="POST",
                             headers={"Authorization": "Bearer " + os.environ["INFRA_MCP_KEY"], "Content-Type": "application/json"})
try:
    print(urllib.request.urlopen(req, timeout=60).read().decode())
except Exception as e:
    print(json.dumps({"ok": False, "error": str(e)}))
"""


def infra_test(cfg: dict, cid: str) -> dict:
    c = next((x for x in infra_connections(cfg) if x.get("id") == cid), None)
    if not c:
        return {"ok": False, "error": "Verbindung unbekannt"}
    own = (c.get("ca_pem") or "").strip()
    internal = cfg["general"].get("internal_ca") or ""
    conn = {**c, "ca_pem": trust_bundle((own + "\n" + internal).strip()) if (own or internal) else "",
            "verify_tls": c.get("verify_tls", True)}
    try:
        p = subprocess.run(compose_cmd("exec", "-T", "infra", "python3", "-I", "-c", _INFRA_TEST),
                           input=json.dumps(conn), capture_output=True, text=True, timeout=90)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)}
    try:
        return json.loads((p.stdout.strip().splitlines() or ["{}"])[-1])
    except ValueError:
        return {"ok": False, "error": ((p.stdout + p.stderr).strip()[-300:] or "Infrastruktur-Dienst läuft nicht: erst „Übernehmen“")}


def infra_calls(limit: int = 200) -> list[dict]:
    out = []
    for f in (INFRA_DIR / "log" / "calls.jsonl", INFRA_DIR / "log" / "calls.jsonl.1"):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for ln in reversed(lines):
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
            if len(out) >= limit:
                return out
    return out


def image_api(cfg: dict) -> tuple[str, str, str] | None:
    """The OpenAI image endpoint of the "Bilder erzeugen" solution (base URL, key, model), for agents.
    MyrmidLM answers /v1/images/generations also when Open WebUI talks ComfyUI to it."""
    im = solution_conf(cfg, "images")
    if not im["enabled"]:
        return None
    ims = im["settings"]
    if ims.get("mode") == "backend":
        info = ims.get("backend_info") or {}
        return cfg["backend"]["url"], cfg["backend"]["key"] or "none", info.get("model") or "myrmid"
    if ims.get("mode") == "external":
        return normalize_backend_url(ims.get("url", "")), ims.get("key") or "none", ims.get("ext_model") or "dall-e-3"
    return "http://images:1234/v1", "none", ims.get("model") or "sd15"


HERMES_NET = "hermes"  # internal network (no way out) of Hermes when its internet is restricted
SANDBOX_IMAGE = "nousresearch/hermes-sandbox:desktop"  # Hermes' default: shell, Python, Node, browser inside
RELAY_PORT = 9101       # Caddy passes Hermes' upstreams outside Formica on from here on


def hermes_restricted(cfg: dict) -> str:
    """'' when Hermes may go anywhere, else 'packages' or 'none'."""
    hm = solution_conf(cfg, "hermes")
    if not hm["enabled"] or hm["settings"].get("mode", "deploy") != "deploy":
        return ""
    net = cfg["security"].get("hermes_net") or "packages"
    return "" if net == "all" else net


def hermes_upstreams(cfg: dict) -> dict:
    """The addresses Hermes needs (model, images, memory), by bridge setting."""
    hs = solution_conf(cfg, "hermes")["settings"]
    out = {"HB_LLM_URL": cfg["backend"]["url"]}
    img = image_api(cfg) if hs.get("images", "formica") == "formica" else None
    if img:
        out["HB_IMAGE_URL"] = img[0]
    hs_url, _k = hindsight_endpoint(cfg)
    if hs_url:
        out["HB_HINDSIGHT_URL"] = hs_url
    return out


def hermes_relays(cfg: dict) -> tuple[dict, list, set]:
    """With restricted internet: {setting: address through Caddy}, [(port, origin)], {internal services}.
    Formica's own services (no dot in the name) Hermes reaches directly on its internal network."""
    rewrite, relays, internal = {}, [], set()
    if not hermes_restricted(cfg):
        return rewrite, relays, internal
    ports: dict[str, int] = {}
    for key, url in hermes_upstreams(cfg).items():
        u = urllib.parse.urlsplit(url)
        if not u.hostname:
            continue
        if "." not in u.hostname and ":" not in u.hostname:
            internal.add(u.hostname)
            continue
        origin = f"{u.scheme}://{u.netloc}"
        if origin not in ports:
            ports[origin] = RELAY_PORT + len(ports)
            relays.append((ports[origin], origin))
        rewrite[key] = urllib.parse.urlunsplit(("http", f"caddy:{ports[origin]}", u.path, u.query, ""))
    return rewrite, relays, internal


def egress_denied(hours: int = 72) -> dict:
    """Destinations the Hermes egress proxy refused lately (from its log), for one-click release."""
    code, out = run(compose_cmd("logs", "--no-color", "--no-log-prefix", "--since", f"{hours}h", "hermes-egress"),
                    timeout=30)
    if code:
        return {"error": (out or "hermes-egress läuft nicht").strip()[-200:], "denied": []}
    seen: dict[str, dict] = {}
    for ln in out.splitlines():
        m = re.match(r"^(\S+ \S+) VERWEIGERT (\S+?)(?::\d+)? \((.*)\)\s*$", ln.strip())
        if not m:
            continue
        host = m.group(2).lower().strip("[]")
        if re.fullmatch(r"[\d.]+|[0-9a-f:]+", host):  # bare IPs: nothing to release by name
            continue
        e = seen.setdefault(host, {"host": host, "count": 0, "last": "", "why": m.group(3)})
        e["count"] += 1
        e["last"] = m.group(1)
        e["why"] = m.group(3)
    allowed = egress_domains(load_config()).split(",")
    rows = [e for e in seen.values() if not any(e["host"] == d or e["host"].endswith("." + d) for d in allowed)]
    return {"denied": sorted(rows, key=lambda e: e["last"], reverse=True)[:50]}


def egress_domains(cfg: dict) -> str:
    extra = [d.strip().lower() for d in (cfg["security"].get("hermes_domains") or "").split(",") if d.strip()]
    return ",".join([*TERMINAL_PACKAGE_DOMAINS.split(","), *extra])


def hermes_agent_api(cfg: dict) -> bool:
    """Hermes as an MCP tool for other agents (Claude Code, OpenCode), only with Formica's own per-user Hermes."""
    hm = solution_conf(cfg, "hermes")
    st = hm["settings"]
    return bool(hm["enabled"] and st.get("mode", "deploy") == "deploy" and st.get("users", "per_user") == "per_user"
                and st.get("agent_api"))


def hermes_agent_url(cfg: dict) -> str:
    return webui_url(cfg).rstrip("/") + "/formica-hermes/mcp"


def hermes_sandbox(cfg: dict) -> bool:
    """One work container per Hermes user (own Docker daemon), only with Formica's own Hermes."""
    hm = solution_conf(cfg, "hermes")
    return bool(hm["enabled"] and hm["settings"].get("mode", "deploy") == "deploy"
                and hm["settings"].get("sandbox") == "container")


def hermes_connect(cfg: dict) -> dict:
    """Hermes' own sign-ins to DocuWare and Microsoft 365 (bridge; one profile per user, Formica's Hermes)."""
    hm = solution_conf(cfg, "hermes")
    hs = hm["settings"]
    if not (hm["enabled"] and hs.get("mode", "deploy") == "deploy" and (hs.get("users") or "per_user") == "per_user"):
        return {}
    out = {}
    dw = solution_conf(cfg, "docuware")
    d = dw["settings"]
    if dw["enabled"] and d.get("auth", "oauth") == "oauth" and d.get("hermes_client_id") and d.get("hermes_client_secret"):
        out["docuware"] = {"client_id": d["hermes_client_id"], "client_secret": d["hermes_client_secret"],
                           "url": re.sub(r"(?i)(/docuware/platform).*$", r"\1", (d.get("url") or "").rstrip("/")),
                           "scope": DW_SCOPE, "upstream": "http://docuware:8000/mcp"}
    m = solution_conf(cfg, "m365")
    ms = m["settings"]
    if m["enabled"] and ms.get("hermes_client_id") and ms.get("hermes_client_secret") and m365_app(cfg)["tenant"]:
        perms = sorted({p for a in m365_areas(cfg) for p in M365_PERMISSIONS[a]})
        out["m365"] = {"client_id": ms["hermes_client_id"], "client_secret": ms["hermes_client_secret"],
                       "tenant": m365_app(cfg)["tenant"], "upstream": "http://m365guard:8000/mcp",
                       "scope": " ".join(["openid", "offline_access"] + [f"https://graph.microsoft.com/{p}" for p in perms])}
    return out


def hermes_redirect(cfg: dict, svc: str) -> str:
    return webui_url(cfg).rstrip("/") + f"/formica-hermes/oauth/{svc}/callback"


def hermes_services(cfg: dict, active: list) -> dict:
    """Hermes Agent (official image, one gateway for all profiles), its one-shot setup and
    the bridge from Open WebUI (one profile per user)."""
    s, b = cfg["secrets"], cfg["backend"]
    hs = solution_conf(cfg, "hermes")["settings"]
    deploy = hs.get("mode") != "connect"
    bridge_dir = str(HOME / "app" / "services" / "hermes-bridge")
    env = {**({"HB_AGENT_API": "1", "HB_AGENT_GROUPS": ",".join(split_groups(hs.get("agent_groups") or "")),
               "HB_PUBLIC_URL": webui_url(cfg).rstrip("/")} if hermes_agent_api(cfg) else {}),
           "HB_MODE": "deploy" if deploy else "connect", "HB_KEY": s["hermes_bridge_key"],
           "HB_JWT_SECRET": s["hermes_jwt"], "HB_MODEL_NAME": hs.get("name") or "Hermes",
           "HB_USERS": hs.get("users") or "per_user", "HB_TERMINAL": hs.get("terminal") or "admins",
           "HB_LLM_URL": b["url"], "HB_LLM_KEY": b["key"] or "none", "HB_LLM_MODEL": hermes_model(cfg),
           "HB_CONTEXT": str(hs.get("context") or ""), "HERMES_HOME": "/opt/data", "PYTHONUNBUFFERED": "1"}
    if "searxng" in active:
        env["HB_SEARXNG"] = "http://searxng:8080"
    hs_url, hs_key = hindsight_endpoint(cfg)
    if hs_url:
        env.update({"HB_HINDSIGHT_URL": hs_url, "HB_HINDSIGHT_KEY": hs_key})
    img = image_api(cfg) if hs.get("images", "formica") == "formica" else None
    if img:  # Hermes' image tool (OpenAI provider) on the same image source as Open WebUI
        env.update({"HB_IMAGE_URL": img[0], "HB_IMAGE_KEY": img[1], "HB_IMAGE_MODEL": img[2]})
    env["HB_IMAGES"] = hs.get("images", "formica")
    out = {}
    restricted = hermes_restricted(cfg)
    if deploy and restricted:
        env.update(hermes_relays(cfg)[0])  # model, images and memory through Caddy
    if deploy and "radar" in active and solution_conf(cfg, "radar")["settings"].get("chat_tool", True):
        # radar tools for Hermes through the bridge, which names the user (the radar checks his groups)
        env.update({"HB_RADAR_URL": "http://radar:8000", "HB_RADAR_KEY": s["radar_key"],
                    "HB_SELF_URL": "http://hermes-bridge:8650"})
    if deploy and "infra" in active and infra_connections(cfg) and \
            solution_conf(cfg, "infra")["settings"].get("hermes", True):
        # the infrastructure tools for Hermes through the bridge, which names the user (the hub checks his groups)
        env.update({"HB_INFRA_URL": "http://infra:8000", "HB_INFRA_KEY": s["infra_key"],
                    "HB_SELF_URL": "http://hermes-bridge:8650"})
    connect = hermes_connect(cfg) if deploy else {}
    if connect:
        env.update({"HB_CONNECT": json.dumps(connect), "HB_PUBLIC_URL": webui_url(cfg).rstrip("/"),
                    "HB_OWUI_URL": "http://open-webui:8080", "HB_TOKENS": "/tokens",
                    "HB_SELF_URL": "http://hermes-bridge:8650"})
        if ca_bundle_text(cfg):
            env["HB_CA"] = "/etc/formica/ca-bundle.pem"
    if deploy:
        env.update({"HB_HERMES_URL": "http://hermes:8642", "HB_HERMES_KEY": s["hermes_key"]})
        py = ["/opt/hermes/.venv/bin/python", "-I", "/bridge/bridge.py"]
        out["hermes-init"] = {
            "image": IMAGES["hermes"], "user": "0:0", "restart": "no", "entrypoint": py, "command": ["--init"],
            "environment": env, "volumes": ["hermes_data:/opt/data", f"{bridge_dir}:/bridge:ro"]
            + (["hermes_bridge_tokens:/tokens"] if connect else []),
            "networks": ["formica"]}
        deps = {"hermes-init": {"condition": "service_completed_successfully"}}
        if hs_url == "http://hindsight:8888":
            deps["hindsight"] = {"condition": "service_started"}
        out["hermes"] = {
            "image": IMAGES["hermes"], "restart": "unless-stopped", "command": ["gateway", "run"],
            # FORMICA_INIT changes with every setting "Hermes einrichten" writes (memory provider,
            # plugin, model, images): compose then restarts Hermes after it, so Hermes loads them
            "environment": {**({"SEARXNG_URL": env["HB_SEARXNG"]} if env.get("HB_SEARXNG") else {}),
                            "FORMICA_INIT": hashlib.sha256(json.dumps(env, sort_keys=True).encode())
                            .hexdigest()[:16]},
            "depends_on": deps,
            "volumes": ["hermes_data:/opt/data"], "networks": [HERMES_NET] if restricted else ["formica"]}
        if hermes_sandbox(cfg):
            # shell, code and file tools of every profile run in its own container in this daemon. Its data
            # volume is Hermes' at the same path, so the bind mounts Hermes asks for (the profile's
            # workspace) are valid there; nothing else of Hermes is visible in a work container.
            out["hermes-sandbox"] = {
                "image": IMAGES["hermes-sandbox"], "restart": "unless-stopped", "privileged": True,
                "hostname": "hermes-sandbox",
                "environment": {"DOCKER_TLS_CERTDIR": "/certs", "DOCKER_TLS_SAN": "DNS:hermes-sandbox"},
                "volumes": ["hermes_sandbox_lib:/var/lib/docker", "hermes_sandbox_certs:/certs",
                            "hermes_data:/opt/data"],
                "networks": [HERMES_NET] if restricted else ["formica"]}
            out["hermes"]["environment"].update({
                "DOCKER_HOST": "tcp://hermes-sandbox:2376", "DOCKER_TLS_VERIFY": "1",
                "DOCKER_CERT_PATH": "/certs/client",
                "TMPDIR": "/opt/data/tmp",  # temporary mounts (skills copy) must be visible to the daemon too
                # the image limits Hermes' file tools to /opt/data; with work containers they write /workspace
                "HERMES_WRITE_SAFE_ROOT": "/opt/data:/workspace"})
            out["hermes"]["volumes"].append("hermes_sandbox_certs:/certs:ro")
            out["hermes"]["depends_on"]["hermes-sandbox"] = {"condition": "service_started"}
            hs_ = solution_conf(cfg, "hermes")["settings"]
            env.update({"HB_SANDBOX": "container", "HB_SANDBOX_IMAGE": hs_.get("sandbox_image") or SANDBOX_IMAGE,
                        "HB_SANDBOX_MEMORY": str(int(float(hs_.get("sandbox_memory") or 4) * 1024)),
                        "HB_SANDBOX_CPUS": str(hs_.get("sandbox_cpus") or 2),
                        "HB_SANDBOX_NET": restricted or "all"})
            out["hermes"]["environment"]["FORMICA_INIT"] = hashlib.sha256(
                json.dumps(env, sort_keys=True).encode()).hexdigest()[:16]
        if restricted == "packages":
            # shell, pip, npm, git of Hermes' tools: only through the allow-list proxy
            px = "http://hermes-egress:3128"
            no = "localhost,127.0.0.1,hermes,hermes-bridge,caddy,searxng,hindsight,images,docpreview,hermes-sandbox"
            out["hermes"]["environment"].update({k: px for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")})
            out["hermes"]["environment"].update({"NO_PROXY": no, "no_proxy": no})
            out["hermes-egress"] = {
                "image": IMAGES["hermes-egress"], "restart": "unless-stopped", "networks": ["formica", HERMES_NET],
                "command": ["python3", "-u", "/app/proxy.py"],
                "volumes": [str(HOME / "app" / "services" / "egress") + ":/app:ro"],
                "environment": {"EG_ALLOW": egress_domains(cfg)},
                "deploy": {"resources": {"limits": {"memory": "256m"}}}}
            if "radar" in active and radar_analysis(cfg) and solution_conf(cfg, "radar")["settings"].get("platforms", True):
                # tender platforms the radar's notices link to (the radar keeps the list), for the in-depth check
                (STACK / "egress").mkdir(parents=True, exist_ok=True)
                out["hermes-egress"]["volumes"].append("./egress:/allow:ro")
                out["hermes-egress"]["environment"]["EG_ALLOW_FILE"] = "/allow/radar.txt"
        if "docpreview" in active:
            env["HB_PREVIEW_URL"] = "http://docpreview:3000"
            out["docpreview"] = {
                "image": IMAGES["docpreview"], "restart": "unless-stopped", "networks": ["formica"],
                # LibreOffice only, no browser engine; files are converted one at a time, never fetched
                "command": ["gotenberg", "--api-timeout=120s", "--chromium-disable-routes=true",
                            "--webhook-disable=true"],
                "deploy": {"resources": {"limits": {"memory": "2g"}}}}
        out["hermes-bridge"] = {
            "image": IMAGES["hermes"], "user": "10000:10000", "restart": "unless-stopped", "entrypoint": py,
            "command": [], "environment": env, "depends_on": ["hermes"],
            "volumes": ["hermes_data:/opt/data", f"{bridge_dir}:/bridge:ro"]
            + (["hermes_bridge_tokens:/tokens"] if connect else [])
            + (["./caddy/ca-bundle.pem:/etc/formica/ca-bundle.pem:ro"] if connect and ca_bundle_text(cfg) else []),
            "networks": ["formica", HERMES_NET] if restricted else ["formica"]}
    else:
        mapping = {}
        for line in (hs.get("mapping") or "").splitlines():
            m = re.match(r"^\s*(\S+@\S+)\s*=\s*([a-z0-9][a-z0-9_-]*)\s*:\s*(\S+)\s*$", line)
            if m:
                mapping[m.group(1).lower()] = {"profile": m.group(2), "key": m.group(3)}
        env.update({"HB_HERMES_URL": re.sub(r"/v1$", "", normalize_backend_url(hs.get("url") or "")),
                    "HB_HERMES_KEY": hs.get("key") or "", "HB_MAPPING": json.dumps(mapping),
                    "HB_FALLBACK": hs.get("fallback") or "deny"})
        out["hermes-bridge"] = {
            "image": IMAGES["hermes-bridge-slim"], "restart": "unless-stopped",
            "entrypoint": ["python", "-I", "/bridge/bridge.py"], "command": [], "environment": env,
            "volumes": ["hermes_data:/opt/data", f"{bridge_dir}:/bridge:ro"], "networks": ["formica"]}
    return out


def hermes_connections(cfg: dict) -> dict:
    """Users' sign-ins for Hermes (DocuWare, Microsoft 365) as the bridge keeps them, without tokens."""
    if not hermes_connect(cfg):
        return {"enabled": False, "connections": []}
    code, out = run(compose_cmd("exec", "-T", "hermes-bridge", "/opt/hermes/.venv/bin/python", "-I",
                                "/bridge/bridge.py", "--connections"), timeout=30)
    if code:
        return {"enabled": True, "error": (out or "Hermes-Bridge läuft nicht").strip()[-300:], "connections": []}
    try:
        return {"enabled": True, "connections": json.loads(out.strip().splitlines()[-1]),
                "redirects": {k: hermes_redirect(cfg, k) for k in hermes_connect(cfg)}}
    except (ValueError, IndexError):
        return {"enabled": True, "error": out.strip()[-300:], "connections": []}


def hermes_disconnect(svc: str, profile: str) -> tuple[bool, str]:
    if svc not in ("docuware", "m365") or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", profile or ""):
        return False, "ungültig"
    code, out = run(compose_cmd("exec", "-T", "hermes-bridge", "/opt/hermes/.venv/bin/python", "-I",
                                "/bridge/bridge.py", "--disconnect", svc, profile), timeout=30)
    return code == 0, out.strip()[-200:]


def hermes_profiles(cfg: dict) -> dict:
    """The user -> Hermes profile list from the bridge (deploy mode)."""
    code, out = run(compose_cmd("exec", "-T", "hermes-bridge", "/opt/hermes/.venv/bin/python", "-I",
                                "/bridge/bridge.py", "--list"), timeout=30)
    if code:
        return {"error": (out or "Hermes-Bridge läuft nicht").strip()[-300:], "profiles": []}
    try:
        return {"profiles": json.loads(out.strip().splitlines()[-1])}
    except (ValueError, IndexError):
        return {"error": out[-300:], "profiles": []}


def user_sso(cfg: dict) -> dict:
    """Open WebUI's Microsoft sign-in (tenant, client, secret, redirect), or {} when off."""
    u = cfg["users"]
    if not u.get("sso"):
        return {}
    src = (u["sso_tenant"], u["sso_client_id"], u["sso_client_secret"]) if u.get("sso_own_app") else \
        (cfg["sso"]["tenant"], cfg["sso"]["client_id"], cfg["sso"]["client_secret"])
    return {"tenant": src[0], "client_id": src[1], "secret": src[2],
            "redirect": webui_url(cfg).rstrip("/") + "/oauth/microsoft/login/callback"}


def code_hash(path: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(path.rglob("*")) if path.is_dir() else [path]:
        if f.is_file() and "__pycache__" not in f.parts:
            h.update(str(f.relative_to(path) if path.is_dir() else f.name).encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:12]


def code_restart(services: dict) -> None:
    """Services that run Formica's code from a bind mount (bridge, DocuWare, M365 guard ...): compose does
    not notice new code by itself. A hash of the mounted code in their environment makes it recreate them
    after a Formica update."""
    base = str(HOME / "app" / "services")
    for sv in services.values():
        srcs = [v.split(":", 1)[0] for v in sv.get("volumes") or [] if isinstance(v, str) and v.startswith(base)]
        if not srcs:
            continue
        env = sv.setdefault("environment", {})
        if isinstance(env, dict):
            env["FORMICA_CODE"] = hashlib.sha256("".join(code_hash(Path(p)) for p in sorted(srcs)).encode()).hexdigest()[:12]


def render_compose(cfg: dict) -> dict:
    g, b, r, u, s = cfg["general"], cfg["backend"], cfg["rag"], cfg["users"], cfg["secrets"]
    c = cfg["chat"]
    https = g["access"] in ("internal", "acme", "cert")

    caddy_ports = [f"{int(g['http_port'])}:80"]
    if https:
        caddy_ports.append(f"{int(g['https_port'])}:443")
    for rt in web_routes(cfg):
        if rt["type"] == "port":
            if f"{int(rt['port'])}:{int(rt['port'])}" not in caddy_ports:
                caddy_ports.append(f"{int(rt['port'])}:{int(rt['port'])}")
    active = enabled_services(cfg)

    webui_env = {
        "WEBUI_NAME": g["name"],
        "WEBUI_URL": webui_url(cfg),
        "WEBUI_SECRET_KEY": s["webui_secret"],
        "DATABASE_URL": f"postgresql://openwebui:{s['pg_password']}@postgres:5432/openwebui",
        # Formica owns these settings: they come from here on every start.
        # Models, knowledge bases, users and groups stay in Open WebUI.
        "ENABLE_PERSISTENT_CONFIG": "false",
        "ENABLE_SIGNUP": "true" if u["signup"] else "false",
        "DEFAULT_USER_ROLE": u["default_role"],
        "ENABLE_OLLAMA_API": "false",
        "ENABLE_OPENAI_API": "true",
        "OPENAI_API_BASE_URL": b["url"],
        "OPENAI_API_KEY": b["key"] or "none",
        "VECTOR_DB": "qdrant",
        "QDRANT_URI": "http://qdrant:6333",
        "QDRANT_API_KEY": s["qdrant_key"],
        "ENABLE_QDRANT_MULTITENANCY_MODE": "true",
        "QDRANT_ON_DISK": "true",
        "RAG_EMBEDDING_ENGINE": "openai",
        "RAG_OPENAI_API_BASE_URL": embedding_endpoint(cfg)[0],
        "RAG_OPENAI_API_KEY": embedding_endpoint(cfg)[1],
        "RAG_EMBEDDING_MODEL": embedding_endpoint(cfg)[2],
        "RAG_EMBEDDING_BATCH_SIZE": "16",
        "ENABLE_MARKDOWN_HEADER_TEXT_SPLITTER": "true",
        "CHUNK_SIZE": str(int(r["chunk_size"])),
        "CHUNK_OVERLAP": str(int(r["chunk_overlap"])),
        "RAG_TOP_K": str(int(r["top_k"])),
        "RAG_RELEVANCE_THRESHOLD": "0",
        "ENABLE_RAG_HYBRID_SEARCH": "true" if r["hybrid"] else "false",
        "RAG_TEMPLATE": RAG_TEMPLATE,
        "ENABLE_RETRIEVAL_QUERY_GENERATION": "true" if c["query_generation"] else "false",
        "ENABLE_TITLE_GENERATION": "true" if c["title"] else "false",
        "ENABLE_TAGS_GENERATION": "true" if c["tags"] else "false",
        "ENABLE_FOLLOW_UP_GENERATION": "true" if c["follow_ups"] else "false",
        "ENABLE_AUTOCOMPLETE_GENERATION": "true" if c["autocomplete"] else "false",
        "ENABLE_CODE_INTERPRETER": "true" if c.get("code_interpreter") else "false",
        "AUDIT_LOG_LEVEL": {"metadata": "METADATA", "request": "REQUEST"}.get(cfg["security"].get("audit"), "NONE"),
        # metadata: the chat requests too (who used which model, tokens; no bodies at this level). With
        # bodies (request) they stay out, or the prompts would land in the log.
        "AUDIT_EXCLUDED_PATHS": "/chats,/folders" if cfg["security"].get("audit") == "metadata" else "/chats,/chat,/folders",
        "ENABLE_MEMORIES": "true" if c.get("memories", True) else "false",
        "ENABLE_CODE_EXECUTION": "true" if c.get("code_interpreter") else "false",
        "ANONYMIZED_TELEMETRY": "false",
        # Updates come with Formica (tested versions), not from the banner in Open WebUI
        "ENABLE_VERSION_UPDATE_CHECK": "false",
    }
    if c["task_model"]:
        webui_env["TASK_MODEL_EXTERNAL"] = c["task_model"]
    bundle = ca_bundle_text(cfg)
    if bundle:  # aiohttp (OAuth, MCP), requests and httpx all use this list then
        webui_env.update({k: "/etc/formica/ca-bundle.pem" for k in
                          ("AIOHTTP_CLIENT_SSL_CERT_FILE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")})
        webui_env["FORMICA_CA_HASH"] = hashlib.sha256(bundle.encode()).hexdigest()[:12]  # restart on change
    ms = user_sso(cfg)
    if ms:
        webui_env.update({
            "MICROSOFT_CLIENT_ID": ms["client_id"], "MICROSOFT_CLIENT_SECRET": ms["secret"],
            "MICROSOFT_CLIENT_TENANT_ID": ms["tenant"], "MICROSOFT_REDIRECT_URI": ms["redirect"],
            "OAUTH_PROVIDER_NAME": "Microsoft", "ENABLE_OAUTH_SIGNUP": "true",
            "OAUTH_MERGE_ACCOUNTS_BY_EMAIL": "true",  # an existing local account with the same e-mail is taken over
            "ENABLE_LOGIN_FORM": "false" if u.get("sso_only") else "true",
            "ENABLE_OAUTH_GROUP_MANAGEMENT": "true" if u.get("sso_groups") else "false",
            "ENABLE_OAUTH_GROUP_CREATION": "true" if u.get("sso_groups") else "false",
            "OAUTH_GROUPS_CLAIM": "groups",
            "ENABLE_OAUTH_ROLE_MANAGEMENT": "true" if u.get("sso_roles") else "false",
            "OAUTH_ROLES_CLAIM": "roles", "OAUTH_ALLOWED_ROLES": "user,admin", "OAUTH_ADMIN_ROLES": "admin"})
        if (u.get("sso_domains") or "").strip():
            webui_env["OAUTH_ALLOWED_DOMAINS"] = ",".join(d.strip() for d in u["sso_domains"].split(",") if d.strip())
    if "hermes-bridge" in active:
        # Hermes as a second connection; every request carries the user, signed (JWT)
        webui_env.pop("OPENAI_API_BASE_URL")
        webui_env.pop("OPENAI_API_KEY")
        webui_env.update({"OPENAI_API_BASE_URLS": f"{b['url']};http://hermes-bridge:8650/v1",
                          "OPENAI_API_KEYS": f"{b['key'] or 'none'};{s['hermes_bridge_key']}",
                          "ENABLE_FORWARD_USER_INFO_HEADERS": "true",
                          "FORWARD_USER_INFO_HEADER_JWT_SECRET": s["hermes_jwt"]})
        if hermes_agent_api(cfg):
            # personal API keys only as a sign-in for the Hermes access: they open nothing but "who am I"
            webui_env.update({"ENABLE_API_KEYS": "true", "USER_PERMISSIONS_FEATURES_API_KEYS": "true",
                              "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS": "true",
                              "API_KEYS_ALLOWED_ENDPOINTS": "/api/v1/auths,/api/v1/groups"})
    if "searxng" in active:
        webui_env.update({"ENABLE_WEB_SEARCH": "true", "WEB_SEARCH_ENGINE": "searxng",
                          "SEARXNG_QUERY_URL": "http://searxng:8080/search?q=<query>",
                          "WEB_SEARCH_RESULT_COUNT": "5"})
    tool_servers = []
    if "files" in active:
        tool_servers.append({
            "type": "openapi", "url": "http://files:8000", "spec_type": "url", "spec": "", "path": "openapi.json",
            "auth_type": "bearer", "key": s["files_key"], "config": {"enable": True, "access_control": None},
            "info": {"id": "formica-files", "name": "Dateien erzeugen",
                     "description": "Excel, Word, PDF und CSV erstellen und als Download-Link zurückgeben"}})
    m365 = m365_state()
    if "m365" in active and m365.get("client_info") and m365.get("key") == m365_key(cfg):
        # registered once by m365_sync (Open WebUI's OAuth client at the server, encrypted with its secret)
        tool_servers.append({
            "type": "mcp", "url": "http://m365guard:8000/mcp", "path": "", "auth_type": "oauth_2.1", "key": "",
            "config": {"enable": True,
                       "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}]},
            "info": {"id": M365_ID, "name": "Microsoft 365",
                     "description": "Outlook-Mails, Kalender, OneDrive und SharePoint des angemeldeten Benutzers lesen",
                     "oauth_client_info": m365["client_info"]}})
        tool_servers.append({
            "type": "mcp", "url": "http://m365read:8000/mcp", "path": "", "auth_type": "bearer",
            "key": s["m365read_key"],
            "config": {"enable": True,
                       "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}]},
            "info": {"id": "m365read", "name": "Microsoft 365: Dokumente lesen",
                     "description": "Inhalt von OneDrive-/SharePoint-Dateien und Mail-Anhängen als Text lesen "
                                    "(Link aus get-download-url)"}})
    if "n8n" in active:
        for t in n8n_tools(cfg):
            tool_servers.append({
                "type": "mcp", "url": t["url"], "path": "", "auth_type": "bearer" if t["key"] else "none",
                "key": t["key"], "config": {"enable": True, "access_grants": n8n_grants(t["groups"])},
                "info": {"id": t["id"], "name": t["name"],
                         "description": t["desc"] or f"n8n-Workflow „{t['name']}“"}})
        if n8n_tools(cfg):  # the workflow may want to know who asks (name, e-mail; signed)
            webui_env.update({"ENABLE_FORWARD_USER_INFO_HEADERS": "true",
                              "FORWARD_USER_INFO_HEADER_JWT_SECRET": s["hermes_jwt"]})
    dwc = solution_conf(cfg, "docuware")["settings"]
    if "docuware" in active and dwc.get("auth", "oauth") == "oauth":
        dws = docuware_state()
        if dws.get("client_info") and dws.get("key") == docuware_key(cfg):
            # every user signs in at DocuWare himself (app registration, Windows/Entra SSO there)
            tool_servers.append({
                "type": "mcp", "url": "http://docuware:8000/mcp", "path": "", "auth_type": "oauth_2.1_static",
                "key": "",
                "config": {"enable": True,
                           "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}]},
                "info": {"id": DW_ID, "name": "DocuWare",
                         "description": "Dokumente im DocuWare-Archiv suchen und lesen, mit den Rechten des Benutzers",
                         "oauth_client_info": dws["client_info"], "oauth_client_id": dwc["client_id"],
                         "oauth_client_secret": dwc["client_secret"], "oauth_scope": DW_SCOPE,
                         "oauth_resource_parameter": "omit"}})
    elif "docuware" in active:
        tool_servers.append({
            "type": "mcp", "url": "http://docuware:8000/mcp", "path": "", "auth_type": "bearer",
            "key": s["docuware_key"],
            "config": {"enable": True,
                       "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}]},
            "info": {"id": "docuware", "name": "DocuWare",
                     "description": "Dokumente im DocuWare-Archiv suchen und lesen, mit den Rechten des Benutzers"}})
        # the server acts for the user Open WebUI names: signed, so nobody else can claim to be him
        webui_env.update({"ENABLE_FORWARD_USER_INFO_HEADERS": "true",
                          "FORWARD_USER_INFO_HEADER_JWT_SECRET": s["hermes_jwt"]})
    if "infra" in active and infra_connections(cfg):
        # only the hub's groups see the tool (admins always); the hub checks again and per connection
        tool_servers.append({
            "type": "mcp", "url": "http://infra:8000/mcp", "path": "", "auth_type": "bearer", "key": s["infra_key"],
            "config": {"enable": True, "access_grants": group_grants(split_groups(
                solution_conf(cfg, "infra")["settings"].get("groups") or ""))},
            "info": {"id": "formica-infra", "name": "Infrastruktur",
                     "description": "Proxmox, Grafana/Prometheus, LibreNMS und Forgejo abfragen (nur lesend)"}})
        webui_env.update({"ENABLE_FORWARD_USER_INFO_HEADERS": "true",
                          "FORWARD_USER_INFO_HEADER_JWT_SECRET": s["hermes_jwt"]})
    rdc = solution_conf(cfg, "radar")["settings"]
    if "radar" in active and rdc.get("chat_tool", True):
        # only the groups that may read the radar see the tool (admins always); the radar checks again
        tool_servers.append({
            "type": "mcp", "url": "http://radar:8000/mcp", "path": "", "auth_type": "bearer", "key": s["radar_key"],
            "config": {"enable": True, "access_grants": [
                {"principal_type": "group", "principal_id": owui_groups()[g], "permission": "read"}
                for g in split_groups(rdc.get("view_groups") or "") if g in owui_groups()]},
            "info": {"id": "radar", "name": "Ausschreibungs-Radar",
                     "description": "Öffentliche Ausschreibungen suchen, die zu den Leistungen des Unternehmens passen"}})
        webui_env.update({"ENABLE_FORWARD_USER_INFO_HEADERS": "true",
                          "FORWARD_USER_INFO_HEADER_JWT_SECRET": s["hermes_jwt"]})
    if tool_servers:
        webui_env["TOOL_SERVER_CONNECTIONS"] = json.dumps(tool_servers)
    if "terminal" in active:
        # a machine for the chat; no grants (no groups set, or not yet known) = admins only
        webui_env["MACHINE_CONNECTIONS"] = json.dumps([{
            "id": "formica-terminal", "name": "Arbeitsrechner", "enabled": True,
            "url": "http://terminal:8000", "path": "/openapi.json", "key": s["terminal_key"], "auth_type": "bearer",
            "config": {"access_grants": group_grants(terminal_groups(cfg))}}])
    im = solution_conf(cfg, "images")
    if im["enabled"]:
        ims = im["settings"]
        preset = IMAGE_MODELS.get(ims.get("model"), IMAGE_MODELS["sd15"])
        info = ims.get("backend_info") or {}
        size = ims.get("size") or preset["size"]
        if ims.get("mode") == "backend":  # MyrmidLM: a host's image model behind the master
            base, key = cfg["backend"]["url"], cfg["backend"]["key"] or "none"
            model, size = info.get("model") or "myrmid", ims.get("size") or info.get("size") or "1024x1024"
            workflow = ims.get("workflow") or (json.dumps(info["workflow"]) if info.get("workflow") else "")
            nodes = ims.get("nodes") or (json.dumps(info["nodes"]) if info.get("nodes") else "")
            if ims.get("api") == "comfyui" and workflow and nodes:  # Open WebUI's own ComfyUI engine, via /comfy
                webui_env.update({"ENABLE_IMAGE_GENERATION": "true", "IMAGE_GENERATION_ENGINE": "comfyui",
                                  "COMFYUI_BASE_URL": re.sub(r"/v1$", "", base.rstrip("/")) + "/comfy",
                                  "COMFYUI_API_KEY": key, "COMFYUI_WORKFLOW": workflow,
                                  "COMFYUI_WORKFLOW_NODES": nodes, "IMAGE_GENERATION_MODEL": model,
                                  "IMAGE_SIZE": size, "ENABLE_IMAGE_PROMPT_GENERATION": "false"})
                base = ""
        elif ims.get("mode") == "external":
            base, key, model = normalize_backend_url(ims.get("url", "")), ims.get("key") or "none", ims.get("ext_model") or "dall-e-3"
        else:
            base, key, model = "http://images:1234/v1", "none", ims.get("model") or "sd15"
        if base:
            webui_env.update({"ENABLE_IMAGE_GENERATION": "true", "IMAGE_GENERATION_ENGINE": "openai",
                              "IMAGES_OPENAI_API_BASE_URL": base, "IMAGES_OPENAI_API_KEY": key,
                              "IMAGE_GENERATION_MODEL": model, "IMAGE_SIZE": size,
                              "ENABLE_IMAGE_PROMPT_GENERATION": "false"})
    # Defaults for every model without own settings (a model's own settings win). Open WebUI calls
    # tools natively since 0.12: the model decides when to search, draw, recall or load a skill.
    meta = {}
    tool_ids = []
    gu = solution_conf(cfg, "genui")
    if gu["enabled"] and gu["settings"].get("default_on", True):
        tool_ids.append(OPENUI["tool_id"])  # the OpenUI tool switched on
    ms = solution_conf(cfg, "m365")
    if ms["enabled"] and ms["settings"].get("default_on", True) and m365_state().get("client_info"):
        # Microsoft 365 and its document reader in every new chat; who has not signed in yet is asked to
        tool_ids += [f"server:mcp:{M365_ID}", "server:mcp:m365read"]
    dw = solution_conf(cfg, "docuware")
    if dw["enabled"] and dw["settings"].get("default_on", True) and (
            dw["settings"].get("auth", "oauth") != "oauth"
            or (docuware_state().get("client_info") and docuware_state().get("key") == docuware_key(cfg))):
        tool_ids.append(f"server:mcp:{DW_ID}")
    if tool_ids:
        meta["toolIds"] = tool_ids
    if c.get("agentic", True):
        web = webui_env.get("ENABLE_WEB_SEARCH") == "true"
        img = webui_env.get("ENABLE_IMAGE_GENERATION") == "true"
        meta["capabilities"] = {"builtin_tools": True, "web_search": web, "image_generation": img,
                                "code_interpreter": bool(c.get("code_interpreter"))}
        # switched on in every new chat: the model may search the web and draw without the user's toggle
        meta["defaultFeatureIds"] = [f for f, on in (("web_search", web), ("image_generation", img)) if on]
    if meta:
        webui_env["DEFAULT_MODEL_METADATA"] = json.dumps(meta)
    if solution_conf(cfg, "whisper")["enabled"] and whisper_backend(cfg) and b["url"]:
        # MyrmidLM: whisper-server on a host, the model is chosen on the host card (the name here is ignored)
        webui_env.update({"AUDIO_STT_ENGINE": "openai", "AUDIO_STT_OPENAI_API_BASE_URL": cfg["backend"]["url"],
                          "AUDIO_STT_OPENAI_API_KEY": cfg["backend"]["key"] or "none",
                          "AUDIO_STT_MODEL": "whisper-1"})
    elif "whisper" in active:
        webui_env.update({"AUDIO_STT_ENGINE": "openai", "AUDIO_STT_OPENAI_API_BASE_URL": "http://whisper:8000/v1",
                          "AUDIO_STT_OPENAI_API_KEY": "none",
                          "AUDIO_STT_MODEL": solution_conf(cfg, "whisper")["settings"]["model"]})
    if r["docling"]:
        webui_env["CONTENT_EXTRACTION_ENGINE"] = "docling"
        webui_env["DOCLING_SERVER_URL"] = "http://docling:5001"
        params = {"do_ocr": r["ocr"] != "off", "table_mode": "accurate"}
        if r["ocr"] != "off":
            params["force_ocr"] = r["ocr"] == "force"
            params["ocr_lang"] = ["de", "en"]
        webui_env["DOCLING_PARAMS"] = json.dumps(params)

    local_embed = r["embedding_source"] == "local"
    depends = {"postgres": {"condition": "service_healthy"},
               "qdrant": {"condition": "service_started"}}
    if local_embed:
        depends["embeddings"] = {"condition": "service_started"}
    if r["docling"]:
        depends["docling"] = {"condition": "service_started"}

    services = {
        "caddy": {
            "image": IMAGES["caddy"],  # with DNS-01: own build, see below
            "restart": "unless-stopped",
            "ports": caddy_ports,
            "volumes": ["./caddy/Caddyfile:/etc/caddy/Caddyfile:ro", "caddy_data:/data", "caddy_config:/config"]
            + (["./caddy/certs:/certs:ro"] if g["access"] == "cert" else [])
            + (["./caddy/openui:/srv/openui:ro"] if openui_local(cfg) else []),
            "extra_hosts": ["host.docker.internal:host-gateway"],  # Formica-Verwaltung through Caddy
            "depends_on": ["open-webui"],
            "networks": ["formica"],
        },
        "open-webui": {
            "image": IMAGES["open-webui"],
            "restart": "unless-stopped",
            "depends_on": depends,
            "environment": webui_env,
            "volumes": ["openwebui_data:/app/backend/data"]
            + (["./caddy/ca-bundle.pem:/etc/formica/ca-bundle.pem:ro"] if ca_bundle_text(cfg) else []),
            "networks": ["formica"],
        },
        "postgres": {
            "image": IMAGES["postgres"],
            "restart": "unless-stopped",
            "environment": {"POSTGRES_USER": "openwebui", "POSTGRES_PASSWORD": s["pg_password"],
                            "POSTGRES_DB": "openwebui"},
            "volumes": ["postgres_data:/var/lib/postgresql/data"],
            "healthcheck": {"test": ["CMD-SHELL", "pg_isready -U openwebui -d openwebui"],
                            "interval": "10s", "timeout": "5s", "retries": 10},
            "networks": ["formica"],
        },
        "qdrant": {
            "image": IMAGES["qdrant"],
            "restart": "unless-stopped",
            "environment": {"QDRANT__SERVICE__API_KEY": s["qdrant_key"],
                            "QDRANT__TELEMETRY_DISABLED": "true"},
            "volumes": ["qdrant_data:/qdrant/storage"],
            "networks": ["formica"],
        },
        "embeddings": {
            # llama.cpp server, the same engine as MyrmidLM, with an OpenAI
            # compatible /v1/embeddings. The model is loaded from Hugging Face once.
            "image": IMAGES["embeddings"] + ("-cuda" if r.get("embedding_gpu") else ""),
            "restart": "unless-stopped",
            "environment": {"LLAMA_CACHE": "/models"},
            "command": ["-hf", r["embedding_model"], "--embeddings", "--host", "0.0.0.0", "--port", "8080",
                        "-c", "8192", "-b", "8192", "-ub", "8192",
                        *(["-ngl", "999"] if r.get("embedding_gpu") else [])],
            "volumes": ["embeddings_models:/models"],
            "networks": ["formica"],
            **({"deploy": {"resources": {"reservations": {"devices": [
                {"driver": "nvidia", "count": "all", "capabilities": ["gpu"]}]}}}} if r.get("embedding_gpu") else {}),
        },
    }
    if not local_embed:
        services.pop("embeddings")
    if r["docling"]:
        services["docling"] = {
            "image": IMAGES["docling"],
            "restart": "unless-stopped",
            "environment": {"DOCLING_SERVE_MAX_SYNC_WAIT": "600",
                            "DOCLING_SERVE_ENG_LOC_NUM_WORKERS": str(int(r["docling_workers"]))},
            "networks": ["formica"],
        }

    if "searxng" in active:
        services["searxng"] = {
            "image": IMAGES["searxng"], "restart": "unless-stopped",
            "volumes": ["./searxng/settings.yml:/etc/searxng/settings.yml:ro"],
            "networks": ["formica"],
        }
    if "whisper" in active and not whisper_backend(cfg):
        model = solution_conf(cfg, "whisper")["settings"]["model"]
        services["whisper"] = {
            "image": IMAGES["whisper"], "restart": "unless-stopped",
            "environment": {"PRELOAD_MODELS": json.dumps([model]), "WHISPER__COMPUTE_TYPE": "int8",
                            "STT_MODEL_TTL": "-1"},
            "volumes": ["whisper_models:/home/ubuntu/.cache/huggingface/hub"],
            "networks": ["formica"],
        }
    if "n8n" in active:
        rt = next((x for x in web_routes(cfg) if x["id"] == "n8n"), None)
        url = route_url(cfg, rt) if rt else ""
        n8n_env = {"GENERIC_TIMEZONE": "Europe/Berlin", "TZ": "Europe/Berlin", "N8N_PORT": "5678",
                   "N8N_DIAGNOSTICS_ENABLED": "false", "N8N_PERSONALIZATION_ENABLED": "false",
                   "N8N_SECURE_COOKIE": "true" if url.startswith("https") else "false"}
        if url:
            u = urllib.parse.urlparse(url)
            n8n_env.update({"N8N_HOST": u.hostname or "", "N8N_PROTOCOL": u.scheme,
                            "WEBHOOK_URL": url.rstrip("/") + "/", "N8N_EDITOR_BASE_URL": url.rstrip("/") + "/"})
        services["n8n"] = {
            "image": IMAGES["n8n"], "restart": "unless-stopped", "environment": n8n_env,
            "volumes": ["n8n_data:/home/node/.n8n"], "networks": ["formica"],
        }
    if "terminal" in active:
        ts = solution_conf(cfg, "terminal")["settings"]
        t_env = {"OPEN_TERMINAL_API_KEY": s["terminal_key"], "OPEN_TERMINAL_MULTI_USER": "true",
                 "OPEN_TERMINAL_ENABLE_DESKTOP": "false", "OPEN_TERMINAL_ENABLE_AGENTS": "false",
                 "OPEN_TERMINAL_ENABLE_BROWSER": "true" if ts.get("browser") else "false"}
        net = ts.get("internet") or "packages"
        if net != "all":  # egress firewall in the container: DNS allowlist + iptables, then NET_ADMIN is dropped
            t_env["OPEN_TERMINAL_ALLOWED_DOMAINS"] = TERMINAL_PACKAGE_DOMAINS if net == "packages" else ""
        services["terminal"] = {
            "image": IMAGES["terminal"], "restart": "unless-stopped", "networks": ["formica"],
            "environment": t_env, "volumes": ["terminal_home:/home"],
            **({"cap_add": ["NET_ADMIN"]} if net != "all" else {}),
            "deploy": {"resources": {"limits": {"memory": f"{int(ts.get('memory') or 4)}g",
                                                "cpus": str(ts.get("cpus") or 2), "pids": 4096}}}}
    if "files" in active:
        services["files"] = {
            "build": {"context": str(HOME / "app" / "services" / "files")},
            "image": IMAGES["files"], "restart": "unless-stopped",
            "environment": {"FILES_PUBLIC_URL": webui_url(cfg).rstrip("/") + "/formica-files",
                            "FILES_API_KEY": s["files_key"],
                            "FILES_KEEP_DAYS": str(solution_conf(cfg, "files")["settings"].get("keep_days") or 7)},
            "volumes": ["files_data:/data"], "networks": ["formica"],
        }
    if "images" in active:
        ims = solution_conf(cfg, "images")["settings"]
        p = IMAGE_MODELS.get(ims.get("model"), IMAGE_MODELS["sd15"])
        cuda = ims.get("mode") == "cuda"
        services["images-model"] = {
            "image": IMAGES["images-model"], "user": "0:0", "restart": "no",
            "entrypoint": ["sh", "-c"],
            "command": [f'test -s /models/{p["file"]} && echo "Modell vorhanden: {p["file"]}" || '
                        f'(echo "Lade {p["file"]} ..." && curl -fL --retry 3 -o /models/{p["file"]}.part "{p["url"]}" '
                        f'&& mv /models/{p["file"]}.part /models/{p["file"]} && echo fertig)'],
            "volumes": ["images_models:/models"], "networks": ["formica"],
        }
        run_sd = (f"exec /sd.cpp/bin/sd-server --listen-ip 0.0.0.0 --listen-port 1234 --model-dir /models "
                  f"-m /models/{p['file']} --steps {p['steps']} --cfg-scale {p['cfg']}")
        svc = {
            "image": IMAGES_CUDA if cuda else IMAGES["images"], "restart": "unless-stopped",
            "entrypoint": ["sh", "-c"],
            # without a GPU: drop the Vulkan backend, so the CPU backend does the work
            "command": [run_sd if cuda else "rm -f /sd.cpp/bin/libggml-vulkan*.so; " + run_sd],
            "depends_on": {"images-model": {"condition": "service_completed_successfully"}},
            "volumes": ["images_models:/models"], "networks": ["formica"],
        }
        if cuda:
            svc["deploy"] = {"resources": {"reservations": {"devices": [
                {"driver": "nvidia", "count": "all", "capabilities": ["gpu"]}]}}}
        services["images"] = svc
    if g["access"] == "acme" and g.get("acme_challenge") == "dns":
        services["caddy"].update(image=IMAGES["caddy-dns"],
                                 build={"context": str(HOME / "app" / "services" / "caddy-dns")},
                                 environment={"FORMICA_DNS_TOKEN": g.get("dns_token") or ""})
    if "docuware" in active:
        dw = solution_conf(cfg, "docuware")["settings"]
        dw_dir = STACK / "docuware"
        dw_dir.mkdir(parents=True, exist_ok=True)
        dw_ca = trust_bundle((cfg["general"].get("internal_ca") or "") + "\n" + (dw.get("ca_pem") or ""))
        (dw_dir / "ca.pem").write_text(dw_ca or "\n")
        services["docuware"] = {
            "image": IMAGES["docuware"], "restart": "unless-stopped", "networks": ["formica"],
            "command": ["python3", "-u", "/app/server.py"],
            "volumes": [str(HOME / "app" / "services" / "docuware") + ":/app:ro", "./docuware/ca.pem:/ca.pem:ro"],
            "environment": {"DW_AUTH": dw.get("auth", "oauth"), "DW_SCOPE": DW_SCOPE,
                            "DW_URL": dw.get("url", ""), "DW_ORG": dw.get("organization", ""),
                            "DW_USER": dw.get("user", ""), "DW_PASS": dw.get("password", ""),
                            "DW_MATCH": dw.get("match") or "email", "DW_KEY": s["docuware_key"],
                            "DW_JWT_SECRET": s["hermes_jwt"],
                            **({"DW_CA": "/ca.pem"} if dw_ca else {}),
                            # the server reads the CA file at start: a new CA must restart the container
                            "DW_CA_HASH": hashlib.sha256(dw_ca.encode()).hexdigest()[:12],
                            **({"DW_INSECURE": "1"} if dw.get("insecure") else {})}}
        if "files" in active:  # documents as PDF download in the chat (and as mail attachment)
            services["docuware"]["volumes"].append("files_data:/files")
            services["docuware"]["environment"].update(
                {"DW_FILES": "/files", "DW_FILES_URL": webui_url(cfg).rstrip("/") + "/formica-files"})
    if "radar" in active:
        rd = solution_conf(cfg, "radar")["settings"]
        (STACK / "radar").mkdir(parents=True, exist_ok=True)
        if not (STACK / "radar" / "access.json").exists():
            (STACK / "radar" / "access.json").write_text('{"users": {}}\n')
        b = cfg["backend"]
        services["radar"] = {
            "image": IMAGES["radar"], "restart": "unless-stopped", "networks": ["formica"],
            "command": ["python3", "-u", "/app/radar.py"],
            "volumes": [str(HOME / "app" / "services" / "radar") + ":/app:ro", "radar_data:/data",
                        "./radar/access.json:/access.json:ro"],
            "environment": {"RADAR_BASE": "/radar", "RADAR_MCP_KEY": s["radar_key"], "RADAR_JWT_SECRET": s["hermes_jwt"],
                            "RADAR_PUBLIC": webui_url(cfg).rstrip("/") + "/radar", "RADAR_CONFIG": json.dumps({
                "categories": rd.get("categories") or [], "min_value": rd.get("min_value") or 0,
                "works_only": rd.get("works_only", True), "exclude": split_groups(rd.get("exclude") or ""),
                "profile": rd.get("profile") or "", "interval_hours": rd.get("interval_hours") or 6,
                "days_back": rd.get("days_back") or 14,
                "view_groups": split_groups(rd.get("view_groups") or ""),
                "edit_groups": split_groups(rd.get("edit_groups") or ""),
                "llm": {"url": b.get("url") or "", "key": b.get("key") or "", "model": radar_model(cfg)},
                "analysis_prompt": rd.get("analysis_prompt") or "",
                "projects": {"enabled": bool(rd.get("projects_enabled", True)),
                             "regions": rd.get("projects_regions") or [],
                             "queries": [q for q in (rd.get("projects_queries") or "").splitlines() if q.strip()],
                             "feeds": [f for f in (rd.get("projects_feeds") or "").splitlines() if f.strip()],
                             "interval_hours": rd.get("projects_interval") or 12}},
                ensure_ascii=False)}}
        if "searxng" in active and (rd.get("research", True) or rd.get("projects_enabled", True)):
            services["radar"]["environment"]["RADAR_SEARXNG"] = "http://searxng:8080"
            if cfg["rag"]["docling"]:  # PDFs (council papers) and Office files found by the research
                services["radar"]["environment"]["RADAR_DOCLING"] = "http://docling:5001"
        if radar_analysis(cfg):  # Hermes of the user who asks, through the bridge
            services["radar"]["environment"].update({"RADAR_BRIDGE": "http://hermes-bridge:8650",
                                                     "RADAR_BRIDGE_KEY": s["hermes_bridge_key"]})
        if radar_analysis(cfg) and rd.get("platforms", True) and hermes_restricted(cfg) == "packages":
            (STACK / "egress").mkdir(parents=True, exist_ok=True)
            services["radar"]["volumes"].append("./egress:/egress")
            services["radar"]["environment"]["RADAR_EGRESS"] = "/egress/radar.txt"
    if "m365" in active:
        a = m365_app(cfg)
        services["m365"] = {
            "image": IMAGES["m365"], "restart": "unless-stopped", "networks": ["formica"],
            "build": {"context": str(HOME / "app" / "services" / "m365")},
            "command": ["--http", "3000", "--org-mode", *([] if "mail_write" in m365_areas(cfg) else ["--read-only"]),
                        "--enable-dynamic-registration",
                        "--public-url", webui_url(cfg) + M365_PATH,
                        # download links for files and mail attachments, served on their own port inside the
                        # network only (not through Caddy); m365read turns them into text
                        "--enable-attachment-urls", "--attachment-port", "3001",
                        "--enabled-tools", "^(" + "|".join([M365_TOOLS[x] for x in m365_areas(cfg)]
                                                           + ["get-download-url"]) + ")"],
            "environment": {"MS365_MCP_TENANT_ID": a["tenant"], "MS365_MCP_CLIENT_ID": a["client_id"],
                            "MS365_MCP_CLIENT_SECRET": a["client_secret"],
                            "MS365_MCP_ALLOWED_REDIRECT_URIS": m365_redirect(cfg),
                            "MS365_MCP_ATTACHMENT_URL_BASE": "http://m365:3001"}}
        services["m365guard"] = {  # Open WebUI talks to the guard; it checks the mail-writing calls
            "image": IMAGES["m365guard"], "restart": "unless-stopped", "networks": ["formica"],
            "command": ["python3", "-u", "/app/guard.py"],
            "volumes": [str(HOME / "app" / "services" / "m365guard") + ":/app:ro"],
            "environment": {"MG_UPSTREAM": "http://m365:3000",
                            # attachments for drafts from links of "Dateien erzeugen" / DocuWare
                            **({"MG_FILES": "http://files:8000"}
                               if "files" in active and "mail_write" in m365_areas(cfg) else {})},
            "deploy": {"resources": {"limits": {"memory": "256m"}}}}
        services["m365read"] = {
            "image": IMAGES["m365read"], "restart": "unless-stopped", "networks": ["formica"],
            "command": ["python3", "-u", "/app/server.py"],
            "volumes": [str(HOME / "app" / "services" / "m365read") + ":/app:ro"],
            "environment": {"MR_KEY": s["m365read_key"], "MR_INTERNAL": "m365",
                            "MR_DOCLING": "http://docling:5001" if cfg["rag"]["docling"] else ""},
            "deploy": {"resources": {"limits": {"memory": "512m"}}}}
        if g["access"] in ("acme", "cert"):
            # Open WebUI reaches the sign-in endpoints under the public name: inside the network that is Caddy
            services["caddy"]["networks"] = {"formica": {"aliases": [g["host"]]}}
    if "hermes-bridge" in active:
        services.update(hermes_services(cfg, active))
    if "hindsight" in active:
        services.update(hindsight_services(cfg))
    if "guard" in active:
        services["guard"] = guard_service(cfg)
    if "infra" in active:
        services["infra"] = infra_service(cfg)
    if "langfuse-web" in active:
        services.update(langfuse_services(cfg))
    if "hermes" in services and hermes_restricted(cfg):
        # what Hermes may still reach: Caddy (relays to the model etc.), search, memory, image service
        _rw, _relays, internal = hermes_relays(cfg)
        for name in {"caddy", "searxng"} | internal:
            if name in services:
                net = services[name].get("networks") or ["formica"]
                if isinstance(net, dict):
                    net[HERMES_NET] = {}
                elif HERMES_NET not in net:
                    services[name]["networks"] = [*net, HERMES_NET]
    custom_vols = []
    for cs in custom_solutions(cfg):
        if not cs.get("enabled", True):
            continue
        vols = []
        for v in cs.get("volumes") or []:
            vname = f"custom_{cs['id']}_{v['name']}"
            custom_vols.append(vname)
            vols.append(f"{vname}:{v['path']}")
        svc = {"image": cs["image"], "restart": "unless-stopped", "networks": ["formica"]}
        if cs.get("env"):
            svc["environment"] = dict(cs["env"])
        if vols:
            svc["volumes"] = vols
        if cs.get("gpu"):
            svc["deploy"] = {"resources": {"reservations": {"devices": [
                {"driver": "nvidia", "count": "all", "capabilities": ["gpu"]}]}}}
        services["custom-" + cs["id"]] = svc

    for name, extra in (cfg.get("extra_env") or {}).items():
        if name in services and extra:
            services[name].setdefault("environment", {}).update(extra)

    code_restart(services)
    return {
        "name": PROJECT,
        "services": services,
        "volumes": {v: {} for v in ("caddy_data", "caddy_config", "openwebui_data", "postgres_data",
                                    "qdrant_data", "embeddings_models", "whisper_models", "n8n_data", "terminal_home",
                                    "files_data", "images_models", "hermes_data", "hindsight_db",
                                    "hindsight_cache", "hermes_sandbox_lib", "hermes_sandbox_certs",
                                    "hermes_bridge_tokens", "radar_data", "langfuse_db", "langfuse_clickhouse",
                                    "langfuse_clickhouse_logs", "langfuse_redis", "langfuse_minio",
                                    *custom_vols)},
        "networks": {"formica": {}, **({HERMES_NET: {"internal": True}} if any(
            HERMES_NET in (sv.get("networks") or []) for sv in services.values()) else {})},
    }


# Own environment variables (Einstellungen > Erweitert): per service, on top of Formica's
EXTRA_SERVICES = ("open-webui", "docling", "qdrant", "embeddings", "postgres", "caddy")
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# changing these breaks the wiring between the services (empty start, no documents)
CRITICAL_ENV = {"DATABASE_URL", "VECTOR_DB", "QDRANT_URI", "QDRANT_API_KEY", "WEBUI_SECRET_KEY",
                "POSTGRES_PASSWORD", "POSTGRES_USER", "POSTGRES_DB", "QDRANT__SERVICE__API_KEY",
                "ENABLE_PERSISTENT_CONFIG", "LLAMA_CACHE"}


def clean_extra_env(raw) -> tuple[dict, list[str]]:
    """{service: [{key, value}]} from the form -> {service: {KEY: value}}, errors."""
    out, errs = {}, []
    if not isinstance(raw, dict):
        return out, errs
    for svc, rows in raw.items():
        if svc not in EXTRA_SERVICES or not isinstance(rows, list):
            continue
        env = {}
        for row in rows:
            key = str((row or {}).get("key", "")).strip()
            val = str((row or {}).get("value", ""))
            if not key:
                continue
            if not ENV_KEY.match(key):
                errs.append(f"{svc}: ungültiger Name „{key}“ (nur Buchstaben, Ziffern, _)")
                continue
            if "\n" in val:
                errs.append(f"{svc}: {key} darf keinen Zeilenumbruch enthalten")
                continue
            env[key] = val
        if env:
            out[svc] = env
    return out, errs


SECRET_NAME = re.compile(r"(KEY|SECRET|PASSWORD|TOKEN)", re.I)


def managed_env(cfg: dict) -> dict:
    """The variables Formica itself sets, per service: name, value, secret or not."""
    base = dict(cfg, extra_env={})
    secrets_ = {v for v in cfg["secrets"].values() if v} | {v for v in (cfg["backend"]["key"],
                                                                         cfg["rag"].get("embedding_key")) if v}
    out = {}
    for name, svc in render_compose(base)["services"].items():
        rows = []
        for k, v in sorted((svc.get("environment") or {}).items()):
            v = str(v)
            secret = bool(SECRET_NAME.search(k)) and v not in ("none", "") or any(x in v for x in secrets_)
            rows.append({"key": k, "value": v, "secret": secret})
        out[name] = rows
    return out


def render(cfg: dict) -> None:
    (STACK / "caddy").mkdir(parents=True, exist_ok=True)
    head = ("# Erzeugt von Formica " + version() + ". Nicht von Hand ändern:\n"
            "# Formica schreibt die Datei bei jedem Übernehmen neu.\n")
    compose = STACK / "compose.yaml"
    compose.write_text(head + to_yaml(render_compose(cfg)) + "\n")
    os.chmod(compose, 0o600)  # holds the database passwords
    (STACK / "caddy" / "Caddyfile").write_text(render_caddyfile(cfg))
    bundle = ca_bundle_text(cfg)
    if bundle:
        CA_BUNDLE.write_text(bundle)
    if openui_local(cfg):
        (OPENUI_DIR / "dist").mkdir(parents=True, exist_ok=True)  # bind mount; filled by openui_sync
    (STACK / "searxng").mkdir(parents=True, exist_ok=True)
    (STACK / "searxng" / "settings.yml").write_text(
        "# Erzeugt von Formica\nuse_default_settings: true\n"
        f"server:\n  secret_key: \"{cfg['secrets']['searxng_secret']}\"\n  limiter: false\n  image_proxy: false\n"
        "search:\n  safe_search: 0\n  formats:\n    - html\n    - json\n"
        "ui:\n  default_locale: de\n")


# --------------------------------------------------------------------------
# Docker
# --------------------------------------------------------------------------

def compose_cmd(*args: str) -> list[str]:
    return ["docker", "compose", "-p", PROJECT, "-f", str(STACK / "compose.yaml"), *args]


SECRET_FIELD = re.compile(r"(^|_)(key|secret|password|token|api_key)$", re.I)
INVISIBLE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x1f\x7f\u00a0\u200b-\u200f\u2028-\u202f\u2060-\u2064\ufeff]")


def clean_secrets(obj, path: str = "") -> tuple:
    """Keys, secrets and passwords as typed: copied from a web page or a terminal they often carry
    invisible characters (escape sequences of a paste, zero-width spaces, a non-breaking space, a line
    break), which then fail as a puzzling 401. Returns the cleaned data and the fields that had any."""
    found = []

    def walk(o, where):
        if isinstance(o, dict):
            return {k: walk(v, f"{where}.{k}" if where else k) if not (isinstance(v, str) and SECRET_FIELD.search(k))
                    else fix(v, f"{where}.{k}" if where else k) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v, f"{where}[{i}]") for i, v in enumerate(o)]
        return o

    def fix(v: str, where: str) -> str:
        c = INVISIBLE.sub("", v)
        if c != v and c.strip() != v.strip():
            found.append(where)
        return c.strip()
    return walk(obj, path), found


def nvidia_runtime() -> bool:
    """Docker on this server can hand an NVIDIA GPU to containers (container toolkit installed)."""
    code, out = run(["docker", "info", "--format", "{{json .Runtimes}}"], timeout=20)
    return code == 0 and "nvidia" in out


def run(cmd: list[str], timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr)
    except FileNotFoundError:
        return 127, "docker ist nicht installiert oder nicht erreichbar."
    except subprocess.TimeoutExpired:
        return 124, "Zeitüberschreitung."


class Job:
    """One long-running action at a time (apply, pull), its output for the UI."""

    def __init__(self):
        self.name = ""
        self.running = False
        self.ok = None
        self.lines: list[str] = []
        self.started = 0.0
        self.on_ok = None

    def start(self, name: str, steps: list[list[str]], on_ok=None) -> bool:
        with _lock:
            if self.running:
                return False
            self.name, self.running, self.ok, self.lines, self.started = name, True, None, [], time.time()
            self.on_ok = on_ok
        event(f"{name} gestartet")
        threading.Thread(target=self._run, args=(steps,), daemon=True).start()
        return True

    def _run(self, steps):
        ok = True
        for cmd in steps:
            if callable(cmd):  # a step in Python (backup, restore): logs through the job
                try:
                    if cmd(self.lines.append) is False:
                        ok = False
                        break
                except Exception as e:  # noqa: BLE001 - shown in the job log
                    ok = False
                    self.lines.append(f"Fehler: {e}")
                    break
                continue
            shown = ["docker", "compose", *cmd[6:]] if cmd[:2] == ["docker", "compose"] else cmd
            self.lines.append("$ " + " ".join(shown))
            try:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                for line in p.stdout:
                    self.lines.append(line.rstrip())
                    if len(self.lines) > 2000:
                        del self.lines[:500]
                if p.wait() != 0:
                    ok = False
                    self.lines.append(f"Fehler (Exit-Code {p.returncode})")
                    break
            except FileNotFoundError:
                ok = False
                self.lines.append("docker ist nicht erreichbar.")
                break
        event(f"{self.name}: {'erfolgreich' if ok else 'fehlgeschlagen'}", "info" if ok else "error")
        if ok and self.on_ok:
            try:
                self.on_ok()
            except Exception as e:  # noqa: BLE001
                log(f"Job {self.name}: {e}")
        self.ok, self.running = ok, False
        log(f"Job {self.name}: {'ok' if ok else 'Fehler'}")

    def state(self) -> dict:
        return {"name": self.name, "running": self.running, "ok": self.ok,
                "lines": self.lines[-400:], "started": self.started}


JOB = Job()


CADDY_MARK = HOME / "caddy-loaded.sha256"


def _caddy_hash() -> str:
    f = STACK / "caddy" / "Caddyfile"
    return hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else ""


def caddy_stale() -> bool:
    try:
        return CADDY_MARK.read_text().strip() != _caddy_hash()
    except OSError:
        return True  # unknown (before 0.5.11): restart once


def caddy_mark(log) -> bool:
    CADDY_MARK.write_text(_caddy_hash() + "\n")
    return True


def apply_stack(pull: bool = False) -> bool:
    cfg = load_config()
    render(cfg)
    steps = []
    if pull:
        steps.append(compose_cmd("pull", "--ignore-buildable"))
    steps.append(compose_cmd("up", "-d", "--remove-orphans", "--build"))
    if caddy_stale():
        # a bind-mounted file: compose does not notice the change by itself. Compared with what Caddy
        # last loaded, not with the file before rendering: a Formica update renders on start already.
        steps.append(compose_cmd("restart", "caddy"))
    steps.append(caddy_mark)
    if solution_conf(cfg, "genui")["enabled"] or openui_state().get("installed"):
        steps.append(openui_sync)  # the tool lives inside Open WebUI, not in a container of its own
    if cfg["chat"].get("skills", True):
        steps.append(skills_sync)
    fst = functions_state()
    if any(solution_conf(cfg, sid)["enabled"] or (fst.get(sid) or {}).get("installed") for sid in FORMICA_FILTERS):
        steps.append(functions_sync)  # the filters live inside Open WebUI
    if solution_conf(cfg, "m365")["enabled"]:
        steps.append(m365_sync)
    if solution_conf(cfg, "docuware")["enabled"] and \
            solution_conf(cfg, "docuware")["settings"].get("auth", "oauth") == "oauth":
        steps.append(docuware_sync)
    if wanted_groups(cfg):
        steps.append(groups_sync)
    if solution_conf(cfg, "radar")["enabled"]:
        steps.append(radar_access)
    if solution_conf(cfg, "infra")["enabled"]:
        steps.append(infra_access)
    if user_sso(cfg):
        steps.append(user_names_fix)
    if hermes_sandbox(cfg):
        steps.append(sandbox_image_sync)
    if pull and cfg["cleanup"].get("auto", True):  # the containers run on the new images now
        steps.append(cleanup_step)
    if pull:  # freshly pulled: compare again
        steps.append(lambda log: (check_images(force=True), True)[1])
    def done():
        c = load_config()
        c["applied"] = time.strftime("%Y-%m-%d %H:%M")
        save_config(c)

    return JOB.start("Aktualisieren" if pull else "Übernehmen", steps, done)


# --------------------------------------------------------------------------
# OpenUI: Generative UI as a tool inside Open WebUI
# --------------------------------------------------------------------------
# Open WebUI has no setting to preinstall a tool, so Formica uses its API like
# an admin would: with a short-lived token of the kind Open WebUI issues for its
# own automations (signed with WEBUI_SECRET_KEY, bound to the admin's session
# stamp), sent from inside the container to localhost.

OPENUI_DIR = STACK / "caddy" / "openui"   # served by Caddy under OPENUI["path"]
OPENUI_CACHE = HOME / "cache" / "openui"
OPENUI_STATE = HOME / "openui.json"
OPENUI_NAME = "OpenUI – Interaktive Antworten"

_OWUI_CALL = r"""
import json, sys, urllib.error, urllib.request
a = json.load(sys.stdin)
body = None if a.get("body") is None else json.dumps(a["body"]).encode()
req = urllib.request.Request("http://localhost:8080" + a["path"], data=body, method=a["method"],
                             headers={"Authorization": "Bearer " + a["token"], "Content-Type": "application/json"})
try:
    r = urllib.request.urlopen(req, timeout=120)
    print(json.dumps({"status": r.status, "body": r.read().decode("utf-8", "replace")}))
except urllib.error.HTTPError as e:
    print(json.dumps({"status": e.code, "body": e.read().decode("utf-8", "replace")}))
except Exception as e:
    print(json.dumps({"status": 0, "body": str(e)}))
"""


def openui_state() -> dict:
    try:
        return json.loads(OPENUI_STATE.read_text())
    except (OSError, ValueError):
        return {}


def _openui_save_state(**kw) -> None:
    st = {**openui_state(), **kw, "time": time.strftime("%Y-%m-%d %H:%M")}
    OPENUI_STATE.write_text(json.dumps(st, indent=1))


def _download(url: str, timeout: int = 180) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"Formica/{version()}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


OPENUI_NO_REPEAT = (
    "The user already sees all figures, tables and charts of the embed. Do NOT repeat its content "
    "(no table, no list of the numbers, no headings) in your text answer: write one or two sentences "
    "at most, plus links that are not in the embed (e.g. a download link). Repeating it shows everything twice.")


def openui_patch(src: str) -> str:
    """Formica's additions to the pinned tool: the model must not write the embed's content once more as text."""
    a = "briefly describe what the user sees - do NOT echo the source code."
    b = ('f"code. Instead, briefly describe what the visualization shows in plain "\n'
         '            f"language.')
    if a in src:
        src = src.replace(a, a + "\n        " + OPENUI_NO_REPEAT, 1)
    if b in src:
        src = src.replace(b, b + " " + OPENUI_NO_REPEAT.replace('"', "'") + " ", 1)
    return src


def openui_tool_source() -> str:
    """tool.py of the OpenUI team at a pinned commit (not shipped with Formica: the repo has no license),
    with Formica's additions (openui_patch)."""
    return openui_patch(_openui_tool_raw())


def _openui_tool_raw() -> str:
    OPENUI_CACHE.mkdir(parents=True, exist_ok=True)
    cached = OPENUI_CACHE / f"tool-{OPENUI['tool_sha256'][:12]}.py"
    if cached.exists() and hashlib.sha256(cached.read_bytes()).hexdigest() == OPENUI["tool_sha256"]:
        return cached.read_text()
    data = _download(OPENUI["tool"])
    if hashlib.sha256(data).hexdigest() != OPENUI["tool_sha256"]:
        raise RuntimeError("tool.py von GitHub hat nicht die erwartete Prüfsumme, nicht installiert")
    cached.write_bytes(data)
    return data.decode()


def openui_bundle(log) -> None:
    """Renderer and styles (MIT) from npm into the folder Caddy serves."""
    dist = OPENUI_DIR / "dist"
    want = OPENUI["files"]
    if all((dist / f).exists() and hashlib.sha256((dist / f).read_bytes()).hexdigest() == h for f, h in want.items()):
        return
    log(f"OpenUI: lade Renderer {OPENUI['version']} von npm")
    with tarfile.open(fileobj=io.BytesIO(_download(OPENUI["bundle"])), mode="r:gz") as tar:
        got = {}
        for f in want:
            m = tar.extractfile(f"package/dist/{f}")
            got[f] = m.read() if m else b""
        lic = tar.extractfile("package/LICENSE")
        lic = lic.read() if lic else b""
    for f, h in want.items():
        if hashlib.sha256(got[f]).hexdigest() != h:
            raise RuntimeError(f"{f} hat nicht die erwartete Prüfsumme, nicht installiert")
    dist.mkdir(parents=True, exist_ok=True)
    for f, data in got.items():
        (dist / f).write_bytes(data)
    if lic:
        (OPENUI_DIR / "LICENSE").write_bytes(lic)


def owui_call(token: str, method: str, path: str, body=None, timeout: int = 150) -> tuple[int, str]:
    """An API call from inside the Open WebUI container (no port, TLS or proxy in between)."""
    try:
        p = subprocess.run(compose_cmd("exec", "-T", "open-webui", "python3", "-c", _OWUI_CALL),
                           input=json.dumps({"token": token, "method": method, "path": path, "body": body}),
                           capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return 0, str(e)
    line = (p.stdout.strip().splitlines() or [""])[-1]
    try:
        r = json.loads(line)
        return r["status"], r["body"]
    except (ValueError, KeyError):
        return 0, (p.stdout + p.stderr).strip()[-300:]


def owui_admin() -> tuple[str, str | None] | None:
    """The first active admin of Open WebUI and its session stamp."""
    sql = ('SELECT u.id, a.session_stamp IS NULL, coalesce(a.session_stamp, \'\') FROM "user" u '
           "JOIN auth a ON a.id = u.id WHERE u.role = 'admin' AND a.active ORDER BY u.created_at LIMIT 1")
    code, out = run(compose_cmd("exec", "-T", "postgres", "psql", "-U", "openwebui", "-d", "openwebui",
                                "-At", "-F", "\t", "-c", sql), timeout=30)
    if code != 0:
        raise RuntimeError("Datenbank von Open WebUI nicht erreichbar: " + out.strip()[-200:])
    rows = [ln.split("\t") for ln in out.splitlines() if ln.count("\t") == 2]
    if not rows:
        return None
    uid, is_null, stamp = rows[0]
    return uid, (None if is_null == "t" else stamp)


def owui_token(cfg: dict, uid: str, stamp: str | None, ttl: int = 600) -> str:
    def b64(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).rstrip(b"=").decode()
    now = int(time.time())
    head = b64({"alg": "HS256", "typ": "JWT"}) + "." + b64(
        {"id": uid, "typ": "automation", "session_stamp": stamp, "exp": now + ttl, "iat": now,
         "jti": secrets.token_hex(16)})
    sig = hmac.new(cfg["secrets"]["webui_secret"].encode(), head.encode(), hashlib.sha256).digest()
    return head + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()


def openui_sync(log) -> bool:
    """Install, update or remove the OpenUI tool in Open WebUI. Never fails the whole job:
    the stack runs without it, the state shows what is missing."""
    cfg = load_config()
    gu = solution_conf(cfg, "genui")
    tid = OPENUI["tool_id"]
    try:
        if gu["enabled"] and openui_local(cfg):
            openui_bundle(log)
        tool = openui_tool_source() if gu["enabled"] else ""
        log("OpenUI: warte auf Open WebUI")
        for _ in range(60):
            code, _b = owui_call("-", "GET", "/health", timeout=20)
            if code == 200:
                break
            time.sleep(3)
        else:
            raise RuntimeError("Open WebUI antwortet nicht")
        adm = owui_admin()
        if not adm:
            msg = ("In Open WebUI gibt es noch keinen Admin. Nach der ersten Anmeldung hier "
                   "„Jetzt einrichten“ klicken.")
            log("OpenUI: " + msg)
            _openui_save_state(error=msg)
            return True
        token = owui_token(cfg, *adm)
        if not gu["enabled"]:
            code, body = owui_call(token, "DELETE", f"/api/v1/tools/id/{tid}/delete")
            if code not in (200, 401, 404):
                raise RuntimeError(f"Entfernen: {code} {body[:200]}")
            log("OpenUI: Werkzeug aus Open WebUI entfernt")
            _openui_save_state(installed=False, error="")
            return True
        public = [{"principal_type": "user", "principal_id": "*", "permission": "read"}]
        form = {"id": tid, "name": OPENUI_NAME, "content": tool, "access_grants": public,
                "meta": {"description": "Antwortet mit interaktiven Diagrammen, Tabellen, Formularen und Karten "
                                        "(OpenUI Lang), eingerichtet von Formica"}}
        code, body = owui_call(token, "GET", f"/api/v1/tools/id/{tid}")
        if code == 200:
            cur = json.loads(body or "{}")
            if cur.get("content") != tool or cur.get("name") != OPENUI_NAME:
                code, body = owui_call(token, "POST", f"/api/v1/tools/id/{tid}/update", form)
                if code != 200:
                    raise RuntimeError(f"Aktualisieren: {code} {body[:300]}")
                log("OpenUI: Werkzeug aktualisiert")
        else:
            code, body = owui_call(token, "POST", "/api/v1/tools/create", form)
            if code != 200:
                raise RuntimeError(f"Anlegen: {code} {body[:300]}")
            log("OpenUI: Werkzeug in Open WebUI angelegt")
        code, body = owui_call(token, "POST", f"/api/v1/tools/id/{tid}/access/update", {"access_grants": public})
        if code != 200:
            log(f"OpenUI: Freigabe für alle Benutzer fehlgeschlagen ({code})")
        base = openui_base(cfg)
        code, body = owui_call(token, "POST", f"/api/v1/tools/id/{tid}/valves/update", {"cdn_base_url": base})
        if code != 200:
            raise RuntimeError(f"Einstellungen: {code} {body[:300]}")
        log(f"OpenUI: Renderer von {base}")
        _openui_save_state(installed=True, version=OPENUI["version"], base=base, error="")
        event("OpenUI in Open WebUI eingerichtet")
    except Exception as e:  # noqa: BLE001 - reported in the job log and the solution card
        log(f"OpenUI: {e}")
        _openui_save_state(error=str(e))
        event(f"OpenUI: {e}", "warn")
    return True


# --------------------------------------------------------------------------
# Filters in Open WebUI: Datenschutz-Prüfung (guard) and Langfuse
# --------------------------------------------------------------------------
# Both are Open WebUI "functions" of type filter, global for all models. Formica writes their code and
# valves from its own settings on every "Übernehmen"; edits inside Open WebUI are overwritten.

FUNCTIONS_DIR = HERE / "functions"
FUNCTIONS_STATE = HOME / "functions.json"
FORMICA_FILTERS = {"guard": ("formica_guard", "Formica Datenschutz"), "langfuse": ("formica_langfuse", "Formica Langfuse")}


def functions_state() -> dict:
    try:
        return json.loads(FUNCTIONS_STATE.read_text())
    except (OSError, ValueError):
        return {}


def _functions_save(sid: str, **kw) -> None:
    st = functions_state()
    st[sid] = {**(st.get(sid) or {}), **kw, "time": time.strftime("%Y-%m-%d %H:%M")}
    FUNCTIONS_STATE.write_text(json.dumps(st, indent=1))


def filter_valves(cfg: dict, sid: str) -> dict:
    st = solution_conf(cfg, sid)["settings"]
    if sid == "guard":
        return {"priority": -10, "url": "http://guard:8000/check", "key": cfg["secrets"]["guard_key"],
                "mode": st.get("mode") or "mask", "groups_off": st.get("groups_off") or "",
                "groups_report": st.get("groups_report") or "", "groups_mask": st.get("groups_mask") or "",
                "groups_block": st.get("groups_block") or "", "admins": st.get("admins") or "",
                "scope": st.get("scope") or "new", "fail": st.get("fail") or "open", "timeout_s": 15,
                "notify": bool(st.get("notify", True))}
    return {"priority": 50, "url": "http://langfuse-web:3000", "public_key": cfg["secrets"]["langfuse_pk"],
            "secret_key": cfg["secrets"]["langfuse_sk"], "content": st.get("content") or "metadata",
            "groups": st.get("groups") or "", "users": st.get("users") or "email",
            "environment": re.sub(r"[^a-z0-9_-]", "-", (cfg["general"].get("name") or "formica").lower())[:40] or "formica"}


def functions_sync(log) -> bool:
    """Install, update or remove Formica's filters in Open WebUI. Never fails the whole job."""
    cfg = load_config()
    try:
        code, _b = 0, ""
        for _ in range(60):
            code, _b = owui_call("-", "GET", "/health", timeout=20)
            if code == 200:
                break
            time.sleep(3)
        else:
            raise RuntimeError("Open WebUI antwortet nicht")
        adm = owui_admin()
        if not adm:
            msg = "In Open WebUI gibt es noch keinen Admin. Nach der ersten Anmeldung „Übernehmen“ klicken."
            for sid in FORMICA_FILTERS:
                if solution_conf(cfg, sid)["enabled"]:
                    _functions_save(sid, error=msg)
            log("Filter: " + msg)
            return True
        token = owui_token(cfg, *adm)
    except Exception as e:  # noqa: BLE001
        log(f"Filter: {e}")
        for sid in FORMICA_FILTERS:
            _functions_save(sid, error=str(e))
        return True
    for sid, (fid, name) in FORMICA_FILTERS.items():
        try:
            on = solution_conf(cfg, sid)["enabled"]
            code, body = owui_call(token, "GET", f"/api/v1/functions/id/{fid}")
            exists = code == 200
            if not on:
                if exists:
                    code, body = owui_call(token, "DELETE", f"/api/v1/functions/id/{fid}/delete")
                    log(f"{name}: aus Open WebUI entfernt" if code == 200 else f"{name}: Entfernen {code} {body[:200]}")
                _functions_save(sid, installed=False, error="")
                continue
            content = (FUNCTIONS_DIR / f"{fid}.py").read_text()
            form = {"id": fid, "name": name, "content": content,
                    "meta": {"description": "Eingerichtet und gepflegt von Formica (Einstellungen dort)"}}
            cur = json.loads(body or "{}") if exists else {}
            if not exists:
                code, body = owui_call(token, "POST", "/api/v1/functions/create", form)
                if code != 200:
                    raise RuntimeError(f"Anlegen: {code} {body[:300]}")
                cur = json.loads(body or "{}")
                log(f"{name}: in Open WebUI angelegt")
            elif cur.get("content") != content or cur.get("name") != name:
                code, body = owui_call(token, "POST", f"/api/v1/functions/id/{fid}/update", form)
                if code != 200:
                    raise RuntimeError(f"Aktualisieren: {code} {body[:300]}")
                cur = json.loads(body or "{}") or cur
                log(f"{name}: aktualisiert")
            code, body = owui_call(token, "POST", f"/api/v1/functions/id/{fid}/valves/update", filter_valves(cfg, sid))
            if code != 200:
                raise RuntimeError(f"Einstellungen: {code} {body[:300]}")
            code, body = owui_call(token, "GET", f"/api/v1/functions/id/{fid}")
            cur = json.loads(body or "{}") if code == 200 else cur
            if not cur.get("is_active"):
                owui_call(token, "POST", f"/api/v1/functions/id/{fid}/toggle")
            if not cur.get("is_global"):
                owui_call(token, "POST", f"/api/v1/functions/id/{fid}/toggle/global")
            code, body = owui_call(token, "GET", f"/api/v1/functions/id/{fid}")
            cur = json.loads(body or "{}") if code == 200 else {}
            if not (cur.get("is_active") and cur.get("is_global")):
                raise RuntimeError("Filter angelegt, aber nicht für alle Modelle eingeschaltet")
            _functions_save(sid, installed=True, error="")
            log(f"{name}: für alle Modelle eingeschaltet")
            event(f"{name} in Open WebUI eingerichtet")
        except Exception as e:  # noqa: BLE001 - shown in the solution card
            log(f"{name}: {e}")
            _functions_save(sid, error=str(e))
            event(f"{name}: {e}", "warn")
    return True


# --------------------------------------------------------------------------
# Microsoft 365: register Open WebUI as OAuth client of the M365 server
# --------------------------------------------------------------------------

def wanted_groups(cfg: dict) -> list[str]:
    """Open WebUI groups that n8n tools or Open Terminal are limited to."""
    n8n = [g for t in n8n_tools(cfg) for g in t["groups"]] if solution_conf(cfg, "n8n")["enabled"] else []
    rd = solution_conf(cfg, "radar")
    radar = split_groups(rd["settings"].get("view_groups") or "") if rd["enabled"] else []
    ic = solution_conf(cfg, "infra")
    infra = split_groups(ic["settings"].get("groups") or "") if ic["enabled"] else []
    return sorted(set(n8n) | set(terminal_groups(cfg)) | set(radar) | set(infra))


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def oauth_id_groups_cleanup(log) -> bool:
    """Delete the Open WebUI groups that the Entra sign-in created with an object ID as name (Entra sends IDs
    unless it is set to send display names). Only groups named like an ID and created automatically via OAuth."""
    cfg = load_config()
    try:
        token = owui_admin_token(cfg, log, "Gruppen aufräumen")
        if not token:
            return False
        code, body = owui_call(token, "GET", "/api/v1/groups/")
        if code != 200:
            raise RuntimeError(f"Gruppen lesen: {code} {body[:200]}")
        doomed = [g for g in json.loads(body) if UUID_RE.match(g.get("name") or "")
                  and "created automatically via OAuth" in (g.get("description") or "")]
        n = 0
        for g in doomed:
            code, body = owui_call(token, "DELETE", f"/api/v1/groups/id/{g['id']}/delete")
            if code == 200:
                n += 1
            else:
                log(f"{g['name']}: {code} {body[:160]}")
        msg = f"Open WebUI: {n} automatisch angelegte Gruppe(n) mit ID als Namen gelöscht"
        log(msg)
        event(msg)
        return True
    except Exception as e:  # noqa: BLE001
        log(f"Gruppen aufräumen: {e}")
        return False


def groups_sync(log) -> bool:
    """Read the ids of the Open WebUI groups that n8n tools and Open Terminal are limited to;
    restart Open WebUI if they changed."""
    cfg = load_config()
    wanted = wanted_groups(cfg)
    if not wanted:
        return True
    try:
        token = owui_admin_token(cfg, log, "Gruppen")
        if not token:
            return True
        code, body = owui_call(token, "GET", "/api/v1/groups/")
        if code != 200:
            raise RuntimeError(f"Gruppen lesen: {code} {body[:200]}")
        ids = {g.get("name"): g.get("id") for g in json.loads(body or "[]") if g.get("name") and g.get("id")}
        missing = [g for g in wanted if g not in ids]
        if missing:
            log("Gruppen: diese gibt es in Open WebUI (noch) nicht: " + ", ".join(missing)
                + " – bis dahin sehen nur Admins die Werkzeuge bzw. das Open Terminal dafür.")
        new = {g: ids[g] for g in wanted if g in ids}
        if new != {g: v for g, v in owui_groups().items() if g in wanted}:
            OWUI_GROUPS.write_text(json.dumps({**owui_groups(), **new}, indent=1))
            render(cfg)
            code, out = run(compose_cmd("up", "-d", "open-webui"), timeout=300)
            if code != 0:
                raise RuntimeError("Open WebUI neu starten: " + out.strip()[-300:])
            log("Gruppen zugeordnet, Open WebUI neu gestartet")
    except Exception as e:  # noqa: BLE001 - the tools and the terminal then stay admin-only
        log(f"Gruppen: {e}")
        event(f"Gruppen für Werkzeuge/Open Terminal: {e}", "warn")
    return True


DW_ID = "docuware"   # Open WebUI's OAuth client key mcp:docuware -> callback /oauth/clients/mcp:docuware/callback
DW_SCOPE = "docuware.platform dwprofile openid offline_access"
DW_STATE = HOME / "docuware.json"


def docuware_state() -> dict:
    try:
        return json.loads(DW_STATE.read_text())
    except (OSError, ValueError):
        return {}


def docuware_key(cfg: dict) -> str:
    dw = solution_conf(cfg, "docuware")["settings"]
    raw = f"{webui_url(cfg)}|{dw.get('url')}|{dw.get('client_id')}|{dw.get('client_secret')}|{DW_SCOPE}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def docuware_redirect(cfg: dict) -> str:
    return webui_url(cfg) + f"/oauth/clients/mcp:{DW_ID}/callback"


def docuware_sync(log) -> bool:
    """App registration: Open WebUI learns DocuWare's sign-in (discovery through the DocuWare MCP server,
    which points to DocuWare's Identity Service) with the client ID and secret given in Formica."""
    cfg = load_config()
    dw = solution_conf(cfg, "docuware")["settings"]
    if docuware_state().get("key") == docuware_key(cfg):
        return True
    try:
        token = owui_admin_token(cfg, log, "DocuWare")
        if not token:
            return True
        probe = "import urllib.request as u; u.urlopen('http://docuware:8000/health', timeout=5)"
        for _ in range(30):
            p = subprocess.run(compose_cmd("exec", "-T", "open-webui", "python3", "-c", probe),
                               capture_output=True, text=True, timeout=30)
            if p.returncode == 0:
                break
            time.sleep(3)
        else:
            raise RuntimeError("DocuWare-Dienst antwortet nicht (Logs → docuware)")
        code, body = owui_call(token, "POST", "/api/v1/configs/oauth/clients/register?type=mcp",
                               {"url": "http://docuware:8000/mcp", "client_id": DW_ID,
                                "client_secret": dw["client_secret"], "oauth_scope": DW_SCOPE})
        info = {}
        try:
            info = json.loads(body or "{}")
        except ValueError:
            pass
        if code != 200 or not info.get("oauth_client_info"):
            raise RuntimeError(f"Anmeldung bei Open WebUI einrichten: {code} {str(info.get('detail') or body)[:300]}"
                               " (prüfen: erreicht Open WebUI den DocuWare-Server, vertraut es dessen Zertifikat?)")
        DW_STATE.write_text(json.dumps({"key": docuware_key(cfg), "client_info": info["oauth_client_info"],
                                        "time": time.strftime("%Y-%m-%d %H:%M")}, indent=1))
        render(cfg)
        code, out = run(compose_cmd("up", "-d", "open-webui"), timeout=300)
        if code != 0:
            raise RuntimeError("Open WebUI neu starten: " + out.strip()[-300:])
        log("DocuWare: Anmeldung in Open WebUI eingerichtet. Benutzer verbinden sich im Chat einmal mit DocuWare.")
        event("DocuWare (App-Registrierung) in Open WebUI eingerichtet")
    except Exception as e:  # noqa: BLE001
        log(f"DocuWare: {e}")
        DW_STATE.write_text(json.dumps({**docuware_state(), "error": str(e)}, indent=1))
        event(f"DocuWare: {e}", "warn")
    return True


DW_PROBE = r"""
import json, os, ssl, sys, urllib.error, urllib.parse, urllib.request
a = json.load(sys.stdin)
ca = "/etc/formica/ca-bundle.pem"
ctx = ssl.create_default_context(cafile=ca if os.path.exists(ca) else None)
res = []
def add(name, ok, detail=""):
    res.append({"name": name, "ok": ok, "detail": detail})
def call(u, data=None):
    req = urllib.request.Request(u, data=data, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx if u.startswith("https") else None) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
def decode(pem):
    import tempfile
    f = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
    f.write(pem); f.close()
    try:
        d = ssl._ssl._test_decode_cert(f.name)
    finally:
        os.unlink(f.name)
    cn = lambda x: ", ".join(v for rdn in x for k, v in rdn if k == "commonName") or "?"
    return cn(d["subject"]), cn(d["issuer"]), d.get("notAfter", "")
def own_cas():
    if not os.path.exists(ca):
        return None
    import re
    txt = open(ca, errors="replace").read()
    i = min([x for x in (txt.find("# Kette des eigenen"), txt.find("# Eigene Zertifizierungsstellen")) if x >= 0] or [len(txt)])
    out = []
    for pem in re.findall(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", txt[i:], re.S):
        try:
            out.append(decode(pem + "\n"))
        except Exception as e:
            out.append(("nicht lesbar: " + str(e)[:60], "", ""))
    return out
def diag(u):
    import socket
    h = urllib.parse.urlparse(u)
    host, port = h.hostname, h.port or 443
    c = ssl.create_default_context(); c.check_hostname = False; c.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=10) as so, c.wrap_socket(so, server_hostname=host) as t:
            sub, iss, exp = decode(ssl.DER_cert_to_PEM_cert(t.getpeercert(True)))
        srv = f"{host} zeigt ein Zertifikat für „{sub}“, ausgestellt von „{iss}“ (gültig bis {exp})."
    except Exception as e:
        srv, iss = f"Zertifikat von {host} nicht lesbar ({e}).", ""
    cas = own_cas()
    if cas is None:
        return srv + " Open WebUI hat KEINE eigene Zertifikatsliste: Zertifikate unter Einstellungen > Interne Zertifizierungsstellen eintragen, speichern und übernehmen."
    if not cas:
        return srv + " In der Liste von Open WebUI steht keine eigene Zertifizierungsstelle: Stamm- und Zwischenzertifikat eintragen, speichern und übernehmen."
    names = "; ".join(f"„{s}“ (von „{i}“, bis {x})" if i else s for s, i, x in cas)
    hint = ""
    if iss and iss not in [s for s, _, _ in cas]:
        hint = f" Es fehlt „{iss}“: genau dieses Zertifikat zusätzlich eintragen."
    elif iss:
        hint = (" Der Aussteller ist eingetragen; dann fehlt dessen Stammzertifikat oder es ist ein anderes Zertifikat gleichen Namens"
                " (z. B. eine erneuerte CA): das aktuelle Zertifikat von der CA exportieren.")
    return srv + " Open WebUI vertraut zusätzlich: " + names + "." + hint
def why(e, u=""):
    r = getattr(e, "reason", e)
    if isinstance(r, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(r):
        return "Zertifikat nicht vertraut (" + str(getattr(r, "verify_message", "") or r)[:80] + "). " + (diag(u) if u else "")
    return str(r)[:200]
def main():
    try:
        code, _ = call("http://docuware:8000/health")
        add("DocuWare-Dienst von Formica läuft", code == 200, "" if code == 200 else f"Antwort {code}")
    except Exception as e:
        add("DocuWare-Dienst von Formica läuft", False, why(e) + " (Logs > docuware)")
    try:
        code, body = call(a["url"] + "/Home/IdentityServiceInfo")
    except Exception as e:
        return add("Open WebUI erreicht DocuWare", False, why(e, a["url"]))
    if code != 200:
        return add("Open WebUI erreicht DocuWare", False, f"Antwort {code} von {a['url']}/Home/IdentityServiceInfo; Adresse prüfen (…/DocuWare/Platform)")
    ids = (json.loads(body).get("IdentityServiceUrl") or "").rstrip("/")
    add("Open WebUI erreicht DocuWare", True, a["url"])
    if not a.get("oauth"):
        return
    try:
        code, body = call(ids + "/.well-known/openid-configuration")
        tok = json.loads(body)["token_endpoint"] if code == 200 else ""
    except Exception as e:
        return add("Identity Service erreichbar", False, f"{ids}: {why(e, ids)}")
    if not tok:
        return add("Identity Service erreichbar", False, f"{ids}: Antwort {code}")
    add("Identity Service erreichbar", True, ids)
    data = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": a["client_id"],
                                   "client_secret": a["client_secret"]}).encode()
    try:
        code, body = call(tok, data)
    except Exception as e:
        return add("Client-ID und Secret", False, why(e, tok))
    try:
        err = json.loads(body).get("error", "")
    except ValueError:
        err = body[:100]
    if code == 200 or err in ("unauthorized_client", "invalid_scope", "unsupported_grant_type"):
        add("Client-ID und Secret", True, "von DocuWare angenommen")
    elif err == "invalid_client":
        add("Client-ID und Secret", False, "DocuWare kennt die Client-ID nicht oder das Secret ist falsch (Secret neu erzeugen und eintragen)")
    else:
        add("Client-ID und Secret", False, f"Antwort {code}: {err}")
main()
print(json.dumps(res))
"""


def docuware_check() -> dict:
    """Checks the way Open WebUI goes to DocuWare, from inside the Open WebUI container (same CA bundle)."""
    cfg = load_config()
    sol = solution_conf(cfg, "docuware")
    dw = sol["settings"]
    oauth = dw.get("auth", "oauth") == "oauth"
    checks = []
    if not sol.get("enabled"):
        return {"checks": [{"name": "DocuWare eingeschaltet", "ok": False, "detail": "Lösung einschalten und übernehmen"}]}
    if oauth:
        st = docuware_state()
        if st.get("key") == docuware_key(cfg):
            checks.append({"name": "Anmeldung in Open WebUI eingerichtet", "ok": True, "detail": f"am {st.get('time', '?')}"})
        else:
            checks.append({"name": "Anmeldung in Open WebUI eingerichtet", "ok": False,
                           "detail": st.get("error") or "noch nicht: auf „Übernehmen“ klicken. Bis dahin fehlt DocuWare im Chat."})
    payload = json.dumps({"url": re.sub(r"(?i)(/docuware/platform).*$", r"\1", (dw.get("url") or "").rstrip("/")), "oauth": oauth,
                          "client_id": dw.get("client_id", ""), "client_secret": dw.get("client_secret", "")})
    try:
        p = subprocess.run(compose_cmd("exec", "-T", "open-webui", "python3", "-c", DW_PROBE), input=payload,
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip()[-300:] or "Open WebUI läuft nicht")
        checks += json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:  # noqa: BLE001
        checks.append({"name": "Prüfung in Open WebUI", "ok": False, "detail": str(e)[:300]})
    if oauth and all(c["ok"] for c in checks):
        checks.append({"name": "Benutzer", "ok": True,
                       "detail": "Jeder verbindet sich im Chat einmal: Werkzeug-Symbol > DocuWare > verbinden. Vorher kennt das Modell die DocuWare-Werkzeuge nicht."})
    return {"checks": checks}


def m365_sync(log) -> bool:
    """Once per app/address: Open WebUI registers itself at the M365 server (dynamic client registration,
    what "Register Client" in its admin page does); Formica keeps the result and hands it to Open WebUI
    as tool server connection, then restarts Open WebUI with it."""
    cfg = load_config()
    if not solution_conf(cfg, "m365")["enabled"] or m365_state().get("key") == m365_key(cfg):
        return True
    try:
        token = owui_admin_token(cfg, log, "Microsoft 365")
        if not token:
            return True
        log("Microsoft 365: warte auf den M365-Server")
        probe = "import urllib.request as u; u.urlopen('http://m365:3000/', timeout=5)"
        for _ in range(40):
            p = subprocess.run(compose_cmd("exec", "-T", "open-webui", "python3", "-c", probe),
                               capture_output=True, text=True, timeout=30)
            if p.returncode == 0:
                break
            time.sleep(3)
        else:
            raise RuntimeError("M365-Server antwortet nicht (Logs → Microsoft 365)")
        code, body = owui_call(token, "POST", "/api/v1/configs/oauth/clients/register?type=mcp",
                               {"url": "http://m365:3000/mcp", "client_id": M365_ID})
        info = {}
        try:
            info = json.loads(body or "{}")
        except ValueError:
            pass
        if code != 200 or not info.get("oauth_client_info"):
            raise RuntimeError(f"Anmeldung bei Open WebUI registrieren: {code} {str(info.get('detail') or body)[:300]}"
                               " (prüfen: Open WebUI erreicht die eigene HTTPS-Adresse?)")
        M365_STATE.write_text(json.dumps({"key": m365_key(cfg), "client_info": info["oauth_client_info"],
                                          "time": time.strftime("%Y-%m-%d %H:%M")}, indent=1))
        render(cfg)
        code, out = run(compose_cmd("up", "-d", "open-webui"), timeout=300)
        if code != 0:
            raise RuntimeError("Open WebUI neu starten: " + out.strip()[-300:])
        log("Microsoft 365: in Open WebUI eingerichtet. Benutzer verbinden sich im Chat über das Werkzeug-Symbol.")
        event("Microsoft 365 in Open WebUI eingerichtet")
    except Exception as e:  # noqa: BLE001 - shown in the job log and the solution card
        log(f"Microsoft 365: {e}")
        M365_STATE.write_text(json.dumps({**m365_state(), "error": str(e)}, indent=1))
        event(f"Microsoft 365: {e}", "warn")
    return True


# --------------------------------------------------------------------------
# Updates of the container images
# --------------------------------------------------------------------------
# Asks the registries (Docker Hub, ghcr.io, ...) without pulling anything: is there a newer build under the
# same tag (latest, 17, 2 ...) than the one on this server, and for pinned versions (v0.12.4) is there a
# newer version? Checked every 12 hours in the background and on "Prüfen".

IMG_UPDATES = HOME / "image-updates.json"
IMG_LOCK = threading.Lock()
_IMG_RUNNING = threading.Event()
MANIFEST_TYPES = ", ".join([
    "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
SEMVER = re.compile(r"^(v?)(\d+)\.(\d+)\.(\d+)$")


def image_ref(image: str) -> tuple[str, str, str]:
    name, _, tag = image.rpartition(":") if ":" in image.split("/")[-1] else (image, "", "latest")
    first = name.split("/")[0]
    if "." in first or ":" in first or first == "localhost":
        reg, repo = first, name[len(first) + 1:]
    else:
        reg, repo = "registry-1.docker.io", name if "/" in name else "library/" + name
    return reg, repo, tag or "latest"


def _registry(reg: str, repo: str, path: str, method: str = "GET", accept: str = "", tokens: dict = {}):
    """A registry request, with the anonymous bearer token the registry asks for."""
    url = f"https://{reg}/v2/{repo}/{path}"
    for attempt in range(2):
        headers = {"User-Agent": f"Formica/{version()}", **({"Accept": accept} if accept else {})}
        if (reg, repo) in tokens:
            headers["Authorization"] = "Bearer " + tokens[(reg, repo)]
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers, method=method), timeout=20) as r:
                return r.status, r.headers, (r.read() if method == "GET" else b"")
        except urllib.error.HTTPError as e:
            ch = e.headers.get("WWW-Authenticate", "")
            if e.code != 401 or attempt or not ch.lower().startswith("bearer"):
                raise RuntimeError(f"{reg}: {e.code}") from None
            params = dict(re.findall(r'(\w+)="([^"]*)"', ch))
            q = urllib.parse.urlencode({k: v for k, v in params.items() if k in ("service", "scope")})
            with urllib.request.urlopen(f"{params.get('realm')}?{q}", timeout=20) as r:
                tok = json.loads(r.read())
            tokens[(reg, repo)] = tok.get("token") or tok.get("access_token") or ""
    raise RuntimeError(f"{reg}: keine Anmeldung")


def remote_digest(image: str) -> str:
    reg, repo, tag = image_ref(image)
    _st, headers, _b = _registry(reg, repo, f"manifests/{tag}", "HEAD", MANIFEST_TYPES)
    return headers.get("Docker-Content-Digest", "")


def newer_version(image: str) -> str:
    """For a pinned version (v0.12.4, 8.1.2): the newest stable version of the same form, if newer."""
    reg, repo, tag = image_ref(image)
    m = SEMVER.match(tag)
    if not m:
        return ""
    cur = tuple(int(x) for x in m.groups()[1:])
    best, best_tag, path = cur, "", "tags/list?n=1000"
    for _ in range(30):  # big repositories page their tags
        _st, headers, body = _registry(reg, repo, path)
        for t in json.loads(body or b"{}").get("tags") or []:
            mm = SEMVER.match(t)
            if mm and mm.group(1) == m.group(1):
                v = tuple(int(x) for x in mm.groups()[1:])
                if v > best:
                    best, best_tag = v, t
        nxt = re.search(r"<([^>]+)>;\s*rel=\"next\"", headers.get("Link", ""))
        if not nxt:
            break
        path = nxt.group(1).split(f"/v2/{repo}/", 1)[-1]
    return best_tag


def local_digests(image: str) -> list[str]:
    code, out = run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image], timeout=20)
    if code != 0:
        return []
    try:
        return [d.split("@", 1)[1] for d in json.loads(out.strip() or "[]") if "@" in d]
    except ValueError:
        return []


def images_in_use(cfg: dict) -> list[str]:
    try:
        services = render_compose(cfg)["services"].values()
    except Exception:  # noqa: BLE001 - an incomplete configuration: nothing to check
        return []
    return sorted({sv["image"] for sv in services if sv.get("image") and not sv.get("build")
                   and not sv["image"].endswith(":local")})


def image_updates() -> dict:
    try:
        return json.loads(IMG_UPDATES.read_text())
    except (OSError, ValueError):
        return {}


def check_images(force: bool = False) -> None:
    """Compare every image in use with its registry (in a thread; result in image-updates.json)."""
    if _IMG_RUNNING.is_set():
        return
    st = image_updates()
    if not force and time.time() - st.get("time", 0) < 12 * 3600:
        return

    def work():
        _IMG_RUNNING.set()
        try:
            res = {}
            for img in images_in_use(load_config()):
                r = {"update": False, "newer": "", "error": ""}
                try:
                    have = local_digests(img)
                    if not have:
                        r["error"] = "noch nicht heruntergeladen"
                    else:
                        r["update"] = remote_digest(img) not in have
                    r["newer"] = newer_version(img)
                except Exception as e:  # noqa: BLE001 - shown next to the image
                    r["error"] = str(e)[:120]
                res[img] = r
            n = sum(1 for r in res.values() if r["update"] or r["newer"])
            with IMG_LOCK:
                IMG_UPDATES.write_text(json.dumps({"time": time.time(), "images": res}, indent=1))
            if n:
                event(f"Updates für {n} Container-Image(s) verfügbar")
        finally:
            _IMG_RUNNING.clear()
    threading.Thread(target=work, daemon=True).start()


# --------------------------------------------------------------------------
# Starter skills in Open WebUI
# --------------------------------------------------------------------------
# Skills (control/skills/*.md) Formica creates once in Open WebUI, readable for everyone. After that they
# belong to the admins: Formica never overwrites one and does not bring back one that was deleted.

SKILLS_DIR = HERE / "skills"
SKILLS_STATE = HOME / "skills.json"


def starter_skills() -> list[dict]:
    out = []
    for f in sorted(SKILLS_DIR.glob("*.md")):
        text = f.read_text()
        meta, body = {}, text
        if text.startswith("---\n"):
            head, _, body = text[4:].partition("\n---\n")
            for line in head.splitlines():
                k, _, v = line.partition(":")
                meta[k.strip()] = v.strip()
        out.append({"id": "formica-" + f.stem, "name": meta.get("name") or f.stem,
                    "description": meta.get("description", ""), "content": body.strip() + "\n"})
    return out


def skills_state() -> dict:
    try:
        return json.loads(SKILLS_STATE.read_text())
    except (OSError, ValueError):
        return {}


def owui_admin_token(cfg: dict, log, label: str) -> str | None:
    """A short-lived admin token for Open WebUI's API, once it answers; None without an admin yet."""
    for _ in range(60):
        code, _b = owui_call("-", "GET", "/health", timeout=20)
        if code == 200:
            break
        time.sleep(3)
    else:
        raise RuntimeError("Open WebUI antwortet nicht")
    adm = owui_admin()
    if not adm:
        log(f"{label}: In Open WebUI gibt es noch keinen Admin; beim nächsten „Übernehmen“ nach der ersten Anmeldung.")
        return None
    return owui_token(cfg, *adm)


def skills_sync(log) -> bool:
    cfg = load_config()
    st = skills_state()
    done = set(st.get("installed") or [])
    todo = [k for k in starter_skills() if k["id"] not in done]
    if not cfg["chat"].get("skills", True) or not todo:
        return True
    try:
        token = owui_admin_token(cfg, log, "Skills")
        if not token:
            return True
        public = [{"principal_type": "user", "principal_id": "*", "permission": "read"}]
        for k in todo:
            code, body = owui_call(token, "GET", f"/api/v1/skills/id/{k['id']}")
            if code != 200:
                code, body = owui_call(token, "POST", "/api/v1/skills/create",
                                       {**k, "is_active": True, "access_grants": public,
                                        "meta": {"tags": ["formica"]}})
                if code == 409:  # a skill of that name exists already: the admins' one stays
                    log(f"Skills: „{k['name']}“ gibt es schon, übersprungen")
                elif code != 200:
                    raise RuntimeError(f"{k['name']}: {code} {body[:200]}")
                else:
                    log(f"Skills: „{k['name']}“ angelegt")
            done.add(k["id"])
        SKILLS_STATE.write_text(json.dumps({"installed": sorted(done), "time": time.strftime("%Y-%m-%d %H:%M")},
                                           indent=1))
    except Exception as e:  # noqa: BLE001 - the stack runs without skills; next apply tries again
        log(f"Skills: {e}")
        event(f"Skills: {e}", "warn")
    return True


# --------------------------------------------------------------------------
# Backup and restore
# --------------------------------------------------------------------------

BACKUPS = HOME / "backups"
# re-downloadable on the next start: not worth the space
BACKUP_SKIP = {"embeddings_models", "whisper_models", "images_models", "hindsight_cache", "caddy_config",
               "hermes_sandbox_lib", "hermes_sandbox_certs",  # work containers: their files are in hermes_data
               "hermes_bridge_tokens"}  # users' sign-ins for Hermes: not in a backup, they sign in again
HELPER = "alpine:3"  # tar inside the volumes
RCLONE = "rclone/rclone:latest"
VOLUME_LABEL = {"radar_data": "Ausschreibungs-Radar (Ausschreibungen, Bewertungen, Status)","postgres_data": "Open WebUI (Benutzer, Chats)", "openwebui_data": "Open WebUI (Dateien, Uploads)",
                "qdrant_data": "Wissensdatenbanken (Vektoren)", "hermes_data": "Hermes (Profile, Gedächtnis, Skills)",
                "hindsight_db": "Hindsight (Langzeitgedächtnis)", "n8n_data": "n8n (Workflows)",
                "terminal_home": "Open Terminal (Arbeitsordner der Benutzer)",
                "files_data": "Erzeugte Dateien", "caddy_data": "Zertifikate (Caddy)"}


def stack_volumes() -> list[str]:
    """Formica's Docker volumes (short names), without the re-downloadable ones."""
    code, out = run(["docker", "volume", "ls", "--filter", f"label=com.docker.compose.project={PROJECT}",
                     "--format", "{{.Name}}"], timeout=20)
    names = [n.strip()[len(PROJECT) + 1:] for n in out.splitlines() if n.strip().startswith(PROJECT + "_")] if code == 0 else []
    return sorted(n for n in names if n not in BACKUP_SKIP)


def rclone_env(b: dict) -> dict:
    """The backup target as an rclone remote named T, given as environment."""
    t = b["target"]
    env = {"RCLONE_CONFIG_T_TYPE": t}
    if t == "sftp":
        env.update(RCLONE_CONFIG_T_HOST=b["host"], RCLONE_CONFIG_T_USER=b["user"],
                   RCLONE_CONFIG_T_PORT=str(b.get("port") or 22), RCLONE_CONFIG_T_PASS=b["secret"],
                   RCLONE_CONFIG_T_SHELL_TYPE="unix")
    elif t == "smb":
        env.update(RCLONE_CONFIG_T_HOST=b["host"], RCLONE_CONFIG_T_USER=b["user"], RCLONE_CONFIG_T_PASS=b["secret"],
                   RCLONE_CONFIG_T_DOMAIN=b.get("domain") or "WORKGROUP")
        if b.get("port"):
            env["RCLONE_CONFIG_T_PORT"] = str(b["port"])
    elif t == "webdav":
        env.update(RCLONE_CONFIG_T_URL=b["host"], RCLONE_CONFIG_T_USER=b["user"], RCLONE_CONFIG_T_PASS=b["secret"],
                   RCLONE_CONFIG_T_VENDOR="other")
    elif t == "s3":
        env.update(RCLONE_CONFIG_T_PROVIDER=b.get("s3_provider") or "Other", RCLONE_CONFIG_T_ACCESS_KEY_ID=b["user"],
                   RCLONE_CONFIG_T_SECRET_ACCESS_KEY=b["secret"], RCLONE_CONFIG_T_ENDPOINT=b.get("s3_endpoint") or "",
                   RCLONE_CONFIG_T_REGION=b.get("s3_region") or "", RCLONE_CONFIG_T_NO_CHECK_BUCKET="true")
    return env


def rclone_path(b: dict, sub: str = "") -> str:
    base = b.get("path", "").strip("/")
    if b["target"] == "s3":
        base = "/".join(x for x in (b.get("s3_bucket", "").strip("/"), base) if x)
    return "T:" + "/".join(x for x in (base, sub) if x)


def rclone(b: dict, *args: str, mounts: list | None = None, timeout: int = 3600) -> tuple[int, str]:
    """rclone in a container; passwords are obscured first (rclone wants them so for sftp/smb/webdav)."""
    env = rclone_env(b)
    if "RCLONE_CONFIG_T_PASS" in env and env["RCLONE_CONFIG_T_PASS"]:
        code, out = run(["docker", "run", "--rm", RCLONE, "obscure", env["RCLONE_CONFIG_T_PASS"]], timeout=120)
        if code:
            return code, out
        env["RCLONE_CONFIG_T_PASS"] = out.strip().splitlines()[-1]
    cmd = ["docker", "run", "--rm"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    for m in mounts or []:
        cmd += ["-v", m]
    return run(cmd + [RCLONE, *args], timeout=timeout)


def _pipe(producer: list, consumer: list, log, env: dict | None = None) -> bool:
    """producer | consumer, both as processes (openssl here, tar in a container)."""
    p1 = subprocess.Popen(producer, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    p2 = subprocess.Popen(consumer, stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p1.stdout.close()
    out2, err2 = p2.communicate()
    err1 = p1.stderr.read()
    p1.wait()
    for e in (err1, err2):
        if e and e.strip():
            log(e.decode(errors="replace").strip()[-500:])
    return p1.returncode == 0 and p2.returncode == 0


def backup_sets(local: bool = True) -> list[dict]:
    out = []
    if local and BACKUPS.exists():
        for d in sorted(BACKUPS.iterdir(), reverse=True):
            m = d / "manifest.json"
            if d.is_dir() and m.exists():
                try:
                    info = json.loads(m.read_text())
                except ValueError:
                    continue
                info["size"] = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
                out.append(info)
    return out


def remote_sets(b: dict) -> tuple[list, str]:
    code, out = rclone(b, "lsf", "--dirs-only", rclone_path(b), timeout=120)
    if code:
        return [], out.strip()[-300:]
    return sorted((x.strip("/") for x in out.split() if re.match(r"^\d{8}-\d{6}/?$", x.strip())), reverse=True), ""


def backup_job(reason: str = "manuell"):
    """The steps of one backup: stop, archive every volume (+ config), start, copy, prune."""
    def step(log) -> bool:
        cfg = load_config()
        b = cfg["backup"]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = BACKUPS / stamp
        dest.mkdir(parents=True, exist_ok=True)
        vols = stack_volumes()
        enc = bool(b.get("password"))
        envp = {**os.environ, "FORMICA_BACKUP_PW": b.get("password") or ""}
        ssl = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt", "-pass", "env:FORMICA_BACKUP_PW"]
        log(f"Sicherung {stamp} ({reason}): {len(vols)} Volumes{', verschlüsselt' if enc else ''}")
        # config.json holds every key and password: it is part of the set (encrypted if a password is set)
        if enc:
            r = subprocess.run(ssl + ["-in", str(CONFIG), "-out", str(dest / "config.json.enc")], env=envp,
                               capture_output=True, text=True)
            if r.returncode:
                log(r.stderr)
                return False
        else:
            shutil.copy2(CONFIG, dest / "config.json")
            os.chmod(dest / "config.json", 0o600)
        log("Dienste anhalten (konsistente Sicherung)")
        code, out = run(compose_cmd("stop"), timeout=600)
        if code:
            log(out)
        ok, done = True, []
        try:
            for v in vols:
                name = f"{v}.tar.gz" + (".enc" if enc else "")
                tar = ["docker", "run", "--rm", "-v", f"{PROJECT}_{v}:/v:ro", HELPER, "tar", "czf", "-", "-C", "/v", "."]
                log(f"  {v} …")
                with open(dest / name, "wb") as f:
                    if enc:
                        p = subprocess.Popen(tar, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                        q = subprocess.Popen(ssl, stdin=p.stdout, stdout=f, stderr=subprocess.PIPE, env=envp)
                        p.stdout.close()
                        _, e2 = q.communicate()
                        e1 = p.stderr.read()
                        p.wait()
                        good = p.returncode == 0 and q.returncode == 0
                        if not good:
                            log((e1 + e2).decode(errors="replace")[-400:])
                    else:
                        r = subprocess.run(tar, stdout=f, stderr=subprocess.PIPE)
                        good = r.returncode == 0
                        if not good:
                            log(r.stderr.decode(errors="replace")[-400:])
                if not good:
                    ok = False
                    break
                done.append({"name": v, "file": name, "size": (dest / name).stat().st_size})
        finally:
            log("Dienste wieder starten")
            code, out = run(compose_cmd("start"), timeout=900)
            if code:
                log(out)
        (dest / "manifest.json").write_text(json.dumps({
            "id": stamp, "created": int(time.time()), "version": version(), "reason": reason, "encrypted": enc,
            "volumes": done, "complete": ok, "host": cfg["general"]["host"]}, indent=2))
        if not ok:
            log("Sicherung unvollständig.")
            return False
        if b["target"] != "none":
            log(f"Kopieren nach {b['target']}: {rclone_path(b, stamp)}")
            code, out = rclone(b, "copy", f"/data/{stamp}", rclone_path(b, stamp), mounts=[f"{BACKUPS}:/data:ro"])
            log(out.strip()[-600:] or "kopiert")
            if code:
                return False
            sets, err = remote_sets(b)
            for old in sets[int(b.get("keep_remote") or 30):]:
                rclone(b, "purge", rclone_path(b, old), timeout=600)
                log(f"  entfernt am Ziel: {old}")
        for old in [x["id"] for x in backup_sets()][int(b.get("keep_local") or 7):]:
            shutil.rmtree(BACKUPS / old, ignore_errors=True)
            log(f"  entfernt hier: {old}")
        c = load_config()
        c.setdefault("backup_state", {})["last"] = {"id": stamp, "ok": True, "at": int(time.time())}
        save_config(c)
        log("Fertig.")
        return True
    return step


def restore_job(set_id: str, volumes: list, with_config: bool, remote: bool):
    def step(log) -> bool:
        cfg = load_config()
        b = cfg["backup"]
        src = BACKUPS / set_id
        if remote:
            log(f"Lade {set_id} vom Ziel …")
            src.mkdir(parents=True, exist_ok=True)
            code, out = rclone(b, "copy", rclone_path(b, set_id), f"/data/{set_id}", mounts=[f"{BACKUPS}:/data"])
            log(out.strip()[-600:])
            if code:
                return False
        man = json.loads((src / "manifest.json").read_text())
        envp = {**os.environ, "FORMICA_BACKUP_PW": b.get("password") or ""}
        dec = ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "env:FORMICA_BACKUP_PW"]
        if man.get("encrypted") and not b.get("password"):
            log("Die Sicherung ist verschlüsselt: bitte zuerst das Backup-Passwort eintragen.")
            return False
        if man.get("encrypted"):  # check the password before anything is touched
            r = subprocess.run(dec + ["-in", str(src / "config.json.enc")], env=envp, capture_output=True)
            if r.returncode:
                log("Entschlüsseln fehlgeschlagen: falsches Backup-Passwort? Es wurde nichts verändert.")
                return False
        new_cfg = None
        if with_config:
            if man.get("encrypted"):
                r = subprocess.run(dec + ["-in", str(src / "config.json.enc")], env=envp, capture_output=True)
                if r.returncode:
                    log("Entschlüsseln fehlgeschlagen: falsches Backup-Passwort?")
                    return False
                new_cfg = json.loads(r.stdout)
            else:
                new_cfg = json.loads((src / "config.json").read_text())
        log("Dienste anhalten")
        run(compose_cmd("stop"), timeout=600)
        if new_cfg is not None:
            # keep the backup settings of this server (target, password), take everything else
            new_cfg["backup"] = cfg["backup"]
            save_config(new_cfg)
            render(load_config())
            log("Einstellungen (mit allen Schlüsseln und Konten) wiederhergestellt")
        run(compose_cmd("up", "--no-start"), timeout=900)  # creates missing volumes (new server)
        wanted = [v for v in man["volumes"] if not volumes or v["name"] in volumes]
        for v in wanted:
            log(f"  {v['name']} …")
            # unpack beside the old data first; only a complete archive replaces it
            untar = ["docker", "run", "--rm", "-i", "-v", f"{PROJECT}_{v['name']}:/v", HELPER, "sh", "-c",
                     "set -e; rm -rf /v/.formica-restore; mkdir /v/.formica-restore; "
                     "tar xzf - -C /v/.formica-restore; "
                     "find /v -mindepth 1 -maxdepth 1 ! -name .formica-restore -exec rm -rf {} +; "
                     "cd /v/.formica-restore; for f in .[!.]* ..?* *; do [ -e \"$f\" ] && mv \"$f\" /v/; done; "
                     "cd /; rmdir /v/.formica-restore"]
            if man.get("encrypted"):
                if not _pipe(dec + ["-in", str(src / v["file"])], untar, log, envp):
                    return False
            else:
                with open(src / v["file"], "rb") as f:
                    r = subprocess.run(untar, stdin=f, capture_output=True)
                if r.returncode:
                    log(r.stderr.decode(errors="replace")[-400:])
                    return False
        log("Dienste starten")
        code, out = run(compose_cmd("up", "-d", "--remove-orphans"), timeout=1800)
        log(out.strip()[-800:])
        return code == 0
    return step


class BackupScheduler:
    """Starts the nightly backup at the set time (checked every 30 seconds)."""

    def __init__(self):
        self.done_day = ""
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            time.sleep(30)
            try:
                cfg = load_config()
                b = cfg["backup"]
                today = time.strftime("%Y-%m-%d")
                if not b["enabled"] or not cfg.get("applied") or self.done_day == today:
                    continue
                if time.strftime("%H:%M") >= (b.get("time") or "02:30") and \
                        time.strftime("%H:%M") < _add_minutes(b.get("time") or "02:30", 60):
                    if JOB.start("Sicherung (Zeitplan)", [backup_job("Zeitplan")]):
                        self.done_day = today
            except Exception as e:  # noqa: BLE001
                log(f"Sicherung: {e}")


def _add_minutes(hhmm: str, minutes: int) -> str:
    h, m = (int(x) for x in hhmm.split(":"))
    t = min(h * 60 + m + minutes, 23 * 60 + 59)
    return f"{t // 60:02d}:{t % 60:02d}"


# modules that run an image registered under another name
MODULE_IMAGE = {"hermes-init": "hermes", "hermes-bridge": "hermes-bridge-slim"}


def services_status() -> list[dict]:
    state = {}
    if (STACK / "compose.yaml").exists():
        code, out = run(compose_cmd("ps", "-a", "--format", "json"), timeout=20)
        if code == 0:
            out = out.strip()
            items = []
            if out.startswith("["):
                items = json.loads(out)
            else:
                items = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
            for it in items:
                state[it.get("Service")] = {
                    "state": it.get("State", ""),
                    "status": it.get("Status", ""),
                    "health": it.get("Health", ""),
                    "image": it.get("Image", ""),
                }
    cfg = load_config()
    active = set(enabled_services(cfg))
    rows = [(n, l, d, o, IMAGES.get(MODULE_IMAGE.get(n, n), "")) for n, l, d, o in MODULES]
    rows += [("custom-" + c["id"], c.get("label") or c["id"], c.get("desc") or "Eigene Lösung", True, c["image"])
             for c in custom_solutions(cfg)]
    out = []
    for name, label, desc, optional, image in rows:
        enabled = name in active
        st = state.get(name, {})
        if not enabled and not st:
            continue  # not part of this installation
        out.append({"name": name, "label": label, "desc": desc, "optional": optional,
                    "enabled": enabled, "state": st.get("state", "fehlt" if enabled else "aus"),
                    "status": st.get("status", ""), "health": st.get("health", ""), "image": image})
    return out


def solutions_status(cfg: dict) -> list[dict]:
    svc = {s["name"]: s for s in services_status()}
    out = []

    def overall(names, enabled):
        if not enabled:
            return "available"
        states = [svc.get(n, {}).get("state", "fehlt") for n in names if not n.endswith(("-model", "-init"))]
        if not states:  # nothing of its own runs here (e.g. images on MyrmidLM or an external service)
            return "running"
        if all(x == "running" for x in states):
            return "running"
        if any(x == "running" for x in states):
            return "partial"
        return "stopped"
    for cat in CATALOG:
        sc = solution_conf(cfg, cat["id"])
        members = [n for n in cat["services"] if n in enabled_services(cfg)] if sc["enabled"] else cat["services"]
        rt = next((r for r in web_routes(cfg) if r["id"] == cat["id"]), None)
        out.append({"id": cat["id"], "label": cat["label"], "desc": cat["desc"], "icon": cat["icon"],
                    "core": bool(cat.get("core")), "custom": False, "enabled": sc["enabled"],
                    "routing": sc["routing"] if cat.get("web") else None,
                    "settings": {**{k: (("********" if v else "") if k in ("client_secret", "password", "hermes_client_secret") else
                                        [{**t, "key": "********" if t.get("key") else ""} for t in v]
                                        if k == "tools" and isinstance(v, list) else
                                        [{**t, "token": "********" if t.get("token") else ""} for t in v]
                                        if k == "connections" and isinstance(v, list) else v)
                                    for k, v in sc["settings"].items() if k != "key"},
                                 **({"key_set": bool(sc["settings"].get("key"))} if "key" in sc["settings"] else {})},
                    "url": webui_url(cfg) if cat["id"] == "chat" else webui_url(cfg).rstrip("/") + "/radar/"
                    if cat["id"] == "radar" else (route_url(cfg, rt) if rt else None),
                    **({"radar_model": radar_model(cfg)} if cat["id"] == "radar" else {}),
                    **({"agent_url": hermes_agent_url(cfg)} if cat["id"] == "hermes" else {}),
                    **({"ui_key": cfg["secrets"]["hindsight_ui"]} if cat["id"] == "hindsight" else {}),
                    **({"filter": functions_state().get(cat["id"]) or {}} if cat["id"] in FORMICA_FILTERS else {}),
                    **({"infra_types": INFRA_TYPES} if cat["id"] == "infra" else {}),
                    **({"guard_url": guard_myrmid_url(cfg), "guard_key": cfg["secrets"]["guard_key"],
                        "entities_all": GUARD_ENTITIES} if cat["id"] == "guard" else {}),
                    **({"lf_login": langfuse_admin_email(cfg), "lf_password": cfg["secrets"]["langfuse_admin"]}
                       if cat["id"] == "langfuse" else {}),
                    **({"m365": {"redirect": m365_redirect(cfg), "public": webui_url(cfg) + M365_PATH,
                                 "permissions": sorted({p for a in m365_areas(cfg) for p in M365_PERMISSIONS[a]}),
                                 "ready": m365_state().get("key") == m365_key(cfg),
                                 "error": "" if m365_state().get("key") == m365_key(cfg) else
                                 m365_state().get("error", ""),
                                 "own_app": bool(sc["settings"].get("client_id"))}}
                       if cat["id"] == "m365" else {}),
                    **({"hermes_redirect": hermes_redirect(cfg, cat["id"]),
                        "hermes_on": cat["id"] in hermes_connect(cfg)} if cat["id"] in ("docuware", "m365") else {}),
                    **({"dw_redirect": docuware_redirect(cfg),
                        "dw_error": "" if docuware_state().get("key") == docuware_key(cfg) else
                        docuware_state().get("error", "")} if cat["id"] == "docuware" else {}),
                    **({"openui": {**openui_state(), "local": openui_local(cfg), "base": openui_base(cfg),
                                   "https": webui_url(cfg).startswith("https://")}} if cat["id"] == "genui" else {}),
                    "state": ("partial" if cat["id"] == "genui" and sc["enabled"] and
                              (openui_state().get("error") or not openui_state().get("installed"))
                              else "partial" if cat["id"] in FORMICA_FILTERS and sc["enabled"] and
                              overall(members, True) == "running" and
                              ((functions_state().get(cat["id"]) or {}).get("error") or
                               not (functions_state().get(cat["id"]) or {}).get("installed"))
                              else overall(members, sc["enabled"])),
                    "members": [{"name": n, "label": next((m[1] for m in MODULES if m[0] == n), n),
                                 "state": svc.get(n, {}).get("state", "aus"),
                                 "image": IMAGES.get(MODULE_IMAGE.get(n, n), "")}
                                for n in members]})
    for c in custom_solutions(cfg):
        name = "custom-" + c["id"]
        rt = next((r for r in web_routes(cfg) if r["id"] == c["id"]), None)
        out.append({"id": c["id"], "label": c.get("label") or c["id"], "desc": c.get("desc") or c["image"],
                    "icon": "box", "core": False, "custom": True, "enabled": c.get("enabled", True),
                    "routing": c.get("routing"), "settings": {}, "url": route_url(cfg, rt) if rt else None,
                    "state": overall([name], c.get("enabled", True)), "spec": c,
                    "members": [{"name": name, "label": c.get("label") or c["id"],
                                 "state": svc.get(name, {}).get("state", "aus"), "image": c["image"]}]})
    return out


def parse_custom(data: dict, existing: list[dict]) -> tuple[dict | None, str]:
    """A custom solution from the form."""
    label = str(data.get("label") or "").strip()
    cid = str(data.get("id") or "").strip() or re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,30}$", cid):
        return None, "Name: bitte Buchstaben und Ziffern verwenden (wird zur ID)."
    if cid in CATALOG_BY_ID or cid in ("formica", "control"):
        return None, f"„{cid}“ ist schon vergeben."
    image = str(data.get("image") or "").strip()
    if not re.match(r"^[a-z0-9][a-z0-9_.\-/:@]*$", image):
        return None, "Image: z. B. nginx:alpine oder ghcr.io/user/app:1.2"
    port = int(data.get("port") or 0)
    if port and not (1 <= port <= 65535):
        return None, "Interner Port zwischen 1 und 65535."
    env, _errs = clean_extra_env({"open-webui": [
        {"key": ln.split("=", 1)[0].strip(), "value": ln.split("=", 1)[1] if "=" in ln else ""}
        for ln in str(data.get("env") or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]})
    if _errs:
        return None, "Umgebungsvariablen: " + "; ".join(e.split(": ", 1)[-1] for e in _errs)
    vols = []
    for ln in str(data.get("volumes") or "").splitlines():
        if not ln.strip():
            continue
        name, _, path = ln.partition(":")
        name, path = name.strip(), path.strip()
        if not re.match(r"^[a-z0-9][a-z0-9_-]*$", name) or not path.startswith("/"):
            return None, f"Volume „{ln.strip()}“: Format name:/pfad/im/container"
        vols.append({"name": name, "path": path})
    rt = data.get("routing") or {}
    routing = {"type": rt.get("type") if rt.get("type") in ("none", "port", "subdomain") else "none",
               "port": int(rt.get("port") or 0), "sub": str(rt.get("sub") or cid).strip()}
    if routing["type"] != "none" and not port:
        return None, "Für den Zugriff im Browser bitte den internen Port der Anwendung angeben."
    old = next((c for c in existing if c["id"] == cid), {})
    return {"id": cid, "label": label or cid, "desc": str(data.get("desc") or "").strip(), "image": image,
            "port": port, "env": env.get("open-webui", {}), "volumes": vols, "routing": routing,
            "gpu": bool(data.get("gpu")), "enabled": old.get("enabled", True)}, ""


def caddy_root_cert() -> str | None:
    code, out = run(compose_cmd("exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt"))
    return out if code == 0 and "BEGIN CERTIFICATE" in out else None


# --------------------------------------------------------------------------
# Backend test
# --------------------------------------------------------------------------

def test_backend(url: str, key: str) -> dict:
    url = normalize_backend_url(url)
    if not url:
        return {"ok": False, "error": "Keine Adresse angegeben."}
    req = urllib.request.Request(url + "/models", headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read())
        models = [m.get("id") for m in data.get("data", []) if m.get("id")]
        return {"ok": True, "url": url, "models": models}
    except urllib.error.HTTPError as e:
        msg = "API-Key falsch oder fehlt." if e.code in (401, 403) else f"HTTP {e.code}"
        return {"ok": False, "url": url, "error": msg}
    except Exception as e:  # noqa: BLE001 - shown to the admin
        return {"ok": False, "url": url, "error": f"Nicht erreichbar: {e}"}


# --------------------------------------------------------------------------
# System
# --------------------------------------------------------------------------

def _read(p) -> str:
    try:
        return Path(p).read_text().strip()
    except OSError:
        return ""


def cpu_temp() -> float | None:
    """CPU package temperature like MyrmidLM: hwmon, else thermal zones. None in VMs."""
    best = None
    for hw in Path("/sys/class/hwmon").glob("hwmon*"):
        if _read(hw / "name") not in ("k10temp", "coretemp", "zenpower", "cpu_thermal", "acpitz"):
            continue
        temps = {}
        for f in hw.glob("temp*_input"):
            label = _read(hw / f.name.replace("_input", "_label")) or f.name
            try:
                temps[label] = int(_read(f)) / 1000
            except ValueError:
                pass
        pick = next((v for k, v in temps.items() if k in ("Tdie", "Tctl")), None) \
            or max((v for k, v in temps.items() if k.startswith("Package")), default=None) \
            or next((v for _, v in sorted(temps.items())), None)
        if pick is not None and (best is None or pick > best):
            best = pick
    if best is None:
        for z in Path("/sys/class/thermal").glob("thermal_zone*"):
            if _read(z / "type") in ("x86_pkg_temp", "cpu-thermal", "cpu_thermal", "soc-thermal"):
                try:
                    v = int(_read(z / "temp")) / 1000
                except ValueError:
                    continue
                best = v if best is None else max(best, v)
    return round(best, 1) if best is not None else None


def cpu_name() -> str:
    for line in _read("/proc/cpuinfo").splitlines():
        if line.startswith("model name"):
            return re.sub(r"\s+", " ", line.split(":", 1)[1]).strip()
    return ""


DISK_RE = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
NET_SKIP = re.compile(r"^(lo|docker\d*|br-.*|veth.*|virbr.*|cni.*|flannel.*|tap.*|fw.*)$")


def _disk_bytes() -> tuple[int, int]:
    r = w = 0
    for line in _read("/proc/diskstats").splitlines():
        f = line.split()
        if len(f) > 9 and DISK_RE.match(f[2]):
            r += int(f[5]) * 512
            w += int(f[9]) * 512
    return r, w


def _net_bytes() -> tuple[int, int]:
    rx = tx = 0
    for line in _read("/proc/net/dev").splitlines()[2:]:
        name, data = line.split(":", 1)
        if NET_SKIP.match(name.strip()):
            continue
        f = data.split()
        rx += int(f[0])
        tx += int(f[8])
    return rx, tx


def _size(txt: str) -> float:
    """'1.5GiB' / '12.3kB' -> bytes (docker stats)."""
    m = re.match(r"([\d.]+)\s*([kKMGTP]?i?B)?", txt.strip())
    if not m:
        return 0.0
    n = float(m.group(1))
    unit = (m.group(2) or "B")
    mult = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
            "KiB": 1024, "kiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
    return n * mult.get(unit, 1)


class Monitor:
    """Live figures of this server, its containers and the model cluster,
    with five minutes of history (2 s steps). The expensive parts (docker
    stats, the cluster) only run while someone looks at the monitor."""

    HIST = 150

    def __init__(self):
        self.lock = threading.Lock()
        self.pct = None            # CPU usage, also used by the overview
        self.cores: list[float] = []
        self.host: dict = {"cpu_name": cpu_name()}
        self.hist = {k: [] for k in ("cpu", "ram", "disk_r", "disk_w", "net_rx", "net_tx", "temp")}
        self.containers: list[dict] = []
        self.cluster: dict = {}
        self.gpu = None
        self.gpu_hist: list = []
        self.viewed = 0.0
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._slow_loop, daemon=True).start()

    @staticmethod
    def _cpu_rows():
        rows = {}
        for line in _read("/proc/stat").splitlines():
            if line.startswith("cpu"):
                name, *vals = line.split()
                v = [int(x) for x in vals[:8]]
                rows[name] = (v[3] + v[4], sum(v))
        return rows

    def _push(self, k, v):
        h = self.hist[k]
        h.append(v)
        if len(h) > self.HIST:
            del h[0]

    def _loop(self):
        prev, t0 = self._cpu_rows(), time.time()
        d0, n0 = _disk_bytes(), _net_bytes()
        while True:
            time.sleep(2)
            cur, t1 = self._cpu_rows(), time.time()
            d1, n1 = _disk_bytes(), _net_bytes()
            span = max(0.5, t1 - t0)

            def usage(k):
                if k not in prev:
                    return 0.0
                di, dt = cur[k][0] - prev[k][0], cur[k][1] - prev[k][1]
                return round(100 * (1 - di / dt), 1) if dt > 0 else 0.0
            mem = {}
            for line in _read("/proc/meminfo").splitlines():
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0]) * 1024
            with self.lock:
                self.pct = usage("cpu")
                self.cores = [usage(k) for k in sorted((k for k in cur if k != "cpu"), key=lambda x: int(x[3:]))]
                total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
                self.host.update({
                    "cpu_pct": self.pct, "cores": self.cores, "cpu_temp_c": cpu_temp(),
                    "load": [float(x) for x in _read("/proc/loadavg").split()[:3]] or None,
                    "ram_total": total, "ram_used": total - avail,
                    "swap_total": mem.get("SwapTotal", 0), "swap_used": mem.get("SwapTotal", 0) - mem.get("SwapFree", 0),
                    "disk_r": max(0, d1[0] - d0[0]) / span, "disk_w": max(0, d1[1] - d0[1]) / span,
                    "net_rx": max(0, n1[0] - n0[0]) / span, "net_tx": max(0, n1[1] - n0[1]) / span,
                    "uptime": float((_read("/proc/uptime").split() or ["0"])[0]),
                })
                du = shutil.disk_usage(HOME if HOME.exists() else "/")
                self.host["disk_total"], self.host["disk_used"] = du.total, du.total - du.free
                self._push("cpu", self.pct)
                self._push("ram", round(100 * (total - avail) / total, 1) if total else None)
                self._push("disk_r", self.host["disk_r"])
                self._push("disk_w", self.host["disk_w"])
                self._push("net_rx", self.host["net_rx"])
                self._push("net_tx", self.host["net_tx"])
                self._push("temp", self.host["cpu_temp_c"])
            prev, t0, d0, n0 = cur, t1, d1, n1

    def _slow_loop(self):
        last_cluster = 0.0
        while True:
            watching = time.time() - self.viewed < 30
            if watching:
                try:
                    self._docker_stats()
                except Exception as e:  # noqa: BLE001
                    log(f"Monitor: docker stats: {e}")
            # the cluster always (the cockpit shows its GPU history), more often while watched
            if watching or time.time() - last_cluster >= 10:
                last_cluster = time.time()
                try:
                    self._cluster()
                except Exception as e:  # noqa: BLE001
                    self.cluster = {"error": str(e)[:200]}
                gpus = [g for h in self.cluster.get("hosts", []) for g in (h.get("stats") or {}).get("gpus") or []]
                util = [g.get("util_pct") for g in gpus if g.get("util_pct") is not None]
                self.gpu = round(sum(util) / len(util), 1) if util else None
                self.gpu_hist.append({"t": time.time(), "v": self.gpu})
                self.gpu_hist = [x for x in self.gpu_hist if time.time() - x["t"] <= 300]
            time.sleep(3)

    def _docker_stats(self):
        code, out = run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=30)
        if code != 0:
            return
        names = {"formica-control": "formica"}
        rows = []
        for line in out.splitlines():
            if not line.startswith("{"):
                continue
            d = json.loads(line)
            name = d.get("Name", "")
            m = re.match(rf"^{PROJECT}-(.+)-\d+$", name)
            svc = m.group(1) if m else names.get(name)
            if not svc:
                continue
            used, _, limit = d.get("MemUsage", "").partition("/")
            net_in, _, net_out = d.get("NetIO", "").partition("/")
            blk_r, _, blk_w = d.get("BlockIO", "").partition("/")
            rows.append({"service": svc, "cpu": float(d.get("CPUPerc", "0%").rstrip("%") or 0),
                         "mem": _size(used), "mem_limit": _size(limit), "mem_pct": float(d.get("MemPerc", "0%").rstrip("%") or 0),
                         "net_in": _size(net_in), "net_out": _size(net_out),
                         "blk_r": _size(blk_r), "blk_w": _size(blk_w), "pids": int(d.get("PIDs") or 0)})
        order = [m[0] for m in MODULES] + ["formica"]
        rows.sort(key=lambda r: order.index(r["service"]) if r["service"] in order else 99)
        self.containers = rows

    def _cluster(self):
        cfg = load_config()
        url = dashboard_url(cfg)
        if not url:
            self.cluster = {}
            return
        key = cfg["backend"]["key"]
        hdr = {"Authorization": f"Bearer {key}"} if key else {}

        def get(path):
            with urllib.request.urlopen(urllib.request.Request(url + path, headers=hdr), timeout=4) as r:
                return json.loads(r.read())
        st = get("/api/status")
        mon = get("/api/monitor")
        hosts, seen = [], set()
        all_hosts = ((st.get("hosts") or {}).get("hosts") or [])
        for h in all_hosts:
            s = h.get("stats") or {}
            if not s.get("host") or s["host"] in seen:
                continue
            seen.add(s["host"])
            hosts.append({"name": s["host"], "stats": s,
                          "wheres": [x.get("name") for x in all_hosts if (x.get("stats") or {}).get("host") == s["host"]]})
        self.cluster = {"url": url, "hosts": hosts, "requests": (mon.get("requests") or [])[:200],
                        "totals": mon.get("totals") or {}, "time": time.time()}

    def snapshot(self, light: bool = False) -> dict:
        if not light:
            self.viewed = time.time()
        with self.lock:
            return {"host": dict(self.host), "hist": {k: list(v) for k, v in self.hist.items()},
                    "containers": self.containers, "cluster": self.cluster,
                    "gpu": self.gpu, "gpu_hist": list(self.gpu_hist)}


MON = None


# --------------------------------------------------------------------------
# Updates of Formica itself
# --------------------------------------------------------------------------

UPDATE_URL = os.environ.get("FORMICA_UPDATE_URL", "https://raw.githubusercontent.com/Miki84/Formica/main")
_update = {"checked": 0.0, "latest": None, "notes": [], "error": None}


def vtuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


def parse_changelog(text: str, newer_than: str) -> list[dict]:
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^##\s+v?(\d+\.\d+\.\d+)", line)
        if m:
            cur = {"version": m.group(1), "items": []}
            if vtuple(cur["version"]) > vtuple(newer_than):
                out.append(cur)
            else:
                cur = None
        elif cur and line.strip().startswith("- "):
            cur["items"].append(line.strip()[2:])
    return out


def check_update(force: bool = False) -> dict:
    if force or time.time() - _update["checked"] > 3600:
        try:
            with urllib.request.urlopen(UPDATE_URL + "/VERSION", timeout=8) as r:
                latest = r.read().decode().strip()
            notes = []
            try:
                with urllib.request.urlopen(UPDATE_URL + "/CHANGELOG.md", timeout=8) as r:
                    notes = parse_changelog(r.read().decode(), version())
            except Exception:  # noqa: BLE001 - notes are optional
                pass
            _update.update(latest=latest, notes=notes, error=None)
        except Exception as e:  # noqa: BLE001
            _update["error"] = f"GitHub nicht erreichbar: {e}"
        _update["checked"] = time.time()
    latest = _update["latest"]
    return {"current": version(), "latest": latest,
            "available": bool(latest) and vtuple(latest) > vtuple(version()),
            "notes": _update["notes"], "error": _update["error"],
            "checked": _update["checked"], "git": (HOME / "app" / ".git").exists()}


# --------------------------------------------------------------------------
# Cleanup: old images
# --------------------------------------------------------------------------
# Every update pulls new images; the old ones stay on disk until removed. Formica only touches images of
# its own repositories (and untagged leftovers, which nothing can use any more), never those of other
# software on the same server, and never an image a container (running or stopped) still uses.

CLEANUP_MARK = HOME / "cleanup-version"   # Formica version the last automatic cleanup ran for
DISK_LOW_PCT, DISK_LOW_BYTES = 10, 5 * 1024 ** 3
_disk_warned = {"t": 0.0}


def _norm_ref(ref: str) -> str:
    """postgres:17, docker.io/library/postgres:17 -> postgres:17; no tag -> :latest."""
    ref = ref.removeprefix("docker.io/").removeprefix("library/")
    if ":" not in ref.rsplit("/", 1)[-1]:
        ref += ":latest"
    return ref


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit not in ("B", "KB") else f"{n:.0f} {unit}"
        n /= 1024
    return ""


def cleanup_plan(cfg: dict | None = None) -> dict:
    """What a cleanup would remove: old images of Formica's repositories and untagged images."""
    cfg = cfg or load_config()
    # kept: the images of the active solutions (switched-off ones are pulled again when switched on),
    # Formica itself and its helpers. All of Formica's repositories count as its own.
    pinned = {_norm_ref(r) for r in IMAGES.values()}
    try:
        keep = {_norm_ref(sv["image"]) for sv in render_compose(cfg)["services"].values() if sv.get("image")}
    except Exception:  # noqa: BLE001 - an incomplete configuration: keep every pinned image
        keep = set(pinned)
    keep |= {_norm_ref(RCLONE), _norm_ref(HELPER),
             "formica-control:local", "formica-control:previous", f"formica-control:{version()}"}
    repos = {r.rsplit(":", 1)[0] for r in keep | pinned}
    code, out = run(["docker", "ps", "-aq", "--no-trunc"], timeout=20)
    if code != 0:
        raise RuntimeError("Docker antwortet nicht: " + out.strip()[:200])
    used: set[str] = set()
    ids = out.split()
    if ids:
        code, out = run(["docker", "inspect", "--format", "{{.Image}}", *ids], timeout=60)
        used = set(out.split()) if code == 0 else set()
        if code != 0:
            raise RuntimeError("Container konnten nicht gelesen werden: " + out.strip()[:200])
    code, out = run(["docker", "image", "ls", "--no-trunc", "--format", "{{json .}}"], timeout=60)
    if code != 0:
        raise RuntimeError("Images konnten nicht gelesen werden: " + out.strip()[:200])
    by_id: dict[str, list[str]] = {}
    for line in out.splitlines():
        try:
            im = json.loads(line)
        except ValueError:
            continue
        repo, tag = im.get("Repository", "<none>"), im.get("Tag", "<none>")
        by_id.setdefault(im["ID"], []).append("" if repo == "<none>" or tag == "<none>" else _norm_ref(f"{repo}:{tag}"))
    remove, sizes = [], {}
    for iid, refs in by_id.items():
        if iid in used:
            continue
        named = [r for r in refs if r]
        if not named:  # untagged: an old build of a tag that has moved on
            remove.append({"ref": iid, "label": "ohne Namen (alter Stand)", "id": iid})
            continue
        ours = [r for r in named if r.rsplit(":", 1)[0] in repos or r.startswith("formica-")]  # also local builds
        if not ours or any(r in keep for r in named) or len(ours) < len(named):
            continue  # someone else's, still pinned, or also tagged for other software
        for r in ours:
            remove.append({"ref": r, "label": r, "id": iid})
    gone = sorted({x["id"] for x in remove})
    if gone:
        code, out = run(["docker", "image", "inspect", "--format", "{{.Id}} {{.Size}}", *gone], timeout=60)
        for line in out.splitlines():
            i, _, n = line.partition(" ")
            if n.isdigit():
                sizes[i] = int(n)
    total = sum(sizes.get(i, 0) for i in gone)
    for x in remove:
        x["size"] = _human(sizes.get(x["id"], 0))
    cache = ""
    code, out = run(["docker", "system", "df", "--format", "{{json .}}"], timeout=60)
    for line in out.splitlines() if code == 0 else []:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("Type") == "Build Cache":
            cache = d.get("Reclaimable", "")
    return {"images": [{k: x[k] for k in ("label", "size")} for x in remove], "_refs": [x["ref"] for x in remove],
            "bytes": total, "size": _human(total), "build_cache": cache, "disk": disk_state()}


def disk_state() -> dict:
    du = shutil.disk_usage(HOME if HOME.exists() else "/")
    pct = round(du.free * 100 / du.total, 1) if du.total else 100
    return {"free": du.free, "total": du.total, "free_pct": pct, "free_h": _human(du.free),
            "low": pct < DISK_LOW_PCT or du.free < DISK_LOW_BYTES}


def cleanup_step(log) -> bool:
    before = shutil.disk_usage(HOME if HOME.exists() else "/").free
    try:
        plan = cleanup_plan()
    except Exception as e:  # noqa: BLE001
        log(f"Aufräumen: {e}")
        return False
    refs = plan["_refs"]
    n_ok = 0
    for ref in refs:
        code, out = run(["docker", "image", "rm", ref], timeout=120)
        if code == 0:
            n_ok += 1
        else:  # e.g. just taken into use again: not an error for the whole cleanup
            log(f"Aufräumen: {ref[:60]} bleibt: {out.strip()[:160]}")
    code, out = run(["docker", "builder", "prune", "-f"], timeout=600)
    if code != 0:
        log(f"Aufräumen: Build-Cache: {out.strip()[:200]}")
    freed = shutil.disk_usage(HOME if HOME.exists() else "/").free - before
    msg = f"Aufgeräumt: {n_ok} alte Image(s) entfernt, {_human(max(freed, 0))} frei geworden"
    log(msg)
    event(msg)
    return True


AUDIT_FILE = "/app/backend/data/audit.log"  # inside the open-webui container (DATA_DIR)
_audit_pruned = {"t": 0.0}


def audit_prune(cfg: dict) -> None:
    """Open WebUI rotates the audit log at 10 MB but never deletes old files: once a day, by age."""
    if cfg["security"].get("audit", "off") == "off" or time.time() - _audit_pruned["t"] < 86400:
        return
    _audit_pruned["t"] = time.time()
    days = int(cfg["security"].get("audit_days") or 90)
    run(compose_cmd("exec", "-T", "open-webui", "find", "/app/backend/data", "-maxdepth", "1",
                    "-name", "audit.*.log", "-mtime", f"+{days}", "-delete"), timeout=60)


def cleanup_watch() -> None:
    """Automatic cleanup after a Formica update, and a check of the free disk space every 10 minutes."""
    time.sleep(90)  # let a starting stack settle (and a running update finish)
    while True:
        try:
            cfg = load_config()
            audit_prune(cfg)
            try:
                sandbox_idle_stop(cfg)
            except Exception as e:  # noqa: BLE001
                log(f"Arbeitscontainer: {e}")
            try:
                if solution_conf(cfg, "radar")["enabled"] and cfg.get("applied"):
                    radar_access()
            except Exception as e:  # noqa: BLE001
                log(f"Ausschreibungs-Radar, Zugriffe: {e}")
            try:
                if solution_conf(cfg, "infra")["enabled"] and cfg.get("applied"):
                    infra_access()
            except Exception as e:  # noqa: BLE001
                log(f"Infrastruktur, Zugriffe: {e}")
            auto = cfg["cleanup"].get("auto", True)
            new_version = (CLEANUP_MARK.read_text().strip() if CLEANUP_MARK.exists() else "") != version()
            d = disk_state()
            if d["low"] and time.time() - _disk_warned["t"] > 3600:
                _disk_warned["t"] = time.time()
                event(f"Speicherplatz knapp: nur noch {d['free_h']} frei ({d['free_pct']} %)"
                      + (" – Formica räumt alte Images auf" if auto else " – bitte „Aufräumen“ unter Übersicht → Updates"),
                      "warn")
            if auto and (new_version or d["low"]) and not JOB.running:
                if JOB.start("Aufräumen (automatisch)", [cleanup_step]):
                    CLEANUP_MARK.write_text(version() + "\n")
        except Exception as e:  # noqa: BLE001 - try again next round
            log(f"Aufräumen: {e}")
        time.sleep(600)


def sandbox_exec(*args, timeout: int = 60, stdin=None) -> tuple[int, str]:
    """A docker command in Formica's own Docker daemon for Hermes' work containers."""
    try:
        p = subprocess.run(compose_cmd("exec", "-T", "hermes-sandbox", "docker", *args), stdin=stdin,
                           capture_output=True, text=stdin is None, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return 124, str(e)
    out = p.stdout if isinstance(p.stdout, str) else (p.stdout or b"").decode(errors="replace")
    err = p.stderr if isinstance(p.stderr, str) else (p.stderr or b"").decode(errors="replace")
    return p.returncode, (out + err).strip()


ISOLATION_PROBE = r"""
import json, os, socket
out = []
for t in json.loads(os.environ["T"]):
    r = {"name": t["name"]}
    try:
        if t["kind"] == "proxy":
            s = socket.create_connection((t["proxy"], t["port"]), timeout=6)
            s.sendall(f"CONNECT {t['host']}:443 HTTP/1.1\r\nHost: {t['host']}:443\r\n\r\n".encode())
            line = s.recv(200).decode(errors="replace").split("\r\n")[0]
            s.close()
            code = int(line.split()[1]) if len(line.split()) > 1 and line.split()[1].isdigit() else 0
            r["result"] = "erlaubt" if code == 200 else ("gesperrt" if code in (403, 407) else f"Antwort {line[:40]}")
        else:
            fam = socket.AF_INET6 if ":" in t["host"] else socket.AF_INET
            infos = socket.getaddrinfo(t["host"], t["port"], fam, socket.SOCK_STREAM)
            s = socket.socket(fam, socket.SOCK_STREAM); s.settimeout(4)
            s.connect(infos[0][4]); s.close()
            r["result"] = "offen"
    except socket.gaierror:
        r["result"] = "zu (Name unbekannt)"
    except (OSError, ValueError) as e:
        r["result"] = "zu" if t["kind"] != "proxy" else "Proxy nicht erreichbar"
    out.append(r)
print(json.dumps(out))
"""


def host_gateway() -> str:
    code, out = run(["ip", "-4", "route", "show", "default"], timeout=5)
    m = re.search(r"via (\d+\.\d+\.\d+\.\d+)", out) if code == 0 else None
    return m.group(1) if m else ""


def host_of(url: str) -> tuple[str, int]:
    u = urllib.parse.urlsplit(url or "")
    return (u.hostname or "", u.port or (443 if u.scheme == "https" else 80)) if u.hostname else ("", 0)


def hermes_isolation(cfg: dict) -> dict:
    """The proof that only counts: what the work containers technically have mounted and can reach (a model
    refusing to read another user's file proves nothing). Lists every work container with its mounts and
    limits, then runs a network probe in a throwaway container with exactly their network setup."""
    if not hermes_sandbox(cfg):
        return {"error": "Arbeitscontainer sind nicht eingeschaltet (Hermes-Karte: eigener Arbeitscontainer je Benutzer)."}
    restricted = hermes_restricted(cfg) or "all"
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    report = {"time": now, "net": restricted, "containers": [], "network": [], "problems": []}
    code, out = sandbox_exec("ps", "-aq", "--filter", "label=hermes-profile", timeout=30)
    ids = out.split() if code == 0 else []
    if code != 0:
        report["problems"].append(f"Docker der Arbeitscontainer nicht erreichbar: {out[-200:]}")
    if ids:
        code, out = sandbox_exec("inspect", *ids, timeout=60)
        try:
            infos = json.loads(out) if code == 0 else []
        except ValueError:
            infos = []
        for c in infos:
            prof = (c.get("Config") or {}).get("Labels", {}).get("hermes-profile") or "?"
            hc = c.get("HostConfig") or {}
            mounts = [{"source": m.get("Source") or m.get("Name") or "", "dest": m.get("Destination") or "",
                       "rw": bool(m.get("RW"))} for m in c.get("Mounts") or []]
            own = [m for m in mounts if f"/profiles/{prof}/" in m["source"] + "/" or m["source"].endswith(f"/profiles/{prof}")]
            foreign = [m for m in mounts if m not in own]
            item = {"profile": prof, "name": (c.get("Name") or "").lstrip("/"),
                    "running": bool((c.get("State") or {}).get("Running")), "mounts": mounts,
                    "network": hc.get("NetworkMode") or "", "privileged": bool(hc.get("Privileged")),
                    "memory_mb": round((hc.get("Memory") or 0) / 1048576), "cpus": round((hc.get("NanoCpus") or 0) / 1e9, 2),
                    "ok": not foreign and not hc.get("Privileged")}
            if foreign:
                report["problems"].append(f"{prof}: bindet fremde Ordner ein: " + ", ".join(f"{m['source']} -> {m['dest']}" for m in foreign))
            if hc.get("Privileged"):
                report["problems"].append(f"{prof}: Container läuft privilegiert")
            report["containers"].append(item)
        profs = [c["profile"] for c in report["containers"]]
        for p in {x for x in profs if profs.count(x) > 1}:
            report["problems"].append(f"{p}: mehrere Arbeitscontainer")
    # network probe, with the work containers' own setup
    shut = restricted == "none"
    targets = [
        {"name": "Internet direkt (1.1.1.1:443)", "kind": "tcp", "host": "1.1.1.1", "port": 443,
         "expect": "offen" if restricted == "all" else "zu"},
        {"name": "Internet über IPv6", "kind": "tcp", "host": "2606:4700:4700::1111", "port": 443,
         "expect": "offen" if restricted == "all" else "zu", "soft": restricted == "all"},
    ]
    if restricted == "packages":
        dom = egress_domains(cfg).split(",")
        targets += [
            {"name": "Hermes-Proxy erreichbar", "kind": "tcp", "host": "hermes-egress", "port": 3128, "expect": "offen"},
            {"name": "über den Proxy: freigegebene Adresse (pypi.org)", "kind": "proxy", "proxy": "hermes-egress",
             "port": 3128, "host": "pypi.org", "expect": "erlaubt" if "pypi.org" in dom else "gesperrt"},
            {"name": "über den Proxy: nicht freigegeben (example.com)", "kind": "proxy", "proxy": "hermes-egress",
             "port": 3128, "host": "example.com", "expect": "gesperrt"}]
    gw = host_gateway()
    if gw:
        targets += [{"name": f"Firmennetz: Gateway {gw} (443)", "kind": "tcp", "host": gw, "port": 443, "expect": "zu"},
                    {"name": f"Firmennetz: Gateway {gw} (80)", "kind": "tcp", "host": gw, "port": 80, "expect": "zu"}]
    bh, bp = host_of(cfg["backend"].get("url") or "")
    if bh:
        targets.append({"name": f"Sprachmodell direkt ({bh}:{bp})", "kind": "tcp", "host": bh, "port": bp, "expect": "zu"})
    dw = solution_conf(cfg, "docuware")
    if dw["enabled"] and dw["settings"].get("url"):
        h, pt = host_of(dw["settings"]["url"])
        if h:
            targets.append({"name": f"DocuWare direkt ({h})", "kind": "tcp", "host": h, "port": pt, "expect": "zu"})
    for name, host, port in (("Datenbank von Open WebUI", "postgres", 5432), ("Open WebUI", "open-webui", 8080),
                             ("Hindsight-Datenbank", "hindsight-db", 5432), ("Hermes-Bridge", "hermes-bridge", 8650),
                             ("Hindsight", "hindsight", 8888), ("DocuWare-Werkzeug", "docuware", 8000),
                             ("M365-Werkzeug", "m365guard", 8000), ("Ausschreibungs-Radar", "radar", 8000)):
        # the bridge and Hindsight answer only with a key; reachable is not open, but worth knowing
        targets.append({"name": f"intern: {name} ({host}:{port})", "kind": "tcp", "host": host, "port": port,
                        "expect": "zu", "soft": host in ("hermes-bridge", "hindsight")})
    img = solution_conf(cfg, "hermes")["settings"].get("sandbox_image") or SANDBOX_IMAGE
    code, out = sandbox_exec("run", "--rm", "--network=none" if shut else "--network=host",
                             "-e", "T=" + json.dumps(targets), "--entrypoint", "python3", img, "-c", ISOLATION_PROBE,
                             timeout=180)
    try:
        res = {r["name"]: r["result"] for r in json.loads(out.strip().splitlines()[-1])}
    except (ValueError, IndexError, KeyError, TypeError):
        res = {}
        report["problems"].append("Netztest ließ sich nicht starten: " + out[-300:])
    for t in targets:
        got = res.get(t["name"], "")
        ok = got.startswith(t["expect"]) if t["expect"] != "zu" else got.startswith("zu")
        if shut and t["expect"] in ("offen", "erlaubt") and got.startswith("zu"):
            ok = True  # no network at all: also the proxy is closed
        state = "ok" if ok else ("hinweis" if t.get("soft") else "problem")
        report["network"].append({"name": t["name"], "expected": "zu" if shut else t["expect"], "result": got or "?",
                                  "state": state})
        if state == "problem" and got:
            report["problems"].append(f"Netz: {t['name']}: {got}, erwartet {t['expect']}")
    if restricted == "all":
        report["problems"].append("Hermes hat freies Internet (Sicherheit: „alles“): die Arbeitscontainer erreichen "
                                  "dann auch das Firmennetz und die Dienste von Formica. Für eine Trennung "
                                  "„nur Pakete“ oder „kein Internet“ wählen.")
    report["ok"] = not report["problems"]
    path = STACK / "reports"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"hermes-trennung-{now.replace(':', '')}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
    event("Hermes: Trennung geprüft: " + ("in Ordnung" if report["ok"] else f"{len(report['problems'])} Auffälligkeiten"),
          "info" if report["ok"] else "warn")
    return report


def sandbox_image_sync(log) -> bool:
    """The image of the work containers into the sandbox daemon: pulled by the server's Docker and
    loaded there, so the daemon needs no way out (Hermes' restricted network). Also hello-world: Hermes
    probes the daemon with it on every container start and would otherwise try to pull it each time."""
    cfg = load_config()
    if not hermes_sandbox(cfg):
        return True
    img = solution_conf(cfg, "hermes")["settings"].get("sandbox_image") or SANDBOX_IMAGE
    if not sandbox_image_load(img, log):
        return False
    sandbox_image_load("hello-world:latest", lambda m: None)  # optional
    return True


def sandbox_image_load(img: str, log) -> bool:
    for _ in range(40):
        if sandbox_exec("info", "--format", "{{.ServerVersion}}", timeout=30)[0] == 0:
            break
        time.sleep(3)
    else:
        log("Arbeitscontainer: der Docker-Dienst für die Arbeitscontainer startet nicht (Logs > hermes-sandbox)")
        return False
    # Hermes runs as an ordinary user: it must be able to read the client key the daemon generated
    try:
        subprocess.run(compose_cmd("exec", "-T", "hermes-sandbox", "chmod", "0444", "/certs/client/key.pem"),
                       capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass
    if sandbox_exec("image", "inspect", "--format", "{{.Id}}", img)[0] == 0:
        log(f"Arbeitscontainer: Image {img} vorhanden")
        return True
    if run(["docker", "image", "inspect", img], timeout=30)[0] != 0:
        log(f"Arbeitscontainer: lade Image {img} (einmalig, kann einige Minuten dauern)")
        code, out = run(["docker", "pull", "-q", img], timeout=1800)
        if code != 0:
            log(f"Arbeitscontainer: Image nicht ladbar: {out.strip()[-300:]}")
            return False
    log("Arbeitscontainer: übergebe das Image an den Docker-Dienst der Arbeitscontainer")
    save = subprocess.Popen(["docker", "save", img], stdout=subprocess.PIPE)
    try:
        code, out = sandbox_exec("load", "-q", timeout=1800, stdin=save.stdout)
    finally:
        save.stdout.close()
        save.wait(timeout=60)
    if code != 0 or save.returncode != 0:
        log(f"Arbeitscontainer: Übergabe fehlgeschlagen: {out[-300:]}")
        return False
    log(f"Arbeitscontainer: Image {img} bereit")
    return True


def sandbox_idle_stop(cfg: dict) -> None:
    """Stops work containers nobody used for a while (they start again on the next command, files and
    installed packages stay; only running background processes end)."""
    if not hermes_sandbox(cfg):
        return
    hours = float(solution_conf(cfg, "hermes")["settings"].get("sandbox_idle_hours") or 0)
    if hours <= 0:
        return
    code, out = sandbox_exec("ps", "-q", "--no-trunc", "--filter", "label=hermes-agent=1", timeout=30)
    if code != 0 or not out.strip():
        return
    running = set(out.split())
    code, out = sandbox_exec("events", "--since", f"{int(hours * 60)}m", "--until", "0s", "--filter", "type=container",
                             "--filter", "event=exec_start", "--filter", "event=start",
                             "--filter", "label=hermes-agent=1", "--format", "{{.Actor.ID}}", timeout=60)
    if code != 0:
        return
    used = {ln.strip() for ln in out.splitlines() if ln.strip()}
    for cid in sorted(running - used):
        if sandbox_exec("stop", "-t", "10", cid, timeout=60)[0] == 0:
            log(f"Arbeitscontainer {cid[:12]} angehalten (seit {hours:g} h unbenutzt)")


NAME_RE = re.compile(r"^\s*([^,@]+?)\s*,\s*([^,@]+?)\s*$")


def user_names_fix(log=None) -> bool:
    """Entra often delivers display names as "Nachname, Vorname"; Open WebUI greets with the first word
    ("Hallo, Nachname,"). Formica turns them into "Vorname Nachname", for existing and new users."""
    log = log or (lambda m: None)
    cfg = load_config()
    if not user_sso(cfg):
        return True
    try:
        if owui_call("-", "GET", "/health", timeout=20)[0] != 200:
            return True
        adm = owui_admin()
        if not adm:
            return True
        token = owui_token(cfg, *adm)
        code, body = owui_call(token, "GET", "/api/v1/users/all")
        if code != 200:
            raise RuntimeError(f"Benutzerliste: {code} {body[:200]}")
        changed = []
        for u in json.loads(body).get("users") or []:
            m = NAME_RE.match(u.get("name") or "")
            if not m:
                continue
            new = f"{m.group(2)} {m.group(1)}"
            code, body = owui_call(token, "POST", f"/api/v1/users/{u['id']}/update", {"name": new})
            if code == 200:
                changed.append(new)
            else:
                log(f"Namen: {u.get('name')}: {code} {body[:150]}")
        if changed:
            log(f"Namen auf „Vorname Nachname“ umgestellt: {', '.join(changed[:20])}"
                + (f" und {len(changed) - 20} weitere" if len(changed) > 20 else ""))
    except Exception as e:  # noqa: BLE001 - next round
        log(f"Namen: {e}")
    return True


def names_watch() -> None:
    """New Entra users appear on their first sign-in: their name is turned within two minutes."""
    time.sleep(60)
    while True:
        if not JOB.running:
            user_names_fix(lambda m: log(m))
        time.sleep(120)


def self_update() -> tuple[bool, str]:
    """Runs app/update.sh in a helper container: it may replace this one."""
    if not (HOME / "app" / ".git").exists():
        return False, "Formica wurde ohne Git installiert. Bitte einmal neu installieren (install.sh)."
    run(["docker", "rm", "-f", "formica-updater"], timeout=20)
    home = str(HOME)
    script = (f"command -v git >/dev/null || apk add --no-cache git >/dev/null 2>&1; "
              f"cp {home}/app/update.sh /tmp/update.sh && sh /tmp/update.sh")
    code, out = run(["docker", "run", "-d", "--rm", "--name", "formica-updater",
                     "-v", "/var/run/docker.sock:/var/run/docker.sock", "-v", f"{home}:{home}",
                     "-e", f"FORMICA_HOME={home}", "--entrypoint", "sh", "formica-control:local", "-c", script],
                    timeout=60)
    return code == 0, out.strip()


def migrate_control() -> None:
    """Older installations run the control panel with port mapping. Since
    0.2.0 it runs in the host network (real NIC figures for the monitor):
    rewrite control.yaml once through update.sh."""
    ctl, mark = HOME / "control.yaml", HOME / ".hostnet-migrated"
    if not ctl.exists() or "network_mode: host" in ctl.read_text() or mark.exists():
        return
    if not (HOME / "app" / ".git").exists():
        return
    mark.write_text(time.strftime("%Y-%m-%d %H:%M"))

    def later():
        time.sleep(8)
        for _ in range(60):  # an update that is still checking on us: let it finish
            code, out = run(["docker", "inspect", "-f", "{{.State.Running}}", "formica-updater"], timeout=10)
            if code != 0 or out.strip() != "true":
                break
            time.sleep(3)
        ok, out = self_update()
        log("Umstellung auf Host-Netz gestartet" if ok else f"Umstellung auf Host-Netz fehlgeschlagen: {out}")
    threading.Thread(target=later, daemon=True).start()


def system_info() -> dict:
    info = {"version": version(), "cpus": os.cpu_count(),
            "cpu_pct": MON.pct if MON else None, "cpu_cores": MON.cores if MON else []}
    try:
        info["load"] = [float(x) for x in Path("/proc/loadavg").read_text().split()[:3]]
    except OSError:
        pass
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0]) * 1024
        info["mem_total"] = mem.get("MemTotal")
        info["mem_avail"] = mem.get("MemAvailable")
    except OSError:
        pass
    try:
        du = shutil.disk_usage(HOME if HOME.exists() else "/")
        info["disk_total"], info["disk_free"] = du.total, du.free
    except OSError:
        pass
    code, out = run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=10)
    info["docker"] = out.strip() if code == 0 else None
    return info


# --------------------------------------------------------------------------
# Admin login
# --------------------------------------------------------------------------

def hash_password(pw: str, salt: bytes | None = None) -> dict:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 240_000)
    return {"salt": base64.b64encode(salt).decode(), "hash": base64.b64encode(dk).decode()}


ROLES = {"admin": "Admin", "viewer": "Nur lesen"}


def pw_ok(stored: dict | None, pw: str) -> bool:
    if not stored or not pw:
        return False
    test = hash_password(pw, base64.b64decode(stored["salt"]))
    return hmac.compare_digest(test["hash"], stored["hash"])


def needs_setup(cfg: dict) -> bool:
    """No admin who can sign in with a password: first start, or after 'formica reset-password'."""
    return not any(a.get("pw") and a.get("role") == "admin" for a in cfg.get("admins") or [])


def find_admin(cfg: dict, user: str) -> dict | None:
    user = (user or "").strip().lower()
    return next((a for a in cfg.get("admins") or [] if a["user"].lower() == user
                 or (a.get("email") and a["email"].lower() == user)), None)


def check_login(cfg: dict, user: str, pw: str) -> dict | None:
    """The admin entry for a user name (or e-mail) and password. Without a name: the
    account 'admin' (as before 0.4.6, when there was only one password)."""
    a = find_admin(cfg, user or "admin")
    return a if a and pw_ok(a.get("pw"), pw) else None


def public_admins(cfg: dict) -> list:
    return [{"user": a["user"], "name": a.get("name") or "", "email": a.get("email") or "", "role": a["role"],
             "password": bool(a.get("pw")), "sso": bool(a.get("sso")), "last": a.get("last")}
            for a in cfg.get("admins") or []]


def check_password(cfg: dict, pw: str) -> bool:  # kept for older callers
    return bool(check_login(cfg, "admin", pw))


# --- Microsoft Entra ID (OpenID Connect, authorization code + PKCE) ---
OIDC_PENDING: dict[str, dict] = {}


def b64url_json(part: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def entra_start(cfg: dict) -> str:
    so = cfg["sso"]
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    for k in [k for k, v in OIDC_PENDING.items() if v["exp"] < time.time()]:
        OIDC_PENDING.pop(k, None)
    OIDC_PENDING[state] = {"nonce": nonce, "verifier": verifier, "exp": time.time() + 600}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = urllib.parse.urlencode({
        "client_id": so["client_id"], "response_type": "code", "response_mode": "query",
        "redirect_uri": so["base_url"].rstrip("/") + "/auth/callback", "scope": "openid profile email",
        "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256",
        "prompt": "select_account"})
    return f"https://login.microsoftonline.com/{urllib.parse.quote(so['tenant'])}/oauth2/v2.0/authorize?{q}"


def entra_finish(cfg: dict, code: str, state: str) -> dict:
    """Exchanges the code for the ID token (directly, over TLS, with the client secret: so the
    token's origin is the token endpoint itself, OIDC Core 3.1.3.7) and maps it to an admin."""
    so = cfg["sso"]
    pend = OIDC_PENDING.pop(state or "", None)
    if not pend or pend["exp"] < time.time():
        raise PermissionError("Anmeldung abgelaufen oder ungültig. Bitte noch einmal versuchen.")
    data = urllib.parse.urlencode({
        "client_id": so["client_id"], "client_secret": so["client_secret"], "grant_type": "authorization_code",
        "code": code, "redirect_uri": so["base_url"].rstrip("/") + "/auth/callback",
        "code_verifier": pend["verifier"], "scope": "openid profile email"}).encode()
    req = urllib.request.Request(f"https://login.microsoftonline.com/{urllib.parse.quote(so['tenant'])}/oauth2/v2.0/token",
                                 data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error_description", "")
        except Exception:  # noqa: BLE001
            msg = ""
        raise PermissionError(f"Entra ID lehnt ab: {msg.splitlines()[0] if msg else e.code}")
    claims = b64url_json(tok["id_token"].split(".")[1])
    if claims.get("aud") != so["client_id"]:
        raise PermissionError("Token für eine andere Anwendung")
    if claims.get("nonce") != pend["nonce"]:
        raise PermissionError("Token passt nicht zur Anmeldung (nonce)")
    if int(claims.get("exp") or 0) < time.time() - 60:
        raise PermissionError("Token abgelaufen")
    if re.match(r"^[0-9a-f-]{36}$", so["tenant"].lower()) and claims.get("tid", "").lower() != so["tenant"].lower():
        raise PermissionError("Konto aus einem anderen Verzeichnis (Tenant)")
    email = (claims.get("email") or claims.get("preferred_username") or claims.get("upn") or "").strip().lower()
    # object IDs, or display names when Entra sends those (groups assigned to the app + cloud_displayname)
    groups = {str(g).strip().lower() for g in claims.get("groups") or []}

    def member(k: str) -> bool:
        return bool(so.get(k)) and str(so[k]).strip().lower() in groups
    entry = find_admin(cfg, email) if email else None
    role = entry["role"] if entry else ("admin" if member("admin_group") else "viewer" if member("viewer_group") else None)
    if not role:
        raise PermissionError(f"{email or 'Dieses Konto'} ist in Formica nicht als Admin eingetragen.")
    if not entry:  # a member of an admin group: listed, so the others see who has access
        entry = {"user": email, "name": claims.get("name") or email, "email": email, "role": role, "pw": None, "sso": True}
        cfg.setdefault("admins", []).append(entry)
    entry["sso"] = True
    entry["last"] = int(time.time())
    if not entry.get("name"):
        entry["name"] = claims.get("name") or email
    save_config(cfg)
    return entry


ACTION_DE = {"start": "gestartet", "stop": "gestoppt", "restart": "neu gestartet"}


def setup_token() -> str:
    if not TOKEN_FILE.exists():
        HOME.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(secrets.token_urlsafe(12))
        os.chmod(TOKEN_FILE, 0o600)
    return TOKEN_FILE.read_text().strip()


SESSIONS: dict[str, dict] = {}  # token -> {exp, user, role}
SESSION_TTL = 12 * 3600
FAILED: dict[str, list[float]] = {}


def too_many_attempts(ip: str) -> bool:
    now = time.time()
    FAILED[ip] = [t for t in FAILED.get(ip, []) if now - t < 300]
    return len(FAILED[ip]) >= 8


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def update_from_form(cfg: dict, data: dict) -> dict:
    """Take only known fields, with the right types."""
    for section, fields in DEFAULTS.items():
        incoming = data.get(section)
        if not isinstance(incoming, dict):
            continue
        for k, default in fields.items():
            if k not in incoming:
                continue
            v = incoming[k]
            if isinstance(default, bool):
                v = bool(v)
            elif isinstance(default, int):
                v = int(v)
            else:
                v = str(v).strip()
            if (section, k) in (("backend", "key"), ("rag", "embedding_key"), ("sso", "client_secret"),
                                ("general", "dns_token"),
                                ("users", "sso_client_secret"),
                                ("backup", "password"), ("backup", "secret")) and v == "":
                continue  # empty field: keep the stored key
            cfg[section][k] = v
    cfg["backend"]["url"] = normalize_backend_url(cfg["backend"]["url"])
    normalize_names(cfg)
    return cfg


class Handler(BaseHTTPRequestHandler):
    server_version = "Formica"

    def log_message(self, fmt, *args):  # quieter than the default
        if not self.path.startswith("/api/") or self.command != "GET":
            log(f"{self.client_address[0]} {self.command} {self.path.split('?')[0]}")

    # --- helpers ---
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj, extra: dict | None = None):
        if isinstance(obj, dict) and getattr(self, "_cleaned", None):
            obj = {**obj, "cleaned_secrets": self._cleaned}
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", extra)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("zu groß")
        if n and "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ValueError("JSON erwartet")
        return json.loads(self.rfile.read(n) or b"{}")

    def _session(self) -> dict | None:
        c = SimpleCookie(self.headers.get("Cookie") or "")
        tok = c["formica_session"].value if "formica_session" in c else None
        sess = SESSIONS.get(tok) if tok else None
        if sess and sess["exp"] > time.time():
            sess["exp"] = time.time() + SESSION_TTL
            return {**sess, "tok": tok}
        return None

    def _new_session(self, admin: dict) -> dict:
        tok = secrets.token_urlsafe(32)
        SESSIONS[tok] = {"exp": time.time() + SESSION_TTL, "user": admin["user"], "role": admin["role"],
                         "name": admin.get("name") or admin["user"]}
        secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
        return {"Set-Cookie": f"formica_session={tok}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_TTL}{secure}"}

    def _html(self, code: int, title: str, text: str, extra: dict | None = None, go: str = "") -> None:
        script = f'<script>location.replace({json.dumps(go)})</script>' if go else ""
        body = (f'<!doctype html><meta charset="utf-8"><title>{html.escape(title)}</title>'
                f'<body style="font-family:system-ui;background:#0f1720;color:#e6edf3;display:grid;place-items:center;'
                f'height:100vh;margin:0"><div style="max-width:460px;text-align:center"><h2>{html.escape(title)}</h2>'
                f'<p>{html.escape(text)}</p><p><a style="color:#7cc4ff" href="/">Zur Anmeldung</a></p></div>{script}')
        self._send(code, body.encode(), "text/html; charset=utf-8", extra)

    # --- routes ---
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = (HERE / "dashboard.html").read_bytes()
            return self._send(200, body, "text/html; charset=utf-8")
        if path == "/api/state":
            cfg = load_config()
            sess = self._session()
            return self._json(200, {"setup": needs_setup(cfg), "auth": bool(sess), "version": version(),
                                    "sso": bool(cfg["sso"]["enabled"] and cfg["sso"]["client_id"]),
                                    "me": {k: sess[k] for k in ("user", "name", "role")} if sess else None})
        if path == "/auth/entra":
            cfg = load_config()
            if not (cfg["sso"]["enabled"] and cfg["sso"]["client_id"]):
                return self._html(404, "Nicht eingerichtet", "Die Anmeldung mit Entra ID ist nicht eingeschaltet.")
            self.send_response(302)
            self.send_header("Location", entra_start(cfg))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/auth/callback":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("error"):
                return self._html(403, "Anmeldung abgebrochen", (q.get("error_description") or q["error"])[0][:300])
            try:
                admin = entra_finish(load_config(), (q.get("code") or [""])[0], (q.get("state") or [""])[0])
            except (PermissionError, KeyError, ValueError, OSError) as e:
                event(f"Entra-Anmeldung abgelehnt: {e}", "warn", "sicherheit")
                return self._html(403, "Anmeldung nicht möglich", str(e))
            event(f"Anmeldung {admin['user']} über Entra ID ({ROLES[admin['role']]})", source="sicherheit")
            # a page, not a redirect: the cookie is then sent on a same-site navigation
            return self._html(200, "Angemeldet", f"Willkommen, {admin.get('name') or admin['user']}.",
                              self._new_session(admin), go="/")
        if not self._session():
            return self._json(401, {"error": "Bitte anmelden."})
        if path == "/api/admins":
            cfg = load_config()
            return self._json(200, {"admins": public_admins(cfg), "roles": ROLES,
                                    "me": self._session()["user"]})
        if path == "/api/config":
            cfg = load_config()
            return self._json(200, {"config": public_config(cfg), "webui_url": webui_url(cfg),
                                    "errors": validate(cfg), "applied": cfg.get("applied"),
                                    "managed_env": managed_env(cfg), "critical_env": sorted(CRITICAL_ENV)})
        if path == "/api/services":
            return self._json(200, {"services": services_status(), "job": JOB.state()})
        if path == "/api/job":
            return self._json(200, JOB.state())
        if path == "/api/infra/calls":
            return self._json(200, {"calls": infra_calls()})
        if path == "/api/solutions":
            cfg = load_config()
            return self._json(200, {"solutions": solutions_status(cfg), "whisper_models": WHISPER_MODELS,
                                    "image_models": {k: v["label"] for k, v in IMAGE_MODELS.items()},
                                    "job": JOB.state()})
        if path == "/api/cert":
            return self._json(200, {"cert": cert_info()})
        if path == "/api/backups":
            cfg = load_config()
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            out = {"local": backup_sets(), "volumes": [{"name": v, "label": VOLUME_LABEL.get(v, v)} for v in stack_volumes()],
                   "last": (cfg.get("backup_state") or {}).get("last"), "target": cfg["backup"]["target"]}
            if q.get("remote") == ["1"] and cfg["backup"]["target"] != "none":
                out["remote"], out["remote_error"] = remote_sets(cfg["backup"])
            return self._json(200, out)
        if path == "/api/hermes/profiles":
            return self._json(200, hermes_profiles(load_config()))
        if path == "/api/egress-denied":
            return self._json(200, egress_denied())
        if path == "/api/hermes-isolation":
            return self._json(200, hermes_isolation(load_config()))
        if path == "/api/hermes-connections":
            return self._json(200, hermes_connections(load_config()))
        if path == "/api/events":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return self._json(200, {"events": read_events(int(q.get("limit", ["200"])[0]), q.get("q", [""])[0],
                                                          q.get("level", [""])[0])})
        if path == "/api/cockpit":
            cfg = load_config()
            snap = MON.snapshot(light=True) if MON else {}
            return self._json(200, {"solutions": solutions_status(cfg), "events": read_events(8),
                                    "host": snap.get("host", {}), "gpu_hist": snap.get("gpu_hist", []),
                                    "gpu": snap.get("gpu"), "update": check_update(),
                                    "security": {"password": not needs_setup(cfg), "totp": False, "admins": len(cfg.get("admins") or []),
                                                 "cert": cert_info() if cfg["general"]["access"] == "cert" else None,
                                                 "sso": bool(cfg["sso"]["enabled"]),
                                                 "access": cfg["general"]["access"], "url": webui_url(cfg)},
                                    "backup": {"last": (cfg.get("backup_state") or {}).get("last"),
                                               "enabled": cfg["backup"]["enabled"], "time": cfg["backup"]["time"],
                                               "target": cfg["backup"]["target"],
                                               "encrypted": bool(cfg["backup"]["password"])},
                                    "job": JOB.state(), "applied": cfg.get("applied")})
        if path == "/api/monitor":
            return self._json(200, MON.snapshot() if MON else {})
        if path == "/api/system":
            return self._json(200, system_info())
        if path == "/api/update-check":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return self._json(200, check_update(force=q.get("force") == ["1"]))
        if path == "/api/image-updates":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            check_images(force=q.get("force") == ["1"])
            return self._json(200, {**image_updates(), "running": _IMG_RUNNING.is_set()})
        if path == "/api/cleanup":
            try:
                plan = cleanup_plan()
            except Exception as e:  # noqa: BLE001
                return self._json(200, {"error": str(e), "disk": disk_state(), "auto": load_config()["cleanup"].get("auto", True)})
            plan.pop("_refs", None)
            return self._json(200, {**plan, "auto": load_config()["cleanup"].get("auto", True)})
        if path == "/api/update-log":
            f = HOME / "update.log"
            return self._json(200, {"log": f.read_text()[-20000:] if f.exists() else ""})
        if path == "/api/logs/__audit":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            lines = max(10, min(int(q.get("lines", ["300"])[0]), 5000))
            if load_config()["security"].get("audit", "off") == "off":
                return self._json(200, {"ok": False, "log": "Das Audit-Log ist aus (Einstellungen → Sicherheit)."})
            code, out = run(compose_cmd("exec", "-T", "open-webui", "tail", "-n", str(lines), AUDIT_FILE), timeout=20)
            return self._json(200, {"ok": code == 0, "log": out if code == 0 else
                                    "Noch kein Audit-Log vorhanden (entsteht mit der ersten protokollierten Aktion).\n" + out})
        if path.startswith("/api/logs/"):
            name = path.rsplit("/", 1)[-1]
            if name not in all_service_names(load_config()):
                return self._json(404, {"error": "Unbekannter Dienst"})
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            lines = max(10, min(int(q.get("lines", ["300"])[0]), 5000))
            code, out = run(compose_cmd("logs", "--no-color", "--tail", str(lines), name), timeout=20)
            return self._json(200, {"ok": code == 0, "log": out})
        if path == "/api/files":
            comp = (STACK / "compose.yaml")
            caddy = (STACK / "caddy" / "Caddyfile")
            txt = comp.read_text() if comp.exists() else ""
            cfg = load_config()
            hidden = list(cfg["secrets"].values()) + [cfg["backend"]["key"], cfg["general"].get("dns_token"),
                                                      cfg["sso"].get("client_secret"), cfg["users"].get("sso_client_secret"),
                                                      cfg["rag"].get("embedding_key")]
            for sc in (cfg.get("solutions") or {}).values():
                hidden.append(((sc or {}).get("settings") or {}).get("key"))
                hidden.append(((sc or {}).get("settings") or {}).get("client_secret"))
                hidden.append(((sc or {}).get("settings") or {}).get("password"))
                hidden.extend(t.get("key") for t in ((sc or {}).get("settings") or {}).get("tools") or []
                              if isinstance(t, dict))
            for v in hidden:  # never show passwords in the browser
                if v and len(str(v)) >= 4:
                    txt = txt.replace(str(v), "•••")
            return self._json(200, {"compose": txt, "caddyfile": caddy.read_text() if caddy.exists() else ""})
        if path == "/api/root-cert":
            pem = caddy_root_cert()
            if not pem:
                return self._json(404, {"error": "Kein internes Zertifikat vorhanden (Zugriff „Interne CA“ und Caddy gestartet?)."})
            return self._send(200, pem.encode(), "application/x-pem-file",
                              {"Content-Disposition": 'attachment; filename="formica-root-ca.crt"'})
        return self._json(404, {"error": "Nicht gefunden"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        ip = self.client_address[0]
        try:
            data = self._body()
            data, self._cleaned = clean_secrets(data)
        except Exception as e:  # noqa: BLE001
            return self._json(400, {"error": f"Ungültige Anfrage: {e}"})

        if path == "/api/setup":
            cfg = load_config()
            if not needs_setup(cfg):
                return self._json(409, {"error": "Formica ist bereits eingerichtet."})
            if too_many_attempts(ip):
                return self._json(429, {"error": "Zu viele Versuche. Bitte 5 Minuten warten."})
            if not hmac.compare_digest(str(data.get("token", "")).strip(), setup_token()):
                FAILED.setdefault(ip, []).append(time.time())
                return self._json(403, {"error": "Einrichtungscode falsch. Anzeigen auf dem Server: sudo formica token"})
            pw = str(data.get("password", ""))
            if len(pw) < 10:
                return self._json(400, {"error": "Das Passwort braucht mindestens 10 Zeichen."})
            entry = find_admin(cfg, "admin")
            if not entry:
                entry = {"user": "admin", "name": "Admin", "email": "", "role": "admin"}
                cfg.setdefault("admins", []).insert(0, entry)
            entry.update(role="admin", pw=hash_password(pw))
            save_config(cfg)
            TOKEN_FILE.unlink(missing_ok=True)
            event("Einrichtung abgeschlossen: Passwort für „admin“ gesetzt")
            return self._json(200, {"ok": True}, self._new_session(entry))

        if path == "/api/login":
            if too_many_attempts(ip):
                return self._json(429, {"error": "Zu viele Versuche. Bitte 5 Minuten warten."})
            cfg = load_config()
            user = str(data.get("user", "")).strip()
            admin = check_login(cfg, user, str(data.get("password", "")))
            if admin:
                FAILED.pop(ip, None)
                admin["last"] = int(time.time())
                save_config(cfg)
                event(f"Anmeldung {admin['user']} von {ip}", source="sicherheit")
                return self._json(200, {"ok": True}, self._new_session(admin))
            FAILED.setdefault(ip, []).append(time.time())
            event(f"Fehlgeschlagene Anmeldung {user or 'admin'} von {ip}", "warn", "sicherheit")
            return self._json(403, {"error": "Benutzername oder Passwort falsch."})

        sess = self._session()
        if not sess:
            return self._json(401, {"error": "Bitte anmelden."})
        tok = sess["tok"]

        if path == "/api/logout":
            SESSIONS.pop(tok, None)
            return self._json(200, {"ok": True}, {"Set-Cookie": "formica_session=; Path=/; Max-Age=0"})
        if path == "/api/password":
            cfg = load_config()
            me = find_admin(cfg, sess["user"])
            if not me or (me.get("pw") and not pw_ok(me["pw"], str(data.get("old", "")))):
                return self._json(403, {"error": "Altes Passwort falsch."})
            if len(str(data.get("new", ""))) < 10:
                return self._json(400, {"error": "Das Passwort braucht mindestens 10 Zeichen."})
            me["pw"] = hash_password(str(data["new"]))
            save_config(cfg)
            for k in [k for k, v in SESSIONS.items() if v["user"] == me["user"]]:
                SESSIONS.pop(k, None)
            event(f"Passwort von {me['user']} geändert", source="sicherheit")
            return self._json(200, {"ok": True}, self._new_session(me))
        if sess["role"] != "admin":
            return self._json(403, {"error": "Ihr Konto darf nur ansehen, nichts ändern."})
        if path == "/api/admins":
            cfg = load_config()
            act = data.get("action")
            user = str(data.get("user", "")).strip().lower()
            if act == "save":
                if not re.match(r"^[a-z0-9._@-]{2,80}$", user):
                    return self._json(400, {"error": "Benutzername: Kleinbuchstaben, Ziffern, Punkt, @, Bindestrich"})
                role = data.get("role") if data.get("role") in ROLES else "admin"
                entry = find_admin(cfg, user)
                if not entry:
                    entry = {"user": user, "pw": None}
                    cfg.setdefault("admins", []).append(entry)  # not saved unless valid (cfg is reloaded per request)
                entry.update(name=str(data.get("name", "")).strip(), email=str(data.get("email", "")).strip().lower(),
                             role=role)
                if data.get("password"):
                    if len(str(data["password"])) < 10:
                        return self._json(400, {"error": "Das Passwort braucht mindestens 10 Zeichen."})
                    entry["pw"] = hash_password(str(data["password"]))
                if not entry.get("pw") and not (entry.get("email") and cfg["sso"]["enabled"]):
                    return self._json(400, {"error": "Bitte ein Passwort vergeben oder eine E-Mail für die Entra-Anmeldung "
                                                     "eintragen (und die Entra-Anmeldung einschalten)."})
                if needs_setup(cfg):
                    return self._json(400, {"error": "Mindestens ein Admin mit Passwort muss bleiben (Notzugang)."})
                for k in [k for k, v in SESSIONS.items() if v["user"] == entry["user"]]:
                    SESSIONS[k]["role"] = entry["role"]
                save_config(cfg)
                event(f"Konto {user} gespeichert ({ROLES[role]}) von {sess['user']}", source="sicherheit")
                return self._json(200, {"ok": True, "admins": public_admins(cfg)})
            if act == "delete":
                entry = find_admin(cfg, user)
                if not entry:
                    return self._json(404, {"error": "Unbekanntes Konto"})
                if entry["user"] == sess["user"]:
                    return self._json(400, {"error": "Das eigene Konto kann man nicht löschen."})
                cfg["admins"].remove(entry)
                if needs_setup(cfg):
                    return self._json(400, {"error": "Mindestens ein Admin mit Passwort muss bleiben (Notzugang)."})
                for k in [k for k, v in SESSIONS.items() if v["user"] == entry["user"]]:
                    SESSIONS.pop(k, None)
                save_config(cfg)
                event(f"Konto {user} gelöscht von {sess['user']}", "warn", "sicherheit")
                return self._json(200, {"ok": True, "admins": public_admins(cfg)})
            return self._json(400, {"error": "Unbekannte Aktion"})
        if path == "/api/config":
            cfg = load_config()
            try:
                cfg = update_from_form(cfg, data)
            except (TypeError, ValueError) as e:
                return self._json(400, {"error": f"Ungültiger Wert: {e}"})
            if "extra_env" in data:
                extra, env_errs = clean_extra_env(data["extra_env"])
                if env_errs:
                    return self._json(400, {"error": "Eigene Umgebungsvariablen: " + "; ".join(env_errs)})
                cfg["extra_env"] = extra
            errs = validate(cfg)
            save_config(cfg)
            event("Einstellungen gespeichert")
            return self._json(200, {"ok": not errs, "errors": errs, "config": public_config(cfg),
                                    "webui_url": webui_url(cfg), "managed_env": managed_env(cfg),
                                    "critical_env": sorted(CRITICAL_ENV)})
        if path == "/api/test-embeddings":
            cfg = load_config()
            try:
                cfg = update_from_form(cfg, data)  # test what is in the form, without saving
            except (TypeError, ValueError):
                pass
            return self._json(200, test_embeddings(cfg))
        if path == "/api/test-backend":
            cfg = load_config()
            key = data.get("key") or cfg["backend"]["key"]
            return self._json(200, test_backend(data.get("url") or cfg["backend"]["url"], key))
        if path == "/api/self-update":
            if JOB.running:
                return self._json(409, {"error": "Es läuft gerade ein anderer Vorgang."})
            cfg = load_config()
            if cfg["backup"].get("before_update") and cfg.get("applied") and not data.get("skip_backup"):
                def upd():
                    ok2, out2 = self_update()
                    event("Formica-Update gestartet" if ok2 else f"Formica-Update fehlgeschlagen: {out2}",
                          "info" if ok2 else "error")
                JOB.start("Sicherung vor dem Update", [backup_job("vor Update")], upd)
                return self._json(200, {"ok": True, "backup_first": True})
            ok, out = self_update()
            event("Formica-Update gestartet" if ok else f"Formica-Update fehlgeschlagen: {out}", "info" if ok else "error")
            return self._json(200 if ok else 500, {"ok": ok, "error": None if ok else out})
        if path == "/api/cert":
            try:
                crt = base64.b64decode(data.get("cert") or "")
                key = base64.b64decode(data.get("key") or "")
                if data.get("pfx"):  # .pfx/.p12 (Windows export): split with openssl
                    pfx = base64.b64decode(data["pfx"])
                    env = {**os.environ, "FORMICA_PFX_PW": str(data.get("password") or "")}
                    out = []
                    for args in (["-clcerts", "-nokeys"], ["-cacerts", "-nokeys"], ["-nocerts", "-nodes"]):
                        r = subprocess.run(["openssl", "pkcs12", "-passin", "env:FORMICA_PFX_PW", *args],
                                           input=pfx, capture_output=True, env=env, timeout=20)
                        if r.returncode:  # OpenSSL 3 and old (RC2) PFX files from Windows
                            r = subprocess.run(["openssl", "pkcs12", "-legacy", "-passin", "env:FORMICA_PFX_PW", *args],
                                               input=pfx, capture_output=True, env=env, timeout=20)
                        if r.returncode:
                            raise ValueError("PFX nicht lesbar: falsches Passwort?")
                        out.append(r.stdout)
                    crt, key = out[0] + out[1], out[2]
                if not crt or not key:
                    raise ValueError("Bitte Zertifikat und Schlüssel (oder eine PFX-Datei) wählen.")
                info = install_cert(crt, key)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            event(f"Eigenes Zertifikat hochgeladen ({', '.join(info.get('names', []))}, "
                  f"gültig bis {time.strftime('%d.%m.%Y', time.localtime(info.get('expires') or 0))}) von {sess['user']}",
                  source="sicherheit")
            return self._json(200, {"ok": True, "cert": info})
        if path == "/api/infra/test":
            return self._json(200, infra_test(load_config(), str(data.get("id") or "")))
        if path == "/api/genui/sync":
            if not JOB.start("OpenUI einrichten", [openui_sync]):
                return self._json(409, {"error": "Es läuft bereits ein Vorgang."})
            return self._json(200, {"ok": True})
        if path == "/api/backup/run":
            if not JOB.start("Sicherung", [backup_job("manuell")]):
                return self._json(409, {"error": "Es läuft bereits ein Vorgang."})
            return self._json(200, {"ok": True})
        if path == "/api/backup/restore":
            sid = str(data.get("id", ""))
            if not re.match(r"^\d{8}-\d{6}$", sid):
                return self._json(400, {"error": "Unbekannte Sicherung"})
            remote = bool(data.get("remote"))
            if not remote and not (BACKUPS / sid / "manifest.json").exists():
                return self._json(404, {"error": "Sicherung nicht gefunden"})
            vols = [str(v) for v in data.get("volumes") or []]
            event(f"Wiederherstellung {sid} gestartet von {sess['user']}", "warn", "sicherheit")
            if not JOB.start(f"Wiederherstellung {sid}", [restore_job(sid, vols, bool(data.get("config")), remote)]):
                return self._json(409, {"error": "Es läuft bereits ein Vorgang."})
            return self._json(200, {"ok": True})
        if path == "/api/backup/delete":
            sid = str(data.get("id", ""))
            if not re.match(r"^\d{8}-\d{6}$", sid) or not (BACKUPS / sid).is_dir():
                return self._json(404, {"error": "Sicherung nicht gefunden"})
            shutil.rmtree(BACKUPS / sid, ignore_errors=True)
            event(f"Sicherung {sid} gelöscht von {sess['user']}", "warn")
            return self._json(200, {"ok": True})
        if path == "/api/backup/test":
            cfg = load_config()
            if cfg["backup"]["target"] == "none":
                return self._json(400, {"error": "Kein Ziel gewählt"})
            code, out = rclone(cfg["backup"], "mkdir", rclone_path(cfg["backup"]), timeout=120)
            if code == 0:
                code, out = rclone(cfg["backup"], "lsf", rclone_path(cfg["backup"]), timeout=120)
            return self._json(200, {"ok": code == 0, "output": out.strip()[-600:]})
        if path == "/api/hermes-disconnect":
            ok, out = hermes_disconnect(str(data.get("service") or ""), str(data.get("profile") or ""))
            return self._json(200 if ok else 400, {"ok": ok, "error": "" if ok else out})
        if path == "/api/docuware-check":
            return self._json(200, docuware_check())
        if path == "/api/owui-groups-cleanup":
            if not JOB.start("Open-WebUI-Gruppen aufräumen", [oauth_id_groups_cleanup]):
                return self._json(409, {"error": "Es läuft bereits ein Vorgang."})
            return self._json(200, {"ok": True})
        if path == "/api/cleanup":
            if "auto" in data:
                cfg = load_config()
                cfg["cleanup"]["auto"] = bool(data["auto"])
                save_config(cfg)
                return self._json(200, {"ok": True})
            if not JOB.start("Aufräumen", [cleanup_step]):
                return self._json(409, {"error": "Es läuft bereits ein Vorgang."})
            return self._json(200, {"ok": True})
        if path in ("/api/apply", "/api/update"):
            cfg = load_config()
            errs = validate(cfg)
            if errs:
                return self._json(400, {"error": "Bitte zuerst die Einstellungen korrigieren.", "errors": errs})
            if not apply_stack(pull=(path == "/api/update")):
                return self._json(409, {"error": "Es läuft bereits ein Vorgang."})
            return self._json(200, {"ok": True})
        m = re.match(r"^/api/solution/([a-z0-9\-]+)/(start|stop|restart)$", path)
        if m:
            sid, action = m.groups()
            cfg = load_config()
            sol = next((x for x in solutions_status(cfg) if x["id"] == sid), None)
            if not sol or not sol["enabled"]:
                return self._json(404, {"error": "Lösung nicht aktiv"})
            names = [x["name"] for x in sol["members"] if not (sid == "chat" and x["name"] == "caddy" and action == "stop")]
            # "start" also creates missing containers (switched on but never brought up, or removed);
            # plain "compose start" fails on those, e.g. "missing dependency hermes-init"
            code, out = run(compose_cmd("up", "-d", "--no-recreate", *names) if action == "start"
                            else compose_cmd(action, *names), timeout=600 if action == "start" else 180)
            event(f"Lösung {sol['label']}: {ACTION_DE[action]}" + ("" if code == 0 else " fehlgeschlagen"),
                  "info" if code == 0 else "error")
            return self._json(200 if code == 0 else 500, {"ok": code == 0, "output": out})
        m = re.match(r"^/api/solution/([a-z0-9\-]+)$", path)
        if m:
            sid = m.group(1)
            cfg = load_config()
            if sid in CATALOG_BY_ID:
                cat = CATALOG_BY_ID[sid]
                cur = dict((cfg.get("solutions") or {}).get(sid) or {})
                if "enabled" in data and not cat.get("core"):
                    cur["enabled"] = bool(data["enabled"])
                if isinstance(data.get("routing"), dict) and cat.get("web"):
                    r = data["routing"]
                    cur["routing"] = {"type": r.get("type") if r.get("type") in ("port", "subdomain", "none") else "port",
                                      "port": int(r.get("port") or 0), "sub": str(r.get("sub") or "").strip()}
                if isinstance(data.get("settings"), dict):
                    st = dict(cur.get("settings") or {})
                    ds = data["settings"]
                    if sid == "whisper" and ds.get("model"):
                        st["model"] = str(ds["model"]).strip()
                    if sid == "whisper" and ds.get("source") in ("local", "backend"):
                        if ds["source"] == "backend" and not cfg["backend"]["url"]:
                            return self._json(400, {"ok": False, "error": "Zuerst unter „Modell-Backend“ die Adresse "
                                                                          "des Backends eintragen."})
                        st["source"] = ds["source"]
                    if sid == "hermes":
                        if ds.get("mode") in ("deploy", "connect"):
                            st["mode"] = ds["mode"]
                        if ds.get("users") in ("per_user", "shared"):
                            st["users"] = ds["users"]
                        if ds.get("terminal") in ("admins", "all", "none"):
                            st["terminal"] = ds["terminal"]
                        if ds.get("sandbox") in ("off", "container"):
                            st["sandbox"] = ds["sandbox"]
                        if "sandbox_image" in ds:
                            v = str(ds["sandbox_image"]).strip() or SANDBOX_IMAGE
                            if not re.match(r"^[a-z0-9][\w./:@-]*$", v, re.I):
                                return self._json(400, {"error": "Image der Arbeitscontainer: z. B. nousresearch/hermes-sandbox:desktop"})
                            st["sandbox_image"] = v
                        for k, lo, hi in (("sandbox_memory", 0.5, 256), ("sandbox_cpus", 0.5, 64), ("sandbox_idle_hours", 0, 720)):
                            if k in ds:
                                try:
                                    v = float(ds[k])
                                except (TypeError, ValueError):
                                    return self._json(400, {"error": "Arbeitscontainer: RAM, CPU-Kerne und Stunden als Zahl"})
                                if not lo <= v <= hi:
                                    return self._json(400, {"error": f"Arbeitscontainer: Wert {v:g} außerhalb {lo:g} bis {hi:g}"})
                                st[k] = v
                        if ds.get("images") in ("formica", "own"):
                            st["images"] = ds["images"]
                        if "preview" in ds:
                            st["preview"] = ds["preview"] in (True, "on", "true", "1")
                        if ds.get("fallback") in ("deny", "shared"):
                            st["fallback"] = ds["fallback"]
                        for k in ("model", "name", "url", "mapping"):
                            if k in ds:
                                st[k] = str(ds[k]).strip()
                        if "agent_api" in ds:
                            st["agent_api"] = ds["agent_api"] in (True, "on", "true", "1")
                        if "agent_groups" in ds:
                            st["agent_groups"] = ", ".join(split_groups(str(ds["agent_groups"])))
                        if "context" in ds:
                            v = str(ds["context"]).strip()
                            if v and not v.isdigit():
                                return self._json(400, {"error": "Kontextlänge als Zahl, z. B. 65536"})
                            st["context"] = v
                        if ds.get("key"):
                            st["key"] = str(ds["key"]).strip()
                        if st.get("url"):
                            st["url"] = normalize_backend_url(st["url"])
                        bad = [ln for ln in (st.get("mapping") or "").splitlines() if ln.strip() and not
                               re.match(r"^\s*\S+@\S+\s*=\s*[a-z0-9][a-z0-9_-]*\s*:\s*\S+\s*$", ln)]
                        if bad:
                            return self._json(400, {"error": f"Zuordnung: „{bad[0].strip()}“ – Format: name@firma.de = profil:key"})
                    if sid == "hindsight":
                        if ds.get("mode") in ("deploy", "connect"):
                            st["mode"] = ds["mode"]
                        if ds.get("reranker") in ("local", "rrf"):
                            st["reranker"] = ds["reranker"]
                        for k in ("model", "url"):
                            if k in ds:
                                st[k] = str(ds[k]).strip().rstrip("/")
                        if st.get("url") and not re.match(r"^https?://", st["url"]):
                            st["url"] = "http://" + st["url"]
                        if ds.get("key"):
                            st["key"] = str(ds["key"]).strip()
                        if "parallel" in ds:
                            try:
                                st["parallel"] = max(1, min(32, int(ds["parallel"])))
                            except (TypeError, ValueError):
                                return self._json(400, {"error": "Gleichzeitige Anfragen: Zahl von 1 bis 32"})
                    if sid == "n8n" and isinstance(ds.get("tools"), list):
                        old = st.get("tools") or []
                        tools = []
                        for i, t in enumerate(ds["tools"][:30]):
                            if not isinstance(t, dict):
                                continue
                            key = t.get("key") or ""
                            o = t.get("orig")
                            if key == "********":  # unchanged: keep the stored key of that same entry
                                key = (old[o].get("key") or "") if isinstance(o, int) and 0 <= o < len(old) else ""
                            tools.append({k: str(t.get(k) or "").strip() for k in ("name", "url", "groups", "desc")}
                                         | {"key": key.strip()})
                        st["tools"] = tools
                    if sid == "terminal":
                        if "groups" in ds:
                            st["groups"] = ", ".join(split_groups(str(ds["groups"])))
                        if ds.get("internet") in ("all", "packages", "none"):
                            st["internet"] = ds["internet"]
                        if "browser" in ds:
                            st["browser"] = bool(ds["browser"])
                        try:
                            if "memory" in ds:
                                st["memory"] = max(1, min(256, int(ds["memory"])))
                            if "cpus" in ds:
                                st["cpus"] = max(0.5, min(64.0, float(ds["cpus"])))
                        except (TypeError, ValueError):
                            return self._json(400, {"error": "Arbeitsspeicher (GB) und CPU-Kerne als Zahl angeben"})
                    if sid == "radar":
                        if isinstance(ds.get("categories"), list):
                            cats = []
                            for c in ds["categories"][:40]:
                                if not isinstance(c, dict) or not str(c.get("name") or "").strip():
                                    continue
                                cpv = [x for x in re.split(r"[\s,;]+", str(c.get("cpv") or "") if not isinstance(
                                    c.get("cpv"), list) else " ".join(map(str, c["cpv"]))) if x]
                                bad = [x for x in cpv if not re.fullmatch(r"\d{2,8}", x.split("-")[0])]
                                if bad:
                                    return self._json(400, {"error": f"CPV-Code „{bad[0]}“: nur Ziffern, z. B. 45223 oder 45223100"})
                                kws = c.get("keywords")
                                kws = kws if isinstance(kws, list) else re.split(r"[,;\n]+", str(kws or ""))
                                cats.append({"name": str(c["name"]).strip()[:60], "cpv": [x.split("-")[0] for x in cpv],
                                             "keywords": [k.strip()[:60] for k in kws if k.strip()]})
                            if not any(c["cpv"] or c["keywords"] for c in cats):
                                return self._json(400, {"error": "Mindestens eine Kategorie mit CPV-Codes oder Suchbegriffen"})
                            st["categories"] = cats
                        try:
                            if "min_value" in ds:
                                st["min_value"] = max(0, int(float(str(ds["min_value"]).replace(".", "").replace(",", ".") or 0)))
                            if "interval_hours" in ds:
                                st["interval_hours"] = max(1, min(168, float(ds["interval_hours"])))
                            if "days_back" in ds:
                                st["days_back"] = max(1, min(90, int(ds["days_back"])))
                        except (TypeError, ValueError):
                            return self._json(400, {"error": "Mindestwert, Abstand und Tage als Zahl angeben"})
                        for k in ("profile", "model"):
                            if k in ds:
                                st[k] = str(ds[k]).strip()[:6000]
                        if isinstance(ds.get("projects_regions"), list):
                            st["projects_regions"] = [r for r in ds["projects_regions"] if r in LANDS_DE]
                        for k in ("projects_queries", "projects_feeds"):
                            if k in ds:
                                lines = [ln.strip() for ln in str(ds[k]).splitlines() if ln.strip()][:80]
                                if k == "projects_feeds" and any(not re.match(r"^https?://", ln) for ln in lines):
                                    return self._json(400, {"error": "RSS-Feeds: je Zeile eine Adresse mit http(s)://"})
                                st[k] = "\n".join(ln[:200] for ln in lines)
                        if "projects_interval" in ds:
                            try:
                                st["projects_interval"] = max(2, min(168, float(ds["projects_interval"])))
                            except (TypeError, ValueError):
                                return self._json(400, {"error": "Abstand der Projektsuche in Stunden"})
                        for k in ("analysis", "platforms", "research", "projects_enabled"):
                            if k in ds:
                                st[k] = bool(ds[k])
                        if "analysis_prompt" in ds:
                            st["analysis_prompt"] = str(ds["analysis_prompt"]).strip()[:8000]
                        if "chat_tool" in ds:
                            st["chat_tool"] = bool(ds["chat_tool"])
                        if "works_only" in ds:
                            st["works_only"] = bool(ds["works_only"])
                        for k in ("view_groups", "edit_groups", "exclude"):
                            if k in ds:
                                st[k] = ", ".join(split_groups(str(ds[k])))
                    if sid == "docuware":
                        for k in ("url", "organization", "user", "ca_pem", "client_id"):
                            if k in ds:
                                st[k] = str(ds[k]).strip()
                        if ds.get("auth") in ("oauth", "trusted"):
                            st["auth"] = ds["auth"]
                        if ds.get("client_secret") and ds["client_secret"] != "********":
                            st["client_secret"] = ds["client_secret"].strip()
                        if ds.get("password") and ds["password"] != "********":
                            st["password"] = ds["password"]
                        if "hermes_client_id" in ds:
                            st["hermes_client_id"] = str(ds["hermes_client_id"]).strip()
                        if ds.get("hermes_client_secret") and ds["hermes_client_secret"] != "********":
                            st["hermes_client_secret"] = ds["hermes_client_secret"].strip()
                        if ds.get("match") in ("email", "name"):
                            st["match"] = ds["match"]
                        if "default_on" in ds:
                            st["default_on"] = bool(ds["default_on"])
                        if "insecure" in ds:
                            st["insecure"] = bool(ds["insecure"])
                    if sid == "m365":
                        for k in ("tenant", "client_id"):
                            if k in ds:
                                st[k] = str(ds[k]).strip()
                        if ds.get("client_secret") and ds["client_secret"] != "********":
                            st["client_secret"] = ds["client_secret"].strip()
                        for k in ("mail", "calendar", "files", "default_on", "mail_write"):
                            if k in ds:
                                st[k] = bool(ds[k])
                        if "hermes_client_id" in ds:
                            st["hermes_client_id"] = str(ds["hermes_client_id"]).strip()
                        if ds.get("hermes_client_secret") and ds["hermes_client_secret"] != "********":
                            st["hermes_client_secret"] = ds["hermes_client_secret"].strip()
                    if sid == "infra":
                        if "hermes" in ds:
                            st["hermes"] = ds["hermes"] in (True, "on", "true", "1")
                        if "groups" in ds:
                            st["groups"] = ", ".join(split_groups(str(ds["groups"] or "")))
                        if isinstance(ds.get("connections"), list):
                            old = {c.get("id"): c for c in st.get("connections") or [] if isinstance(c, dict)}
                            new, names = [], set()
                            for c in ds["connections"][:50]:
                                if not isinstance(c, dict):
                                    continue
                                t = str(c.get("type") or "")
                                name = str(c.get("name") or "").strip()[:60]
                                url = str(c.get("url") or "").strip().rstrip("/")
                                if t not in INFRA_TYPES:
                                    return self._json(400, {"error": "Art: " + ", ".join(INFRA_TYPES.values())})
                                if not name or name.lower() in names:
                                    return self._json(400, {"error": f"Jede Verbindung braucht einen eigenen Namen ({name or 'leer'})"})
                                if not re.match(r"^https?://[^\s/]+", url):
                                    return self._json(400, {"error": f"{name}: Adresse mit https://, z. B. https://pve1.domain.de:8006"})
                                names.add(name.lower())
                                cid = str(c.get("id") or "") if str(c.get("id") or "") in old else secrets.token_hex(4)
                                tok = INVISIBLE.sub("", str(c.get("token") or "")).strip() if c.get("token") and c.get("token") != "********" \
                                    else (old.get(cid) or {}).get("token", "")
                                if t == "proxmox" and tok and not re.match(r"^[^@\s]+@[^!\s]+![^=\s]+=\S+$", tok):
                                    return self._json(400, {"error": f"{name}: Proxmox-Token als benutzer@realm!tokenname=geheimnis"})
                                pem = str(c.get("ca_pem") or "").strip()
                                if pem and "BEGIN CERTIFICATE" not in pem:
                                    return self._json(400, {"error": f"{name}: Zertifikat im PEM-Format (-----BEGIN CERTIFICATE-----)"})
                                new.append({"id": cid, "type": t, "name": name, "url": url, "token": tok,
                                            "verify_tls": c.get("verify_tls", True) not in (False, "false", "0", "off"),
                                            "ca_pem": pem, "groups": ", ".join(split_groups(str(c.get("groups") or ""))),
                                            "enabled": c.get("enabled", True) not in (False, "false", "0", "off")})
                            st["connections"] = new
                    if sid == "guard":
                        for k in ("mode", "admins"):
                            if k in ds:
                                v = str(ds[k] or "")
                                if v not in GUARD_MODES and not (k == "admins" and v == ""):
                                    return self._json(400, {"error": f"Modus: {', '.join(GUARD_MODES)}"})
                                st[k] = v
                        for k in ("groups_off", "groups_report", "groups_mask", "groups_block"):
                            if k in ds:
                                st[k] = ", ".join(split_groups(str(ds[k] or "")))
                        if ds.get("scope") in ("new", "all"):
                            st["scope"] = ds["scope"]
                        if ds.get("fail") in ("open", "closed"):
                            st["fail"] = ds["fail"]
                        for k in ("notify", "injection", "myrmid"):
                            if k in ds:
                                st[k] = ds[k] in (True, "on", "true", "1")
                        if "threshold" in ds:
                            try:
                                st["threshold"] = max(0.1, min(0.99, float(str(ds["threshold"]).replace(",", "."))))
                            except (TypeError, ValueError):
                                return self._json(400, {"error": "Schwelle: Zahl zwischen 0,1 und 0,99"})
                        if "entities" in ds:
                            ents = [e.strip().upper() for e in re.split(r"[,\s]+", str(ds["entities"] or "")) if e.strip()]
                            bad = [e for e in ents if e not in GUARD_ENTITIES]
                            if bad:
                                return self._json(400, {"error": "Unbekannte Datenarten: " + ", ".join(bad)})
                            st["entities"] = ",".join(ents)
                        for k in ("allow", "patterns"):
                            if k in ds:
                                st[k] = str(ds[k] or "")[:4000]
                        for ln in (st.get("patterns") or "").splitlines():
                            if ln.strip():
                                try:
                                    re.compile(ln)
                                except re.error as e:
                                    return self._json(400, {"error": f"Muster „{ln[:40]}“: {e}"})
                        if "port" in ds:
                            try:
                                st["port"] = int(ds["port"])
                                assert 1024 <= st["port"] <= 65535
                            except (TypeError, ValueError, AssertionError):
                                return self._json(400, {"error": "Port von 1024 bis 65535"})
                    if sid == "langfuse":
                        if ds.get("content") in ("metadata", "full"):
                            st["content"] = ds["content"]
                        if ds.get("users") in ("email", "id", "none"):
                            st["users"] = ds["users"]
                        if "groups" in ds:
                            st["groups"] = ", ".join(split_groups(str(ds["groups"] or "")))
                        if "admin_email" in ds:
                            v = str(ds["admin_email"] or "").strip()
                            if v and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v):
                                return self._json(400, {"error": "E-Mail-Adresse für die Anmeldung an Langfuse"})
                            st["admin_email"] = v
                    if sid == "genui":
                        if ds.get("source") in ("local", "cdn"):
                            st["source"] = ds["source"]
                        if "default_on" in ds:
                            st["default_on"] = bool(ds["default_on"])
                    if sid == "files" and ds.get("keep_days") is not None:
                        st["keep_days"] = max(1, min(365, float(ds["keep_days"])))
                    if sid == "images":
                        if ds.get("mode") in ("cpu", "cuda", "external", "backend"):
                            st["mode"] = ds["mode"]
                        if ds.get("model") in IMAGE_MODELS:
                            st["model"] = ds["model"]
                        for k in ("size", "url", "ext_model"):
                            if k in ds:
                                st[k] = str(ds[k]).strip()
                        if ds.get("key"):
                            st["key"] = str(ds["key"]).strip()
                        if ds.get("api") in ("openai", "comfyui"):
                            st["api"] = ds["api"]
                        for k in ("workflow", "nodes"):
                            if k in ds:
                                v = str(ds[k]).strip()
                                if v:
                                    try:
                                        parsed = json.loads(v)
                                    except ValueError as e:
                                        return self._json(400, {"error": f"{'Workflow' if k == 'workflow' else 'Knoten'}: kein gültiges JSON ({e})"})
                                    if k == "nodes" and not isinstance(parsed, list):
                                        return self._json(400, {"error": "Knoten: eine Liste wie [{\"type\": \"prompt\", \"key\": \"text\", \"node_ids\": [\"6\"]}]"})
                                    v = json.dumps(parsed)
                                st[k] = v
                        if st.get("mode") == "backend":
                            info = backend_image_info(cfg)
                            if info.get("error"):
                                if st.get("api") == "comfyui" and not (st.get("workflow") and st.get("nodes")):
                                    return self._json(400, {"error": info["error"]})
                                event(f"Bilder: {info['error']}", "warn")
                            else:
                                st["backend_info"] = info
                                if st.get("api") == "comfyui" and info.get("engine") != "comfyui" \
                                        and not (st.get("workflow") and st.get("nodes")):
                                    return self._json(400, {"error": "Auf MyrmidLM läuft stable-diffusion.cpp, nicht "
                                                                     "ComfyUI: dort die Engine ComfyUI wählen oder hier "
                                                                     "die OpenAI-Schnittstelle nutzen."})
                        if st.get("size") and not re.match(r"^\d{3,4}x\d{3,4}$", st["size"]):
                            return self._json(400, {"error": "Bildgröße im Format 512x512"})
                        if st.get("mode") == "external" and not st.get("url"):
                            return self._json(400, {"error": "Für einen externen Dienst bitte die Adresse angeben."})
                    cur["settings"] = st
                cfg.setdefault("solutions", {})[sid] = cur
                label = cat["label"]
            else:
                cs = next((c for c in custom_solutions(cfg) if c["id"] == sid), None)
                if not cs:
                    return self._json(404, {"error": "Unbekannte Lösung"})
                if "enabled" in data:
                    cs["enabled"] = bool(data["enabled"])
                label = cs.get("label") or sid
            errs = validate(cfg)
            route_errs = [e for e in errs if e.startswith(label + ":")]
            if route_errs:
                return self._json(400, {"error": "; ".join(route_errs)})
            save_config(cfg)
            if "enabled" in data:
                event(f"Lösung {label} {'aktiviert' if data['enabled'] else 'deaktiviert'}")
            return self._json(200, {"ok": True, "solutions": solutions_status(cfg)})
        if path == "/api/custom":
            cfg = load_config()
            spec, err = parse_custom(data, custom_solutions(cfg))
            if err:
                return self._json(400, {"error": err})
            lst = [c for c in custom_solutions(cfg) if c["id"] != spec["id"]] + [spec]
            cfg["custom"] = lst
            errs = [e for e in validate(cfg) if e.startswith(spec["label"] + ":") or spec["id"] in e]
            if errs:
                return self._json(400, {"error": "; ".join(errs)})
            save_config(cfg)
            event(f"Eigene Lösung {spec['label']} gespeichert ({spec['image']})")
            return self._json(200, {"ok": True, "solutions": solutions_status(cfg)})
        m = re.match(r"^/api/custom/([a-z0-9\-]+)/delete$", path)
        if m:
            cfg = load_config()
            cfg["custom"] = [c for c in custom_solutions(cfg) if c["id"] != m.group(1)]
            save_config(cfg)
            event(f"Eigene Lösung {m.group(1)} entfernt (Daten-Volumes bleiben erhalten)")
            return self._json(200, {"ok": True, "solutions": solutions_status(cfg)})
        m = re.match(r"^/api/service/([a-z0-9\-]+)/(start|stop|restart)$", path)
        if m:
            name, action = m.groups()
            if name not in all_service_names(load_config()):
                return self._json(404, {"error": "Unbekannter Dienst"})
            code, out = run(compose_cmd("up", "-d", "--no-recreate", name) if action == "start"
                            else compose_cmd(action, name), timeout=600 if action == "start" else 120)
            event(f"Dienst {name}: {ACTION_DE[action]}" + ("" if code == 0 else " fehlgeschlagen"),
                  "info" if code == 0 else "error")
            return self._json(200 if code == 0 else 500, {"ok": code == 0, "output": out})
        return self._json(404, {"error": "Nicht gefunden"})


def serve() -> None:
    global MON
    MON = Monitor()
    cfg = load_config()
    compose = STACK / "compose.yaml"
    before = compose.read_text() if compose.exists() else None
    if before is not None or not needs_setup(cfg):
        render(cfg)  # a new Formica version may write the files differently
    if before is not None and cfg.get("applied") and (compose.read_text() != before or caddy_stale()):
        log("Neue Formica-Version: Dienste werden mit den neuen Einstellungen gestartet")
        apply_stack()
    threading.Thread(target=check_update, daemon=True).start()
    BackupScheduler()
    threading.Thread(target=cleanup_watch, daemon=True).start()
    threading.Thread(target=names_watch, daemon=True).start()
    migrate_control()
    if needs_setup(cfg):
        log(f"Einrichtung offen. Einrichtungscode: {setup_token()}")
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    event(f"Formica {version()} gestartet")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd == "render":
        render(load_config())
        print(f"Geschrieben: {STACK}/compose.yaml und caddy/Caddyfile")
    elif cmd == "token":
        if not needs_setup(load_config()):
            print("Formica ist bereits eingerichtet. Passwort vergessen: formica.py reset-password")
        else:
            print(setup_token())
    elif cmd == "reset-password":
        cfg = load_config()
        a = find_admin(cfg, "admin")
        if a:
            a["pw"] = None
        for x in cfg.get("admins") or []:  # no admin with a password left: the setup code opens again
            if x.get("role") == "admin":
                x["pw"] = None
        save_config(cfg)
        SESSIONS.clear()
        TOKEN_FILE.unlink(missing_ok=True)
        print("Passwörter der Admins entfernt (Entra-Anmeldung bleibt). Neuer Einrichtungscode:", setup_token())
    elif cmd == "version":
        print(version())
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
