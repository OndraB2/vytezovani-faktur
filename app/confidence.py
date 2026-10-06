"""Per-field extraction confidence.

Combines two independent signals for each extracted value:
- model probability: the weakest token probability (from logprobs) among the
  tokens the LLM generated for that value — one doubtful digit makes the whole
  IČO doubtful;
- grounding: whether the (normalized) value actually occurs in the OCR text,
  which catches hallucinated or mis-transformed values.

score = model probability, multiplied by UNGROUNDED_PENALTY when the value
cannot be found in the document. Empty values get no score — a confident
"null" is not a confident value; validation reports missing data.
"""

import html
import json
import math
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

from .schema import ITEM_FIELDS, Invoice, parse_date

UNGROUNDED_PENALTY = 0.65  # a sure-but-unverifiable value lands in "medium", not "low"
HIGH, MEDIUM = 0.9, 0.6


class FieldConfidence(BaseModel):
    score: float
    model_prob: float | None = None  # None when the provider returned no logprobs
    grounded: bool


class OcrQuality(BaseModel):
    grade: str | None = None
    mean_score: float | None = None
    ocr_score: float | None = None


class ConfidenceReport(BaseModel):
    overall: float | None = None  # mean of field scores
    fields: dict[str, FieldConfidence] = {}
    ocr: OcrQuality | None = None


def level(score: float) -> str:
    return "high" if score >= HIGH else "medium" if score >= MEDIUM else "low"


# --- JSON value spans ---------------------------------------------------------

class _SpanParser:
    """Minimal JSON parser recording the character span of every leaf value by path."""

    _WS = " \t\r\n"

    def __init__(self, text: str):
        self.s, self.i, self.spans = text, 0, {}

    def parse(self) -> dict[str, tuple[int, int]]:
        self._value("")
        return self.spans

    def _skip(self):
        while self.i < len(self.s) and self.s[self.i] in self._WS:
            self.i += 1

    def _value(self, path: str):
        self._skip()
        c = self.s[self.i]
        if c == "{":
            self.i += 1
            self._skip()
            while self.s[self.i] != "}":
                key = self._string()
                self._skip()
                self.i += 1  # ':'
                self._value(f"{path}.{key}" if path else key)
                self._skip()
                if self.s[self.i] == ",":
                    self.i += 1
                    self._skip()
            self.i += 1
        elif c == "[":
            self.i += 1
            self._skip()
            n = 0
            while self.s[self.i] != "]":
                self._value(f"{path}.{n}")
                n += 1
                self._skip()
                if self.s[self.i] == ",":
                    self.i += 1
                    self._skip()
            self.i += 1
        elif c == '"':
            start = self.i
            self._string()
            self.spans[path] = (start + 1, max(start + 1, self.i - 1)) if self.i - start > 2 else (start, self.i)
        else:
            start = self.i
            while self.i < len(self.s) and self.s[self.i] not in ",}] \t\r\n":
                self.i += 1
            self.spans[path] = (start, self.i)

    def _string(self) -> str:
        start = self.i
        self.i += 1
        while self.s[self.i] != '"':
            self.i += 2 if self.s[self.i] == "\\" else 1
        self.i += 1
        return json.loads(self.s[start:self.i])


def _byte_offsets(text: str) -> list[int]:
    """Char index -> byte offset in UTF-8 (tokens are reported in bytes)."""
    offs, b = [], 0
    for ch in text:
        offs.append(b)
        b += len(ch.encode("utf-8"))
    offs.append(b)
    return offs


