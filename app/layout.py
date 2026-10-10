"""Where on the page each recognized value sits.

Docling's text cells are reduced to words (boxes in page points, top-left
origin) grouped into phrases: consecutive words on one visual row without a
column-sized gap. From the phrases we derive the values a reviewer can click
(dates, amounts, codes, currencies, text) and locate the box each extracted
field was most likely read from. The LLM reads Markdown, so the source is
recovered afterwards by matching normalized values; labels next to a value
("Datum vystavení" vs. "DUZP") decide between values that occur more than once.
"""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable

from pydantic import BaseModel

from .confidence import _DATE_RE, _MONTHS, _NAMED_DATE_RES, _compact, _readings
from .schema import _CURRENCY_ALIASES, Invoice, account_key, parse_date, to_decimal
from .validation import ISO_CURRENCIES, iban_checksum_ok

Box = tuple[float, float, float, float]  # l, t, r, b in page points, top-left origin

PHRASE_GAP = 1.0  # a horizontal gap wider than this many line heights splits phrases (table columns)
HEIGHT_TOL = 4.0  # points a wrapped name line may start left of the line it continues


class Word(BaseModel):
    t: str
    b: Box


class Line(BaseModel):
    """A phrase: consecutive words on one visual row."""

    page: int
    row: int  # visual row in reading order, shared by the phrases on it
    words: list[Word]


class PageInfo(BaseModel):
    page: int  # Docling page_no, 1-based
    width: float
    height: float


class Layout(BaseModel):
    pages: list[PageInfo]
    lines: list[Line]


# --- words -> phrases ---------------------------------------------------------

def split_words(text: str, box: Box) -> list[tuple[str, Box]]:
    """Words of a cell without word boxes (OCR), boxes interpolated by character count."""
    l, t, r, b = box
    n = len(text) or 1
    return [
        (m.group(), (l + (r - l) * m.start() / n, t, l + (r - l) * m.end() / n, b))
        for m in re.finditer(r"\S+", text)
    ]


def _rows(words: list[Word]) -> list[list[Word]]:
    rows: list[list[Word]] = []
    centre = height = 0.0
    for w in sorted(words, key=lambda w: w.b[1] + w.b[3]):
        cy, h = (w.b[1] + w.b[3]) / 2, w.b[3] - w.b[1]
        if rows and abs(cy - centre) <= max(height, h) / 2:
            rows[-1].append(w)
        else:
            rows.append([w])
            centre, height = cy, h
    return [sorted(r, key=lambda w: w.b[0]) for r in rows]


def _phrases(words: list[Word]) -> list[list[Word]]:
    out = [[words[0]]]
    for prev, w in zip(words, words[1:]):
        h = (prev.b[3] - prev.b[1] + w.b[3] - w.b[1]) / 2
        if w.b[0] - prev.b[2] > PHRASE_GAP * h:
            out.append([w])
        else:
            out[-1].append(w)
    return out


def build_layout(pages: Iterable[tuple[int, float, float, list[tuple[str, Box]]]]) -> Layout:
    """pages: (page_no, width, height, words) with word boxes in page points, top-left origin."""
    infos, lines, row = [], [], 0
    for page_no, width, height, tokens in pages:
        infos.append(PageInfo(page=page_no, width=round(width, 2), height=round(height, 2)))
        words = [
            Word(t=t.strip(), b=tuple(round(v, 2) for v in b))
            for t, b in tokens if t.strip() and b[2] > b[0] and b[3] > b[1]
        ]
        for row_words in _rows(words):
            lines += [Line(page=page_no, row=row, words=p) for p in _phrases(row_words)]
            row += 1
    return Layout(pages=infos, lines=lines)


# --- candidate values -----------------------------------------------------------

@dataclass
class Candidate:
    id: int  # index in the candidate list
    page: int
    row: int
    line: int  # index into Layout.lines
    start: int  # character span within the line text
    end: int
    box: Box
    text: str
    date: str | None = None  # ISO
    amounts: list[str] = field(default_factory=list)  # readings formatted like Invoice JSON, preferred first
    percent: bool = False
    code: str | None = None
    currency: str | None = None
    account: str | None = None  # Czech "[předčíslí-]číslo/kód banky", spaces removed
    iban: str | None = None
    phrase: bool = False  # the whole phrase, offered for text fields (item names)


