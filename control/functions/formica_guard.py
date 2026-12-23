"""
title: Formica Datenschutz
author: Formica
description: Prüft, was Benutzer schreiben, bevor das Modell es sieht: personenbezogene Daten maskieren (Presidio), Prompt-Injections melden oder sperren. Eingerichtet und gepflegt von Formica, Einstellungen in Formica.
version: 1.0.0
"""
# Installed by Formica (Lösung „Datenschutz-Prüfung“). Changes here are overwritten by Formica:
# set modes and groups in Formica's solution card.

import asyncio
import inspect
import json
import urllib.request

from pydantic import BaseModel, Field


class Filter:
    class Valves(BaseModel):
        priority: int = Field(default=-10, description="Vor allen anderen Filtern (auch vor Langfuse)")
        url: str = Field(default="http://guard:8000/check")
        key: str = Field(default="")
        mode: str = Field(default="mask", description="off | report | mask | block")
        groups_off: str = Field(default="", description="Gruppen ohne Prüfung (Komma)")
        groups_report: str = Field(default="", description="Gruppen: nur melden")
        groups_mask: str = Field(default="", description="Gruppen: maskieren")
        groups_block: str = Field(default="", description="Gruppen: maskieren und sperren")
        admins: str = Field(default="", description="Modus für Admins (leer = wie die anderen)")
        scope: str = Field(default="new", description="new = nur der neue Text, all = das ganze Gespräch")
        fail: str = Field(default="open", description="open = durchlassen, closed = Anfrage ablehnen")
        timeout_s: int = Field(default=15)
        notify: bool = Field(default=True, description="Dem Benutzer zeigen, was maskiert wurde")

    def __init__(self):
        self.valves = self.Valves()

    @staticmethod
    def _names(text: str) -> set:
        return {g.strip().lower() for g in (text or "").split(",") if g.strip()}

    async def _groups(self, uid: str) -> set:
        try:
            from open_webui.models.groups import Groups
            r = Groups.get_groups_by_member_id(uid)
            if inspect.isawaitable(r):
                r = await r
            return {str(getattr(g, "name", "") or "").lower() for g in (r or [])} | \
                   {str(getattr(g, "id", "") or "").lower() for g in (r or [])}
        except Exception:
            return set()

    async def _mode(self, user: dict) -> str:
        v = self.valves
        if (user or {}).get("role") == "admin" and v.admins:
            return v.admins
        mine = await self._groups((user or {}).get("id") or "")
        for mode in ("block", "mask", "report", "off"):  # the strictest group wins
            if mine & self._names(getattr(v, "groups_" + mode)):
                return mode
        return v.mode

    def _slots(self, body: dict) -> list:
        msgs = body.get("messages") or []
        start = 0
        if self.valves.scope != "all":
            for i in range(len(msgs) - 1, -1, -1):
                if isinstance(msgs[i], dict) and msgs[i].get("role") == "assistant":
                    start = i + 1
                    break
        out = []
        for m in msgs[start:]:
            if not isinstance(m, dict) or m.get("role") not in ("user", "tool"):
                continue
            c = m.get("content")
            if isinstance(c, str) and c.strip():
                out.append((m, "content"))
            elif isinstance(c, list):
                out.extend((p, "text") for p in c if isinstance(p, dict) and p.get("type") == "text"
                           and isinstance(p.get("text"), str) and p["text"].strip())
        return out

    async def inlet(self, body: dict, __user__: dict = None, __event_emitter__=None) -> dict:
        mode = await self._mode(__user__ or {})
        if mode not in ("report", "mask", "block"):
            return body
        slots = self._slots(body)
        if not slots:
            return body
        req = json.dumps({"version": 1, "mode": mode, "texts": [box[k] for box, k in slots],
                          "key": "Open WebUI: " + str((__user__ or {}).get("email") or "")}).encode()
        def ask() -> dict:
            r = urllib.request.Request(self.valves.url, req, {"Content-Type": "application/json",
                                                              "Authorization": "Bearer " + self.valves.key})
            with urllib.request.urlopen(r, timeout=self.valves.timeout_s) as resp:
                return json.loads(resp.read() or b"{}")

        try:
            ans = await asyncio.get_running_loop().run_in_executor(None, ask)  # the chat server keeps serving
        except Exception:
            if self.valves.fail == "closed":
                raise Exception("Die Datenschutz-Prüfung ist gerade nicht erreichbar. Die Nachricht wurde nicht "
                                "an das Modell gesendet. Bitte später noch einmal versuchen.")
            return body
        finds = [f for f in (ans.get("findings") or []) if isinstance(f, dict)]
        if ans.get("block") and mode == "block":
            raise Exception("Diese Nachricht wurde nicht gesendet: " + str(ans.get("reason") or "von der Prüfung gesperrt")
                            + ". Bei Fragen an die IT wenden.")
        texts = ans.get("texts")
        if mode in ("mask", "block") and finds and isinstance(texts, list) and len(texts) == len(slots):
            for (box, k), t in zip(slots, texts):
                if isinstance(t, str):
                    box[k] = t
            if self.valves.notify and __event_emitter__:
                what = ", ".join(f"{f.get('count', 1)}× {f.get('type')}" for f in finds)
                try:
                    await __event_emitter__({"type": "status", "data": {
                        "description": f"Datenschutz: maskiert, bevor das Modell es sah ({what})", "done": True}})
                except Exception:
                    pass
        return body
