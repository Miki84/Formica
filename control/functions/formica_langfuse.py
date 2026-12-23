"""
title: Formica Langfuse
author: Formica
description: Meldet Chats an Langfuse (Nachvollziehbarkeit): je Antwort Modell, Dauer, Token und Benutzer, auf Wunsch mit Frage und Antwort. Nur für die in Formica gewählten Gruppen. Eingerichtet und gepflegt von Formica.
version: 1.0.0
"""
# Installed by Formica (Lösung „Langfuse“). Changes here are overwritten by Formica.
# Sends one OpenTelemetry span per answer to Langfuse (OTLP/HTTP JSON, /api/public/otel/v1/traces,
# ingestion version 4). In the background: the chat never waits for Langfuse.

import asyncio
import base64
import inspect
import json
import secrets
import time
import urllib.request

from pydantic import BaseModel, Field


class Filter:
    class Valves(BaseModel):
        priority: int = Field(default=50, description="Nach der Datenschutz-Prüfung")
        url: str = Field(default="http://langfuse-web:3000")
        public_key: str = Field(default="")
        secret_key: str = Field(default="")
        content: str = Field(default="metadata", description="metadata = nur Kennzahlen, full = mit Frage und Antwort")
        groups: str = Field(default="", description="Nur diese Gruppen (Komma), leer = alle")
        users: str = Field(default="email", description="email | id | none: wie Benutzer in Langfuse erscheinen")
        environment: str = Field(default="formica")

    def __init__(self):
        self.valves = self.Valves()
        self.started = {}

    async def _allowed(self, user: dict) -> bool:
        want = {g.strip().lower() for g in (self.valves.groups or "").split(",") if g.strip()}
        if not want:
            return True
        try:
            from open_webui.models.groups import Groups
            r = Groups.get_groups_by_member_id((user or {}).get("id") or "")
            if inspect.isawaitable(r):
                r = await r
            mine = {str(getattr(g, "name", "") or "").lower() for g in (r or [])} | \
                   {str(getattr(g, "id", "") or "").lower() for g in (r or [])}
        except Exception:
            return False
        return bool(mine & want)

    @staticmethod
    def _key(body: dict, meta: dict) -> str:
        return str((meta or {}).get("message_id") or body.get("id") or (meta or {}).get("chat_id")
                   or body.get("chat_id") or "")

    async def inlet(self, body: dict, __user__: dict = None, __metadata__: dict = None) -> dict:
        k = self._key(body, __metadata__ or {})
        if k:
            self.started[k] = time.time_ns()
            if len(self.started) > 2000:  # answers that never came back
                for old in sorted(self.started, key=self.started.get)[:500]:
                    self.started.pop(old, None)
        return body

    @staticmethod
    def _attr(k: str, v) -> dict:
        if isinstance(v, bool):
            return {"key": k, "value": {"boolValue": v}}
        if isinstance(v, int):
            return {"key": k, "value": {"intValue": str(v)}}
        if isinstance(v, (list, tuple)):
            return {"key": k, "value": {"arrayValue": {"values": [{"stringValue": str(x)} for x in v]}}}
        return {"key": k, "value": {"stringValue": v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}}

    def _send(self, payload: dict) -> None:
        v = self.valves
        auth = base64.b64encode(f"{v.public_key}:{v.secret_key}".encode()).decode()
        r = urllib.request.Request(v.url.rstrip("/") + "/api/public/otel/v1/traces",
                                   json.dumps(payload, ensure_ascii=False).encode(),
                                   {"Content-Type": "application/json", "Authorization": "Basic " + auth,
                                    "x-langfuse-ingestion-version": "4"})
        try:
            urllib.request.urlopen(r, timeout=15).read()
        except Exception as e:
            print(f"Formica Langfuse: nicht gemeldet: {e}")

    async def outlet(self, body: dict, __user__: dict = None, __metadata__: dict = None) -> dict:
        v = self.valves
        if not v.public_key or not v.secret_key or not await self._allowed(__user__ or {}):
            return body
        meta = __metadata__ or {}
        msgs = [m for m in (body.get("messages") or []) if isinstance(m, dict)]
        answer = next((m for m in reversed(msgs) if m.get("role") == "assistant"), {})
        asked = [m for m in msgs if m is not answer]
        end = time.time_ns()
        start = self.started.pop(self._key(body, meta), None) or (end - 1_000_000)
        usage = answer.get("usage") or (answer.get("info") or {}).get("usage") or {}
        inp = usage.get("prompt_tokens") or usage.get("input_tokens")
        out = usage.get("completion_tokens") or usage.get("output_tokens")
        user = __user__ or {}
        uid = user.get("email") if v.users == "email" else user.get("id") if v.users == "id" else ""
        text = lambda m: m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content"), ensure_ascii=False)  # noqa: E731
        attrs = [self._attr("langfuse.observation.type", "generation"),
                 self._attr("langfuse.trace.name", "Chat"),
                 self._attr("langfuse.observation.model.name", str(body.get("model") or "")),
                 self._attr("langfuse.environment", v.environment or "formica"),
                 self._attr("langfuse.trace.tags", ["open-webui", "formica"]),
                 self._attr("langfuse.observation.metadata.messages", len(asked)),
                 self._attr("langfuse.observation.metadata.answer_chars", len(text(answer) or ""))]
        sess = str(meta.get("chat_id") or body.get("chat_id") or "")
        if sess:
            attrs.append(self._attr("langfuse.session.id", sess))
        if uid:
            attrs.append(self._attr("langfuse.user.id", str(uid)))
        if inp or out:
            attrs.append(self._attr("langfuse.observation.usage_details",
                                    json.dumps({"input": int(inp or 0), "output": int(out or 0)})))
        if v.content == "full":
            attrs.append(self._attr("langfuse.observation.input",
                                    [{"role": m.get("role"), "content": text(m)} for m in asked][-30:]))
            attrs.append(self._attr("langfuse.observation.output", text(answer) or ""))
        span = {"traceId": secrets.token_hex(16), "spanId": secrets.token_hex(8), "name": "Chat", "kind": 1,
                "startTimeUnixNano": str(start), "endTimeUnixNano": str(end), "attributes": attrs}
        payload = {"resourceSpans": [{"resource": {"attributes": [self._attr("service.name", "formica-open-webui")]},
                                      "scopeSpans": [{"scope": {"name": "formica"}, "spans": [span]}]}]}
        try:
            asyncio.get_running_loop().run_in_executor(None, self._send, payload)
        except RuntimeError:
            self._send(payload)
        return body