# Day-month-year whose dots OCR lost ("3 3 2025", "17. 3 2025"); validated as a real date.
_LOOSE_DATE_RE = re.compile(r"(?<![\d.,])(\d{1,2})[.\s]\s*(\d{1,2})[.\s]\s*(\d{4})(?![\d,]|\.\d)")
_NAMED_RES = tuple(re.compile(rx.pattern, re.IGNORECASE) for rx in _NAMED_DATE_RES)
# "35 090,00" (space-grouped thousands), "12,750.00", "2,5", "1'500"; never digits inside codes.
_AMOUNT_RE = re.compile(
    r"(?<![\w.,/-])(?:\d{1,3}(?:[  ]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,']\d+)*)(?![\w/-]|[.,]\d)"
)
# IČO, DIČ, invoice numbers: alphanumeric tokens containing a digit.
_CODE_RE = re.compile(r"(?<![\w/.,-])(?=[\w/-]*\d)[A-Za-z0-9][\w/-]*[A-Za-z0-9](?![\w/-]|[.,]\w)")
_CURRENCY_RE = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(sorted(ISO_CURRENCIES)) + r")(?![A-Za-z])|(?<!\w)K[čČc](?!\w)|[€$]"
)
# "19-2000145399/0800", also with spaces around the separators as OCR and some layouts print it.
_ACCOUNT_RE = re.compile(r"(?<![\w/.,-])(?:\d{1,6} ?- ?)?\d{2,10} ?/ ?\d{4}(?![\w/])")
# An IBAN in one piece or in groups of four; the exact end is found by the check digits.
_IBAN_RE = re.compile(r"(?<![A-Z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{1,4}){3,8}")
# Lengths of common countries: with the check digits they keep neighbouring tokens out of the IBAN.
_IBAN_LENGTHS = {"AT": 20, "BE": 16, "CH": 21, "CZ": 24, "DE": 22, "ES": 24, "FR": 27, "GB": 22, "HU": 28,
                 "IT": 27, "NL": 18, "PL": 28, "SK": 24}


def _find_ibans(text: str) -> list[tuple[int, int, str]]:
    found = []
    for m in _IBAN_RE.finditer(text):
        groups = list(re.finditer(r"\S+", m.group()))
        for g in reversed(groups):  # longest valid prefix: a trailing "GIBACZPX" is not part of it
            raw = m.group()[:g.end()]
            iban = raw.replace(" ", "")
            if len(iban) == _IBAN_LENGTHS.get(iban[:2], len(iban)) and 15 <= len(iban) <= 34 \
                    and iban_checksum_ok(iban):
                found.append((m.start(), m.start() + len(raw), iban))
                break
    return found


def _line_text(line: Line) -> tuple[str, list[int]]:
    starts, pos = [], 0
    for w in line.words:
        starts.append(pos)
        pos += len(w.t) + 1
    return " ".join(w.t for w in line.words), starts


def _union(boxes: list[Box]) -> Box:
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _span_box(line: Line, starts: list[int], s: int, e: int) -> Box:
    parts = []
    for w, ws in zip(line.words, starts):
        a, b = max(s, ws), min(e, ws + len(w.t))
        if a < b:  # partially covered words get a box interpolated by character offset
            l, t, r, bt = w.b
            k = (r - l) / len(w.t)
            parts.append((l + k * (a - ws), t, l + k * (b - ws), bt))
    return _union(parts)


def _date(y, m, d) -> date | None:
    try:
        return date(int(y), int(m), int(d))
    except (TypeError, ValueError):
        return None


def _digit_at(text: str, i: int) -> bool:
    return 0 <= i < len(text) and text[i].isdigit()


def _find_dates(text: str) -> list[tuple[int, int, str]]:
    found: list[tuple[int, int, str]] = []

    def add(s: int, e: int, d: date | None) -> None:
        if d and not any(s < fe and fs < e for fs, fe, _ in found):
            found.append((s, e, d.isoformat()))

    for m in _DATE_RE.finditer(text):
        if not _digit_at(text, m.start() - 1) and not _digit_at(text, m.end()):
            add(m.start(), m.end(), parse_date(m.group()))
    for rx in _NAMED_RES:
        for m in rx.finditer(text):
            a, b, year = (g.lower() for g in m.groups())
            month, day = (a, b) if a in _MONTHS else (b, a)
            add(m.start(), m.end(), _date(year, _MONTHS.get(month), day))
    for m in _LOOSE_DATE_RE.finditer(text):
        add(m.start(), m.end(), _date(m[3], m[2], m[1]))
    return found


