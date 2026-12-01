"""Custom fields defined on the settings page: typed values, read by the AI and found locally from their labels."""
from __future__ import annotations

import re
from typing import Any

from app import tuning
from app.pipeline.normalize import parse_amount, parse_date

JSON_TYPE = {"text": "string", "number": "number", "date": "string", "yesno": "boolean"}
YES = re.compile(r"^\s*(yes|y|true|x|✓|✔|checked|included)\b", re.I)
NO = re.compile(r"^\s*(no|n|false|none|not\s+included)\b", re.I)


NUMBER_TOKEN = re.compile(r"(?<![\d/.\-])(\$\s?)?\(?(-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?)\)?(?![\d/]|\.\d)")
OCR_SPLIT_DOLLARS = re.compile(r"^\s*\$\s?(\d{1,2} \d{1,3}(?:,\d{3})*\.\d{2})\b")


def first_number(text: str) -> float | None:
    """The value's number: the first dollar amount if there is one, else the first number. Dates ("04/31/2026")
    and numbers glued to letters are skipped, and two numbers are never read as one."""
    m = OCR_SPLIT_DOLLARS.search(text)  # "$ 7 7,864.88": OCR put a space inside the amount
    if m:
        return parse_amount(m.group(1).replace(" ", ""))
    found = []
    for m in NUMBER_TOKEN.finditer(text):
        before, after = text[max(0, m.start() - 1):m.start()], text[m.end():m.end() + 1]
        if (before.isalpha() and not m.group(1)) or after.isalpha() and after.lower() not in "k":
            continue
        found.append((bool(m.group(1)), parse_amount(m.group(0).replace("(", "-").replace(")", ""))))
    found = [f for f in found if f[1] is not None]
    if not found:
        return None
    return next((v for dollar, v in found if dollar), found[0][1])


