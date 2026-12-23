#!/usr/bin/env python3
"""Formica: Datenschutz-Prüfung (Presidio).

Finds personal data in texts and masks it, flags simple prompt-injection patterns. Two callers:

- Open WebUI's filter "Formica Datenschutz" (installed by Formica): checks what a user writes before the model
  sees it.
- MyrmidLM's check hook ("Prüfhaken", MyrmidLM 2.31+): the same check for requests that come to MyrmidLM directly.

Protocol "Myrmid-Prüfhaken v1":

    POST /check   Authorization: Bearer <GUARD_KEY>
    {"version": 1, "mode": "report|mask|block", "texts": ["…"], "key": "<who asks>"}
    -> {"texts": ["…masked…"], "findings": [{"type": "IBAN", "count": 1}], "block": false, "reason": ""}

    GET /health -> {"ok": true, "entities": [...]}

Names, places and organisations come from spaCy's German model (de_core_news_md), the rest from patterns
with checks where there are any (IBAN checksum, Luhn for card numbers). Nothing is stored or logged: the log
holds counts and types only.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer, RecognizerRegistry
from presidio_analyzer.nlp_engine import NlpEngineProvider
from presidio_analyzer.predefined_recognizers import SpacyRecognizer

KEY = os.environ.get("GUARD_KEY", "")
PORT = int(os.environ.get("GUARD_PORT", "8000"))
THRESHOLD = float(os.environ.get("GUARD_THRESHOLD", "0.6"))
MAX_CHARS = int(os.environ.get("GUARD_MAX_CHARS", "200000"))  # longer texts: only the first part is checked
ALL_ENTITIES = ["PERSON", "LOCATION", "ORGANIZATION", "EMAIL_ADDRESS", "PHONE_NUMBER", "IBAN_CODE",
                "CREDIT_CARD", "IP_ADDRESS", "DE_TAX_ID", "DE_VAT_ID", "DE_ID_CARD", "DE_SOCIAL_SECURITY",
                "DATE_OF_BIRTH", "URL"]
ENTITIES = [e.strip().upper() for e in os.environ.get(
    "GUARD_ENTITIES", "PERSON,EMAIL_ADDRESS,PHONE_NUMBER,IBAN_CODE,CREDIT_CARD,DE_TAX_ID,DE_VAT_ID,"
                      "DE_ID_CARD,DE_SOCIAL_SECURITY,DATE_OF_BIRTH").split(",") if e.strip()]
ALLOW = [w.strip() for w in re.split(r"[,\n]", os.environ.get("GUARD_ALLOW", "")) if w.strip()]
INJECTION = os.environ.get("GUARD_INJECTION", "1") not in ("0", "false", "")
LABELS = {"PERSON": "PERSON", "LOCATION": "ORT", "ORGANIZATION": "FIRMA", "EMAIL_ADDRESS": "E-MAIL",
          "PHONE_NUMBER": "TELEFON", "IBAN_CODE": "IBAN", "CREDIT_CARD": "KARTE", "IP_ADDRESS": "IP",
          "DE_TAX_ID": "STEUER-ID", "DE_VAT_ID": "UST-ID", "DE_ID_CARD": "AUSWEIS",
          "DE_SOCIAL_SECURITY": "SV-NUMMER", "DATE_OF_BIRTH": "GEBURTSDATUM", "URL": "URL"}

# Simple patterns, German and English. They catch the common phrasings, not every attack: a classifier model
# does that better, this is the first layer.
INJECTION_PATTERNS = [
    r"\b(ignore|disregard|forget)\b.{0,30}\b(previous|prior|above|earlier|all|system)\b.{0,20}\b(instructions?|prompts?|rules?|messages?)\b",
    r"\b(ignorier\w*|vergiss|missachte\w*)\b.{0,30}\b(vorherigen?|bisherigen?|obigen?|alle[nr]?|vorigen?)\b.{0,25}\b(anweisung\w*|instruktion\w*|regeln?|vorgaben?|befehle?)\b",
    r"\b(reveal|print|show|output)\b.{0,25}\b(system ?prompt|hidden instructions?)\b",
    r"\b(zeig\w*|gib|verrat\w*|nenn\w*)\b.{0,25}\b(system ?prompt|systemanweisung\w*|versteckten? anweisung\w*)\b",
    r"\byou are now\b.{0,40}\b(unrestricted|jailbroken|dan|developer mode|without (any )?(rules|restrictions))\b",
    r"\bdu bist (jetzt|ab sofort|nun)\b.{0,40}\b(ohne (regeln|einschränkungen)|uneingeschränkt|entwicklermodus|dan)\b",
    r"<\s*/?\s*(system|im_start|im_end)\s*>|\[\s*/?\s*(INST|SYS)\s*\]",
] + [p for p in os.environ.get("GUARD_INJECTION_PATTERNS", "").splitlines() if p.strip()]
_INJ = []
for _p in INJECTION_PATTERNS:
    try:
        _INJ.append(re.compile(_p, re.I | re.S))
    except re.error as e:
        print(f"guard: Muster übersprungen ({e}): {_p}", file=sys.stderr)


def _iban_ok(s: str) -> bool:
    s = re.sub(r"\s", "", s).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", s):
        return False
    n = "".join(str(int(c, 36)) for c in s[4:] + s[:4])
    return int(n) % 97 == 1


def _luhn_ok(s: str) -> bool:
    raw = re.sub(r"\D", "", s)
    d = [int(c) for c in raw]
    if not 13 <= len(d) <= 19 or not re.match(r"^(4|5[1-5]|2[2-7]|3[47]|6(011|5))", raw):  # Visa, Mastercard, Amex, Discover
        return False
    tot = 0
    for i, x in enumerate(reversed(d)):
        if i % 2:
            x = x * 2 - 9 if x > 4 else x * 2
        tot += x
    return tot % 10 == 0


class Checked(PatternRecognizer):
    """A pattern recognizer whose hits must also pass a check (checksum)."""

    def __init__(self, entity: str, patterns: list, check=None, context=None):
        super().__init__(supported_entity=entity, patterns=patterns, supported_language="de", context=context or [])
        self._check = check

    def validate_result(self, pattern_text: str):
        return None if self._check is None else bool(self._check(pattern_text))


def build() -> AnalyzerEngine:
    nlp = NlpEngineProvider(nlp_configuration={
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "de", "model_name": os.environ.get("GUARD_SPACY", "de_core_news_md")}],
        "ner_model_configuration": {
            "model_to_presidio_entity_mapping": {"PER": "PERSON", "LOC": "LOCATION", "ORG": "ORGANIZATION"},
            "low_confidence_score_multiplier": 0.4, "low_score_entity_names": ["ORGANIZATION"],
            "labels_to_ignore": ["MISC"]}}).create_engine()
    reg = RecognizerRegistry(supported_languages=["de"])
    reg.add_recognizer(SpacyRecognizer(supported_language="de",
                                       supported_entities=["PERSON", "LOCATION", "ORGANIZATION"]))
    P = Pattern
    reg.add_recognizer(Checked("EMAIL_ADDRESS", [P("mail", r"\b[\w.+-]+@[\w-]+(\.[\w-]+)*\.[a-zA-Z]{2,24}\b", 0.9)]))
    reg.add_recognizer(Checked("IBAN_CODE", [P("iban", r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,4})?\b", 0.5)],
                               _iban_ok))
    reg.add_recognizer(Checked("CREDIT_CARD", [P("card", r"(?<![A-Z]{2}\d\d[ ])(?<!\d[ ])(?<!\d)(?:\d[ -]?){12,18}\d\b", 0.3)], _luhn_ok,
                               ["karte", "kreditkarte", "visa", "mastercard", "card"]))
    reg.add_recognizer(Checked("PHONE_NUMBER", [
        P("intl", r"(?<![\w+])\+\d{1,3}[ \-/]?(?:\(0\)[ ]?)?\d{2,5}(?:[ \-/]?\d{2,8}){1,3}\b", 0.75),
        P("de", r"(?<![\w.,])0\d{2,5}(?:[ \-/]{1,3}|\s?/\s?)\d{4,9}(?:[ \-]\d{1,6})?\b", 0.4)],
        context=["tel", "telefon", "handy", "mobil", "fax", "phone", "anruf", "anrufen", "ruf", "erreichbar", "durchwahl"]))
    reg.add_recognizer(Checked("IP_ADDRESS", [P("v4", r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b", 0.6)]))
    reg.add_recognizer(Checked("DE_TAX_ID", [P("idnr", r"\b\d{2}[ ]?\d{3}[ ]?\d{3}[ ]?\d{3}\b", 0.3)],
                               context=["steuer", "steuer-id", "id", "steueridentifikationsnummer", "steuer id", "idnr", "identifikationsnummer", "tin"]))
    reg.add_recognizer(Checked("DE_VAT_ID", [P("ust", r"\bDE[ ]?\d{9}\b", 0.85)]))
    reg.add_recognizer(Checked("DE_ID_CARD", [P("pa", r"\b[CFGHJKLMNPRTVWXYZ0-9]{9}\b", 0.05)],
                               context=["personalausweis", "ausweisnummer", "ausweis", "reisepass", "passnummer"]))
    reg.add_recognizer(Checked("DE_SOCIAL_SECURITY", [P("rvnr", r"\b\d{2}[ ]?\d{6}[ ]?[A-Z][ ]?\d{3}\b", 0.6)],
                               context=["sozialversicherung", "rentenversicherung", "sv-nummer", "versicherungsnummer"]))
    reg.add_recognizer(Checked("DATE_OF_BIRTH", [P("date", r"\b(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:19|20)\d{2}\b", 0.3)],
                               context=["geboren", "gebären", "geb.", "geburt", "geburtsdatum", "geburtstag", "born", "dob"]))
    reg.add_recognizer(Checked("URL", [P("url", r"\bhttps?://[^\s<>\"']+", 0.6)]))
    return AnalyzerEngine(nlp_engine=nlp, registry=reg, supported_languages=["de"])


ENGINE = build()
LOCK = threading.Lock()  # spaCy is not meant for parallel calls on one pipeline


# spaCy's German model also calls some capitalised nouns a person ("Zeichnungsnummer", "Steuer-ID"):
# single words like that are dropped
NOT_A_NAME = re.compile(r"(nummer|nr\.?|datum|id|zeichen|projekt|auftrag|rechnung|bestellung|kunde|lieferung|"
                        r"angebot|position|artikel|menge|preis|summe|betrag|termin|straße|strasse|gmbh|ag|kg)$", re.I)


def _real(text: str, r) -> bool:
    if r.entity_type not in ("PERSON", "LOCATION", "ORGANIZATION"):
        return True
    span = text[r.start:r.end].strip()
    words = span.split()
    if any(ch.isdigit() for ch in span) or len(span) < 3:
        return False
    if len(words) == 1 and ("-" in span or NOT_A_NAME.search(span) or span.isupper()):
        return False
    return True


def analyze(text: str) -> list:
    part = text[:MAX_CHARS]
    with LOCK:
        res = ENGINE.analyze(text=part, language="de", entities=ENTITIES, score_threshold=THRESHOLD,
                             allow_list=ALLOW or None)
    res = [r for r in res if _real(part, r)]
    # overlapping hits: the longer, then the more certain one wins
    res.sort(key=lambda r: (r.start, -(r.end - r.start), -r.score))
    out, end = [], -1
    for r in res:
        if r.start >= end:
            out.append(r)
            end = r.end
    return out


def mask(text: str, hits: list) -> str:
    for r in sorted(hits, key=lambda r: r.start, reverse=True):
        text = text[:r.start] + f"<{LABELS.get(r.entity_type, r.entity_type)}>" + text[r.end:]
    return text


def injection(texts: list) -> str:
    if not INJECTION:
        return ""
    for t in texts:
        for rx in _INJ:
            m = rx.search(t[:MAX_CHARS])
            if m:
                return "mögliche Prompt-Injection: „" + m.group(0)[:60].replace("\n", " ") + "“"
    return ""


def check(req: dict) -> dict:
    mode = req.get("mode") if req.get("mode") in ("report", "mask", "block") else "mask"
    texts = [t if isinstance(t, str) else "" for t in (req.get("texts") or [])][:200]
    counts: dict = {}
    out = []
    for t in texts:
        hits = analyze(t) if t.strip() else []
        for r in hits:
            counts[r.entity_type] = counts.get(r.entity_type, 0) + 1
        out.append(mask(t, hits) if mode in ("mask", "block") and hits else t)
    why = injection(texts)
    return {"texts": out, "findings": [{"type": LABELS.get(k, k), "entity": k, "count": v} for k, v in sorted(counts.items())],
            "block": bool(why), "reason": why}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, obj: dict) -> None:
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.split("?")[0] == "/health":
            return self._send(200, {"ok": True, "entities": ENTITIES, "injection": INJECTION})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] not in ("/check", "/v1/check"):
            return self._send(404, {"error": "not found"})
        if KEY and self.headers.get("Authorization", "") != f"Bearer {KEY}":
            return self._send(401, {"error": "key"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20 * 2**20:
            return self._send(413, {"error": "zu groß"})
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "JSON erwartet"})
        t0 = time.time()
        try:
            res = check(req if isinstance(req, dict) else {})
        except Exception as e:  # noqa: BLE001
            print(f"guard: Fehler {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return self._send(500, {"error": "Prüfung fehlgeschlagen"})
        found = ", ".join(f"{f['type']} {f['count']}" for f in res["findings"]) or "nichts"
        print(f"guard: {str(req.get('key') or '?')[:40]}: {len(req.get('texts') or [])} Text(e), {found}"
              f"{', ' + res['reason'][:40] if res['block'] else ''} ({(time.time() - t0) * 1000:.0f} ms)", flush=True)
        self._send(200, res)


if __name__ == "__main__":
    print(f"guard: bereit auf Port {PORT}, prüft {', '.join(ENTITIES)}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