def _decimal_separator(text: str) -> str:
    comma = len(re.findall(r"\d,\d{2}(?![\d,])", text))
    dot = len(re.findall(r"\d\.\d{2}(?![\d.])", text))
    return "." if dot > comma else ","


def _amount_readings(raw: str, decimal_sep: str) -> list[str]:
    s = re.sub(r"[  ]", "", raw)
    readings = _readings(s)
    if len(readings) == 2 and (("," in s) != (decimal_sep == ",")):
        readings.reverse()  # "1.500" in a decimal-comma document is 1500
    out: list[str] = []
    for r in readings:
        if (d := to_decimal(r)) is not None and (v := format(d, "f")) not in out:
            out.append(v)
    return out


def _currency(raw: str) -> str | None:
    u = raw.upper()
    return u if u in ISO_CURRENCIES else _CURRENCY_ALIASES.get(u)


def _overlaps(span: tuple[int, int], taken: list[tuple[int, int, str]]) -> bool:
    return any(span[0] < e and s < span[1] for s, e, _ in taken)


def candidates(layout: Layout) -> list[Candidate]:
    texts = [_line_text(line) for line in layout.lines]
    decimal_sep = _decimal_separator("\n".join(t for t, _ in texts))
    out: list[Candidate] = []
    for li, (line, (text, starts)) in enumerate(zip(layout.lines, texts)):
        dates = _find_dates(text)  # dates claim their digits before amounts and codes can
        spans: dict[tuple[int, int], dict] = {(s, e): {"date": iso} for s, e, iso in dates}
        for m in _AMOUNT_RE.finditer(text):
            if m.group()[:2].isdigit() and m.group()[0] == "0":
                continue  # "00" of a postcode, "0042": parts of codes, not amounts
            if not _overlaps(m.span(), dates) and (readings := _amount_readings(m.group(), decimal_sep)):
                spans.setdefault(m.span(), {}).update(
                    amounts=readings, percent=bool(re.match(r"\s?%", text[m.end():]))
                )
        for m in _CODE_RE.finditer(text):
            if len(m.group()) >= 4 and not _overlaps(m.span(), dates):
                spans.setdefault(m.span(), {})["code"] = m.group()
        for m in _CURRENCY_RE.finditer(text):
            if cur := _currency(m.group()):
                spans.setdefault(m.span(), {})["currency"] = cur
        for m in _ACCOUNT_RE.finditer(text):
            if not _overlaps(m.span(), dates):
                spans.setdefault(m.span(), {})["account"] = m.group().replace(" ", "")
        for s, e, iban in _find_ibans(text):
            spans.setdefault((s, e), {})["iban"] = iban
        for (s, e), values in sorted(spans.items()):
            out.append(Candidate(
                id=len(out), page=line.page, row=line.row, line=li, start=s, end=e,
                box=_span_box(line, starts, s, e), text=text[s:e], **values,
            ))
        if re.search(r"[^\W\d_]{2}", text):  # phrases with words, e.g. item names
            out.append(Candidate(
                id=len(out), page=line.page, row=line.row, line=li, start=0, end=len(text),
                box=_union([w.b for w in line.words]), text=text, phrase=True,
            ))
    return out


# --- labels ---------------------------------------------------------------------

