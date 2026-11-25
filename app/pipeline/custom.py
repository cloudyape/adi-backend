"""Custom fields defined on the settings page: typed values, read by the AI and found locally from their labels."""
from __future__ import annotations

import re
from typing import Any

from app import tuning
from app.pipeline.normalize import parse_amount, parse_date

JSON_TYPE = {"text": "string", "number": "number", "date": "string", "yesno": "boolean"}
YES = re.compile(r"^\s*(yes|y|true|x|✓|✔|checked|included)\b", re.I)
NO = re.compile(r"^\s*(no|n|false|none|not\s+included)\b", re.I)


def coerce(value: Any, typ: str, dayfirst: bool = False) -> Any:
    """A value as its field type, or None when it can't be read as one."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if typ == "number":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return parse_amount(str(value))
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


def _value_after(label: str, text: str) -> str | None:
    """The text after a label on its line ("PO Ref: 4471   Date ..." -> "4471"), or on the next line."""
    for m in re.finditer(r"(?:^|(?<=[\s|]))(?:" + label + r")\s*[:#\-]?[ \t]*(.*)$", text, re.I | re.M):
        rest = re.split(r"\s{3,}|\s\|\s|\t", m.group(1).strip())[0].strip(" :-")
        if rest:
            return rest
        nxt = text[m.end():].lstrip("\n").split("\n", 1)[0].strip()
        if nxt:
            return re.split(r"\s{3,}|\s\|\s|\t", nxt)[0].strip()
    return None


def fill(doc, text: str, dayfirst: bool = False) -> None:
    """Fill quote-level custom fields that are still empty from their labels in the document text."""
    for f in tuning.custom_fields("quote"):
        if doc.custom_fields.get(f["key"]) is not None or not f.get("labels"):
            continue
        for label in f["labels"]:
            try:
                raw = _value_after(label, text or "")
            except re.error:
                continue
            v = coerce(raw, f["type"], dayfirst)
            if v is not None:
                doc.custom_fields[f["key"]] = v
                break
