"""Document context pass: one short model call over the start of the document.

Extracts the entity name (English and Arabic), period, industry, framework and
currency. Every passage prompt includes them as a summary.

The Arabic name is kept for the report only, never sent to the translation
prompts or fixed as a term: small models misspell it ("فلسون" for Falcon) or
return just the legal form ("ذ.م.م"), and the translator copied it everywhere.
Without it the translator names the company correctly, and learned labels keep
the name consistent.

Recurring financial terms are not asked for: the standard glossary covers them,
and asking for them made this call several times slower (long Arabic answers)
while the terms small models returned were unusable (Arabic in both fields).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .checks import clean_arabic_term
from .ooxml import has_arabic
from .prompts import context_messages, summary_text
from .segment import Passage
from .writeback import strip_tags

# The cover page and the first statement hold all six facts. ~2,500 characters is
# ~600 tokens of English, which keeps the call short on a CPU.
CONTEXT_CHARS = 2500
MAX_ANSWER_TOKENS = 300
_FIELDS = ("entity_en", "entity_ar", "period_en", "industry", "framework", "currency")


@dataclass
class DocContext:
    entity_en: str = ""
    entity_ar: str = ""
    period_en: str = ""
    industry: str = ""
    framework: str = ""
    currency: str = ""
    raw: str = ""                 # model answer, kept for diagnosis
    error: str = ""

    def as_dict(self) -> dict:
        data = {k: getattr(self, k) for k in _FIELDS}
        data["error"] = self.error
        if self.error:
            data["raw"] = self.raw[:1000]     # what the model actually answered
        return data

    @property
    def summary(self) -> str:
        return summary_text(self.as_dict())


def opening_text(passages: list[Passage], limit: int = CONTEXT_CHARS) -> str:
    """The first unique text passages, one per line, up to `limit` characters."""
    lines, seen, size = [], set(), 0
    for p in passages:
        if not p.translatable:
            continue
        text = strip_tags(p.source)
        if text in seen:
            continue
        seen.add(text)
        if size + len(text) > limit:
            break
        lines.append(text)
        size += len(text) + 1
    return "\n".join(lines)


def extract_context(passages: list[Passage], client) -> DocContext:
    text = opening_text(passages)
    if not text:
        return DocContext(error="no text found")
    messages = context_messages(text)
    ctx = parse_context(client.chat(messages, json_mode=True, max_tokens=MAX_ANSWER_TOKENS))
    if ctx.error:
        # Some models (seen with Fanar) return nothing in Ollama's JSON mode;
        # ask once more without it and take the JSON out of the plain answer.
        retry = parse_context(client.chat(messages, max_tokens=MAX_ANSWER_TOKENS))
        if not retry.error:
            return retry
        ctx.raw = f"JSON mode: {ctx.raw!r}\nplain: {retry.raw!r}"
    return ctx


def parse_context(raw: str) -> DocContext:
    ctx = DocContext(raw=raw or "")
    data = _load_json(raw)
    if not isinstance(data, dict):
        ctx.error = "context answer was not valid JSON"
        return ctx
    for key in _FIELDS:
        value = data.get(key)
        if isinstance(value, str):
            setattr(ctx, key, value.strip())
    ctx.entity_ar = _plausible_arabic_name(ctx.entity_ar, ctx.entity_en)
    return ctx


_TASHKEEL = re.compile("[\u064b-\u065f\u0670]")       # Arabic vowel marks (tashkeel)
_LEGAL_FORM = re.compile(r"^[^\s]*\.[^\s]*$")        # W.L.L. / ذ.م.م / ش.م.ب ...


def _plausible_arabic_name(ar: str, en: str) -> str:
    """The Arabic name without vowel marks, or "" if it cannot be the full name."""
    ar = _TASHKEEL.sub("", ar or "").strip()
    if not ar or not has_arabic(ar) or not clean_arabic_term(ar):
        return ""
    words = lambda text: [w for w in text.split() if not _LEGAL_FORM.match(w) and w != "&"]  # noqa: E731
    ar_words, en_words = words(ar), words(en or "")
    if not ar_words or len(ar_words) * 2 < len(en_words):       # only a legal form, or far too short
        return ""
    return ar


def _load_json(raw: str):
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        pass
    m = re.search(r"\{.*\}", raw or "", re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    return None