# Per candidate kind, in priority order; a span matched by one rule can't match a later one,
# so "Základ DPH" is a single base label and "Celkem bez DPH" ends on base.
_LABEL_RULES = {
    "date": (
        ("due", r"splatn|\bdue\b|payable"),
        ("duzp", r"zdanit|duzp|uskutec|plneni|supply|tax point|delivery|dodani"),
        ("issue", r"vystav|\bissued?\b|invoice date|date of issue|datum faktury"),
    ),
    "code": (
        ("other", r"uc(?:et|tu)|iban|swift|\bbic\b|\btel|objedn|\border\b|zakaz"),
        ("vs", r"variab|\bv\.? ?s\b|specif|konst"),
        ("dic", r"\bdic\b|vat ?(?:id|no|reg)|tax id"),
        ("ico", r"\bico?\b|reg(?:istration)? ?no|company id"),
        ("inv", r"faktur|doklad|invoice|cislo"),
    ),
    "account": (("acc", r"uc(?:et|tu)|iban|bank|konto|account|acct"),),
    "amount": (
        ("vat", r"dph celkem|celkem dph|total (?:vat|tax)|(?:vat|tax) total"),
        ("base", r"zaklad(?: dph)?|bez dph|subtotal|\bnet\b|without (?:vat|tax)"),
        ("total", r"uhrad|s dph|vc\.? ?dph|celkem|total|amount due|balance|to pay|zaplat"),
        ("vat", r"\bdph\b|\bvat\b|\btax\b|\bdan\b"),
    ),
}
_RULES = {kind: tuple((g, re.compile(rx)) for g, rx in rules) for kind, rules in _LABEL_RULES.items()}
_RULES["percent"] = _RULES["amount"]


def _fold(s: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(ch))


def _label(text: str, kind: str) -> str | None:
    """The label closest to the value: the rightmost rule match in the text before it."""
    s, best = _fold(text), None
    for group, rx in _RULES[kind]:
        for m in rx.finditer(s):
            if best is None or m.end() > best[0]:
                best = (m.end(), group)
        s = rx.sub(lambda m: " " * len(m.group()), s)
    return best[1] if best else None


def _label_kind(c: Candidate, kind: str) -> str:
    # Percentages ("DPH 21 %") read as part of a label, so they don't cut amounts off theirs.
    return ("percent" if c.percent else "amount") if kind == "amount" else kind


def _has(c: Candidate, kind: str) -> bool:
    if kind == "date":
        return c.date is not None
    if kind == "code":
        return c.code is not None
    if kind == "account":
        return c.account is not None or c.iban is not None
    return bool(c.amounts) and c.percent == (kind == "percent")


def _labels(cands: list[Candidate], layout: Layout) -> dict[tuple[int, str], str]:
    """Label of each value: from the text between it and the previous value of its kind on the
    row, else from the phrase right above it (table headers label only the first row)."""
    texts = [_line_text(line)[0] for line in layout.lines]
    boxes = [_union([w.b for w in line.words]) for line in layout.lines]
    row_lines: dict[int, list[int]] = defaultdict(list)
    for li, line in enumerate(layout.lines):
        row_lines[line.row].append(li)
    by_row: dict[int, list[Candidate]] = defaultdict(list)
    for c in cands:
        if not c.phrase:
            by_row[c.row].append(c)

    def above(c: Candidate, kind: str) -> str | None:
        lis = [li for li in row_lines.get(c.row - 1, ()) if layout.lines[li].page == c.page]
        if not lis or c.box[1] - max(boxes[li][3] for li in lis) > 1.5 * (c.box[3] - c.box[1]):
            return None
        overlap = {li: min(boxes[li][2], c.box[2]) - max(boxes[li][0], c.box[0]) for li in lis}
        best = max(lis, key=overlap.__getitem__)
        return _label(texts[best], kind) if overlap[best] > 0 else None

    labels = {}
    for row, cs in by_row.items():
        for kind in ("date", "amount", "percent", "code", "account"):
            prev = None
            for c in sorted((c for c in cs if _has(c, kind)), key=lambda c: c.box[0]):
                lo = prev.box[2] if prev else float("-inf")
                parts = [
                    texts[li] for li in row_lines[row]
                    if li != c.line and boxes[li][0] >= lo - 0.5 and boxes[li][2] <= c.box[0] + 0.5
                ]
                parts.append(texts[c.line][prev.end if prev and prev.line == c.line else 0:c.start])
                if lab := _label(" ".join(parts), kind) or above(c, kind):
                    labels[(c.id, kind)] = lab
                prev = c
    return labels


# --- fields -> boxes ------------------------------------------------------------