def model_probabilities(content: str, logprobs: list[dict]) -> dict[str, float]:
    """Map each leaf path in the generated JSON to the min token probability over its span."""
    if not logprobs:
        return {}
    try:
        spans = _SpanParser(content).parse()
    except (IndexError, ValueError):
        return {}
    tokens, pos = [], 0
    for t in logprobs:
        raw = t.get("bytes")
        n = len(raw) if raw else len((t.get("token") or "").encode("utf-8"))
        tokens.append((pos, pos + n, t["logprob"]))
        pos += n
    offs = _byte_offsets(content)
    result = {}
    for path, (cs, ce) in spans.items():
        bs, be = offs[cs], offs[ce]
        lps = [lp for ts, te, lp in tokens if ts < be and te > bs]
        if lps:
            result[path] = math.exp(min(lps))
    return result


# --- grounding ----------------------------------------------------------------

_NUM_RE = re.compile(r"\d{1,3}(?:[  .]\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?")
_DATE_RE = re.compile(r"\d{1,2}\.\s*\d{1,2}\.\s*\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}")
_CURRENCY_MARKERS = {"CZK": ("czk", "kč", ",-"), "EUR": ("eur", "€"), "USD": ("usd", "$")}


def _numbers(text: str) -> set[Decimal]:
    out = set()
    for m in _NUM_RE.findall(text):
        s = m.replace(" ", "").replace(" ", "")
        if "," in s:
            s = s.replace(".", "").replace(",", ".")
        elif s.count(".") > 1 or re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
            s = s.replace(".", "")
        try:
            out.add(Decimal(s).normalize())
        except InvalidOperation:
            continue
    return out


def _compact(text: str) -> str:
    return re.sub(r"[\s\-–—_|]+", "", text).lower()


class _Source:
    def __init__(self, text: str):
        # Docling's Markdown escapes table-breaking characters as HTML entities ("|" -> "&#124;").
        text = html.unescape(text)
        self.text = text.lower()
        self.compact = _compact(text)
        self.numbers = _numbers(text)
        self.dates = {d for d in (parse_date(m) for m in _DATE_RE.findall(text)) if d}

    def contains(self, field: str, value: Any) -> bool:
        if isinstance(value, Decimal):
            return value.normalize() in self.numbers
        if isinstance(value, date):
            return value in self.dates
        s = str(value)
        if field.endswith("currency"):
            return any(m in self.text for m in _CURRENCY_MARKERS.get(s, (s.lower(),)))
        return _compact(s) in self.compact


def _leaf_values(inv: Invoice) -> dict[str, Any]:
    out = {k: getattr(inv, k) for k in Invoice.model_fields if k != "line_items"}
    for i, li in enumerate(inv.line_items):
        for k in ITEM_FIELDS:
            out[f"line_items.{i}.{k}"] = getattr(li, k)
    return out


def build_report(
    invoice: Invoice, source_text: str, model_probs: dict[str, float], ocr: OcrQuality | None = None,
) -> ConfidenceReport:
    src = _Source(source_text)
    fields: dict[str, FieldConfidence] = {}
    for path, value in _leaf_values(invoice).items():
        if value is None or value == "":
            # A confident "null" is not a confident value; missing data is reported by validation.
            continue
        prob = model_probs.get(path)
        grounded = src.contains(path, value)
        score = prob if prob is not None else 1.0  # no logprobs (some reasoning models): grounding only
        if grounded is False:
            score *= UNGROUNDED_PENALTY
        fields[path] = FieldConfidence(score=round(score, 4), model_prob=prob, grounded=grounded)
    scores = [f.score for f in fields.values()]
    overall = round(sum(scores) / len(scores), 4) if scores else None
    return ConfidenceReport(overall=overall, fields=fields, ocr=ocr)


def ocr_quality(docling_confidence) -> OcrQuality | None:
    if docling_confidence is None:
        return None

    def num(v):
        return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(float(v), 4)

    grade = getattr(docling_confidence, "mean_grade", None)
    return OcrQuality(
        grade=getattr(grade, "value", None) or (str(grade) if grade else None),
        mean_score=num(getattr(docling_confidence, "mean_score", None)),
        ocr_score=num(getattr(docling_confidence, "ocr_score", None)),
    )