def coerce(value: Any, typ: str, dayfirst: bool = False) -> Any:
    """A value as its field type, or None when it can't be read as one."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if typ == "number":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return first_number(str(value))
    if typ == "date":
        return parse_date(str(value), dayfirst=dayfirst) or parse_date(str(value), dayfirst=not dayfirst)
    if typ == "yesno":
        if isinstance(value, bool):
            return value
        return True if YES.match(str(value)) else False if NO.match(str(value)) else None
    return str(value).strip()[:500] or None


def coerce_all(raw: dict | None, level: str, dayfirst: bool = False) -> dict:
    raw = raw or {}
    out = {}
    for f in tuning.custom_fields(level):
        v = coerce(raw.get(f["key"]), f["type"], dayfirst)
        if v is not None:
            out[f["key"]] = v
    return out


def _value_after(label: str, text: str) -> tuple[str, bool] | None:
    """The text after a label on its line ("PO Ref: 4471   Date ..." -> "4471"), or on the next line; and whether it
    came from the next line. A label never spans lines (a two-line column heading isn't a label)."""
    for m in re.finditer(r"(?:^|(?<=[\s|]))(?P<label>" + label + r")[^\S\n]*[:#\-]?[ \t]*(.*)$", text, re.I | re.M):
        if "\n" in m.group("label"):
            continue
        rest = re.split(r"\s{3,}|\s\|\s|\t", m.group(m.lastindex).strip())[0].strip(" :-")
        if rest:
            return rest, False
        nxt = text[m.end():].lstrip("\n").split("\n", 1)[0].strip()
        if nxt:
            return re.split(r"\s{3,}|\s\|\s|\t", nxt)[0].strip(), True
    return None


LIST_NUMBER = re.compile(r"^\s*\d{1,2}[.)]\s+[A-Za-z]")  # "1. CASH PRICE": a numbered line, not a value


def _number_text(raw: str, next_line: bool) -> bool:
    """Can this text hold a number field's value? It must start with the amount, and a value on the next line must
    be that amount alone (a table row under a heading has several numbers)."""
    if not re.match(r"^\s*[\$(\-]?\s*\d", raw) or LIST_NUMBER.match(raw):
        return False
    return not next_line or len(NUMBER_TOKEN.findall(raw)) == 1


NOT_A_NAME = re.compile(r"(?i)\b(summary|total|date|quote|customer|price|phone|email|address|signature|invoice|"
                        r"page|number|terms?|transaction|description|qty|amount|subtotal|tax|not|the|and|to|of|is|are|will|elect|i)\b")


COMPANY = re.compile(r"(?i)\b(llc|inc|corp|co|ltd|equipment|tractors?|kubota|company|implement|farm|sales)\b")


def _an_id(v) -> bool:
    """An account / certificate number: short, one token or two, with at least one digit."""
    return isinstance(v, str) and re.search(r"\d", v) is not None and len(v) <= 25 and len(v.split()) <= 2


SANE = {  # built-in fields whose values have a known shape: anything else after the label is not the value
    "year": lambda v: isinstance(v, float) and 1950 <= v <= 2040 and v == int(v),
    "hours": lambda v: isinstance(v, float) and 0 <= v < 100000,
    "condition": lambda v: isinstance(v, str) and re.match(r"(?i)^(new|used|demo|rental|pre-?owned)\b", v) is not None,
    "finance_apr": lambda v: isinstance(v, float) and 0 <= v <= 30,
    "finance_term_months": lambda v: isinstance(v, float) and 1 <= v <= 120 and v == int(v),
    "salesperson": lambda v: isinstance(v, str) and re.search(r"[A-Za-z]{2}", v) is not None and not re.search(r"\d{3}", v)
    and not NOT_A_NAME.search(v) and not COMPANY.search(v) and len(v) <= 40 and re.match(r"[A-Za-z]", v) is not None
    and len(v.split()) <= 4,
    "customer_number": lambda v: _an_id(v),
    "tax_exempt_cert": lambda v: _an_id(v),
    "doc_fee": lambda v: isinstance(v, float) and 0 <= v < 20000,
    "payoff_amount": lambda v: isinstance(v, float) and 0 <= v < 1_000_000,
    "amount_due": lambda v: isinstance(v, float) and -1_000_000 < v < 5_000_000,
    "total_cash_price": lambda v: isinstance(v, float) and 0 < v < 5_000_000,
    "amount_financed": lambda v: isinstance(v, float) and 0 < v < 5_000_000,
    "monthly_payment": lambda v: isinstance(v, float) and 0 < v < 100_000,
}


def _fill_from_labels(fields: list[dict], values: dict, text: str, dayfirst: bool) -> None:
    for f in fields:
        if values.get(f["key"]) is not None or not f.get("labels"):
            continue
        ok = SANE.get(f["key"], lambda v: True)
        for label in f["labels"]:
            try:
                found = _value_after(label, text or "")
            except re.error:
                continue
            if not found:
                continue
            raw, next_line = found
            if f["type"] == "number" and not _number_text(raw, next_line):
                continue
            v = coerce(raw, f["type"], dayfirst)
            if f["type"] == "text" and isinstance(v, str):
                v = v.strip(" ,;:.-") or None
                if v is None or not re.match(r"[A-Za-z0-9]", v):
                    continue
            if f["key"] == "condition" and isinstance(v, str):
                v = v.split()[0].capitalize()
            if v is not None and ok(v):
                values[f["key"]] = v
                break


def fill(doc, text: str, dayfirst: bool = False) -> None:
    """Fill custom fields that are still empty from their labels in the document text. Machine-level ones only
    when the quote has a single machine (otherwise a label can't be tied to one machine)."""
    _fill_from_labels(tuning.custom_fields("quote"), doc.custom_fields, text, dayfirst)
    if len(doc.line_items) == 1:
        _fill_from_labels(tuning.custom_fields("line"), doc.line_items[0].custom_fields, text, dayfirst)