_KINDS = {"supplier_ico": "code", "supplier_dic": "code", "buyer_ico": "code", "buyer_dic": "code",
          "invoice_number": "code", "variable_symbol": "code", "supplier_bank_account": "account",
          "supplier_iban": "account", "issue_date": "date", "taxable_supply_date": "date",
          "due_date": "date"}  # the other scalars are amounts
_SPEC = {  # field: (wanted label, avoided labels, +1 = first occurrence / -1 = last)
    "supplier_ico": ("ico", {"dic", "vs", "inv", "other"}, 1),
    "supplier_dic": ("dic", {"ico", "other"}, 1),
    "buyer_ico": ("ico", {"dic", "vs", "inv", "other"}, 1),
    "buyer_dic": ("dic", {"ico", "other"}, 1),
    "invoice_number": ("inv", {"vs", "ico", "dic", "other"}, 1),
    "variable_symbol": ("vs", {"inv", "ico", "dic", "other"}, 1),
    "supplier_bank_account": ("acc", set(), 1),
    "supplier_iban": ("acc", set(), 1),
    "issue_date": ("issue", {"duzp", "due"}, 1),
    "taxable_supply_date": ("duzp", {"issue", "due"}, 1),
    "due_date": ("due", {"issue", "duzp"}, -1),
    "subtotal": ("base", {"vat", "total"}, -1),
    "vat_rate": ("vat", set(), 1),
    "vat_amount": ("vat", {"base", "total"}, -1),
    "total_amount": ("total", {"base", "vat"}, -1),
}
_ITEM_AMOUNTS = ("total", "quantity", "unit_price", "vat_rate")  # total claims the rightmost box first


def _fmt(v) -> str:
    return format(to_decimal(v), "f")


def _matches(f: str, v, c: Candidate) -> bool:
    kind = _KINDS.get(f, "amount")
    if kind == "date":
        return c.date == v.isoformat()
    if f.endswith("_ico"):
        return c.code == v
    if f.endswith("_dic"):
        return c.code is not None and c.code.upper() == v
    if kind == "code":  # invoice number, variable symbol
        return c.code is not None and _compact(c.code) == _compact(v)
    if f == "supplier_iban":
        return c.iban == v
    if kind == "account":
        return c.account is not None and account_key(c.account) == account_key(v)
    return _fmt(v) in c.amounts


def _name_key(text: str) -> str:
    """Compacted text for comparing names; separators like "s.r.o.," end a word, not the name."""
    return re.sub(r"[,;:]+", "", _compact(text))


def _name_span(whole: str, line: Line) -> tuple[int, int, int] | None:
    """The longest run of the line's words that reads as part of the compacted item name:
    (first word, last word, matched length). Skips row numbers and codes in front of the name."""
    words = [_name_key(w.t) for w in line.words]
    best = None
    for i in range(len(words)):
        run = ""
        for j in range(i, len(words)):
            run += words[j]
            if run not in whole:
                break
            if best is None or len(run) > best[2]:
                best = (i, j, len(run))
    return best if best and best[2] >= min(6, len(whole)) and len(whole) >= 3 else None


def _name_block(
    name: str, layout: Layout, rows: dict[int, list[int]], li: int, span: tuple[int, int, int],
    cands: list[Candidate], claimed: set[int], priced: set[int],
) -> Candidate:
    """The name's box: the matched words plus the lines it wraps to (rows right above or below,
    starting within its column, wholly part of the name, with no amounts beside them: that is
    the next item, possibly with the same name). Claims those rows."""
    whole, main = _name_key(name), layout.lines[li]
    left, right = main.words[0].b[0], main.words[-1].b[2]
    parts = [(main.row, li, span[0], span[1])]
    for step in (-1, 1):
        r = main.row + step
        while r not in claimed:
            nxt = [k for k in rows.get(r, ()) if (line := layout.lines[k]).page == main.page
                   and left - HEIGHT_TOL <= line.words[0].b[0] < right
                   and len(t := _name_key(_line_text(line)[0])) >= 2 and t in whole
                   and not any(o != k and o in priced for o in rows[r])]
            if not nxt:
                break
            parts.append((r, nxt[0], 0, len(layout.lines[nxt[0]].words) - 1))
            claimed.add(r)
            r += step
    if len(parts) == 1 and span[:2] == (0, len(main.words) - 1):
        return next(c for c in cands if c.phrase and c.line == li)  # the whole phrase already is one
    parts.sort()
    words = [layout.lines[k].words[a:b + 1] for _, k, a, b in parts]
    text, starts = _line_text(main)
    c = Candidate(
        id=len(cands), page=main.page, row=main.row, line=li, start=starts[span[0]],
        end=starts[span[1]] + len(main.words[span[1]].t), box=_union([w.b for ws in words for w in ws]),
        text=" ".join(w.t for ws in words for w in ws), phrase=True,
    )
    cands.append(c)
    return c


def _pick(f: str, matches: list[Candidate], used: set[int], labels: dict[tuple[int, str], str]) -> Candidate:
    want, avoid, pos = _SPEC[f]
    kind = _KINDS.get(f, "amount")

    def key(c: Candidate):
        lab = labels.get((c.id, _label_kind(c, kind)))
        return (c.id in used, lab != want, lab in avoid, f == "vat_rate" and not c.percent, pos * c.id)

    return min(matches, key=key)


def _locate_items(
    invoice: Invoice, layout: Layout, cands: list[Candidate], used: set[int], out: dict[str, int],
) -> set[int]:
    """Items go first: each claims the row that best matches its name and amounts, then the
    row's boxes column by column (the same amount often repeats within the table)."""
    rows: dict[int, list[Candidate]] = defaultdict(list)
    for c in cands:
        rows[c.row].append(c)
    row_lines: dict[int, list[int]] = defaultdict(list)
    for li, line in enumerate(layout.lines):
        row_lines[line.row].append(li)

    def name_in(name: str, rs: Iterable[int], page: int | None = None) -> tuple[int, tuple] | None:
        hits = [(li, h) for r in rs for li in row_lines.get(r, ())
                if (page is None or layout.lines[li].page == page) and (h := _name_span(name, layout.lines[li]))]
        return max(hits, key=lambda x: x[1][2], default=None)

    priced = {c.line for c in cands if c.amounts}
    claimed, prev = set(), -1
    for i, item in enumerate(invoice.line_items):
        amounts = [(k, _fmt(v)) for k in _ITEM_AMOUNTS if (v := getattr(item, k)) is not None]
        whole = _name_key(item.name)
        best = None
        for r, cs in rows.items():
            if r in claimed:
                continue
            name = name_in(whole, [r])
            hits = sum(any(v in c.amounts and c.id not in used for c in cs) for _, v in amounts)
            score = 3 * (name is not None) + hits
            if score >= 2 and (best is None or (-score, r <= prev, r) < best[0]):
                best = ((-score, r <= prev, r), r, name)
        if best is None:
            continue
        _, r, name = best
        claimed.add(r)
        prev = r
        for k, v in amounts:
            cs = [c for c in rows[r] if v in c.amounts and c.id not in used and not (name and c.line == name[0])]
            if cs:
                side = -1 if k == "total" else 1
                c = min(cs, key=lambda c: (k == "vat_rate" and not c.percent, side * c.box[0]))
                used.add(c.id)
                out[f"line_items.{i}.{k}"] = c.id
        if name is None:  # offset names: look a row or two around
            page = rows[r][0].page
            name = next((h for d in (1, -1, 2, -2) if (h := name_in(whole, [r + d], page))), None)
        if name:
            out[f"line_items.{i}.name"] = _name_block(item.name, layout, row_lines, *name, cands, claimed, priced).id
    return claimed


def _locate_breakdown(invoice: Invoice, cands: list[Candidate], used: set[int], out: dict[str, int],
                      claimed: set[int]) -> None:
    """Each VAT recap row claims the visual row matching most of its rate, base and VAT (the rate
    as a percentage scores higher), then the boxes left to right: base before VAT."""
    rows: dict[int, list[Candidate]] = defaultdict(list)
    for c in cands:
        if not c.phrase and c.amounts:
            rows[c.row].append(c)
    for i, line in enumerate(invoice.vat_breakdown):
        wanted = [(k, _fmt(v)) for k in ("rate", "base", "vat") if (v := getattr(line, k)) is not None]
        best = None
        for r, cs in rows.items():
            if r in claimed:
                continue
            free = [c for c in cs if c.id not in used]
            hits = sum(any(v in c.amounts for c in free) for _, v in wanted)
            percent = any(k == "rate" and c.percent and v in c.amounts for k, v in wanted for c in free)
            score = 2 * hits + percent
            if hits >= min(2, len(wanted)) and (best is None or score > best[0]):
                best = (score, r)
        if best is None:
            continue
        r = best[1]
        claimed.add(r)
        for k, v in wanted:
            cs = [c for c in rows[r] if v in c.amounts and c.id not in used]
            if cs:
                c = min(cs, key=lambda c: (k == "rate" and not c.percent, c.box[0]))
                used.add(c.id)
                out[f"vat_breakdown.{i}.{k}"] = c.id


def _locate_names(invoice: Invoice, layout: Layout, cands: list[Candidate], out: dict[str, int],
                  claimed: set[int]) -> None:
    """Party names: the line holding the longest run of the name (the first such line, the
    letterhead); the buyer skips the supplier's line. Wrapped lines join the box."""
    row_lines: dict[int, list[int]] = defaultdict(list)
    for li, line in enumerate(layout.lines):
        row_lines[line.row].append(li)
    priced = {c.line for c in cands if c.amounts}
    taken: set[int] = set()
    for f in ("supplier_name", "buyer_name"):
        name = getattr(invoice, f)
        if not name:
            continue
        whole = _name_key(name)
        hits = [(li, h) for li, line in enumerate(layout.lines) if li not in taken and (h := _name_span(whole, line))]
        if not hits:
            continue
        li, span = max(hits, key=lambda x: (x[1][2], -x[0]))
        taken.add(li)
        out[f] = _name_block(name, layout, row_lines, li, span, cands, set(claimed), priced).id


def locate_fields(invoice: Invoice, layout: Layout, cands: list[Candidate]) -> dict[str, int]:
    """Field path -> id of the candidate box its value was most likely read from.
    Wrapped item names get a new candidate spanning their lines, appended to `cands`."""
    labels = _labels(cands, layout)
    used: set[int] = set()  # a preference, not a ban: subtotal and total may share one box
    out: dict[str, int] = {}
    claimed = _locate_items(invoice, layout, cands, used, out)
    _locate_breakdown(invoice, cands, used, out, claimed)
    _locate_names(invoice, layout, cands, out, claimed)
    values = [c for c in cands if not c.phrase]
    for f in _SPEC:  # form order
        v = getattr(invoice, f)
        if matches := [c for c in values if v is not None and _matches(f, v, c)]:
            c = _pick(f, matches, used, labels)
            used.add(c.id)
            out[f] = c.id
    markers = [c for c in values if invoice.currency and c.currency == invoice.currency]
    if markers:
        total = cands[out["total_amount"]] if "total_amount" in out else None
        same_row = [c for c in markers if total and c.row == total.row]
        if same_row:  # "35 090,00 Kč" — the marker next to the total
            c = min(same_row, key=lambda c: max(c.box[0] - total.box[2], total.box[0] - c.box[2], 0))
        else:
            c = markers[0]
        out["currency"] = c.id
    return out


def payload(layout: Layout, invoice: Invoice | None) -> dict:
    """What the review UI needs: page sizes, clickable values (boxes normalized to 0..1) and
    the box each field of `invoice` points to."""
    cands = candidates(layout)
    sizes = {p.page: (p.width, p.height) for p in layout.pages}

    def public(c: Candidate) -> dict:
        w, h = sizes[c.page]
        l, t, r, b = c.box
        if c.phrase:
            values = {"text": c.text}
        else:
            values = {k: v for k, v in (("date", c.date), ("amount", c.amounts[0] if c.amounts else None),
                                        ("code", c.code), ("currency", c.currency), ("account", c.account),
                                        ("iban", c.iban)) if v is not None}
        out = {"id": c.id, "page": c.page, "text": c.text, "values": values,
               "bbox": [round(l / w, 5), round(t / h, 5), round(r / w, 5), round(b / h, 5)]}
        if c.percent:
            out["percent"] = True
        return out

    sources = locate_fields(invoice, layout, cands) if invoice else {}  # may add name boxes
    return {
        "pages": [p.model_dump() for p in layout.pages],
        "candidates": [public(c) for c in cands],
        "sources": sources,
    }
