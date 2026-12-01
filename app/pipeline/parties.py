"""Keep the Bill To party on the buyer side.

The issuer of a document is the vendor; whoever sits under "Bill To" / "Sold To" / "Invoice To" is the buyer,
even when that is a dealership (a freight carrier's invoice billed to a Kubota dealer). Extractors that know
the dealer list are tempted to put the dealer in the vendor slot, so this runs after every engine.
"""
from __future__ import annotations

import re

from app.pipeline.dealers import _squash
from app.schemas import ExtractedDocument, Party

# A label, not prose: at the start of a line or a column ("  Sold To"), or followed by a colon. "GOODS SOLD TO
# CUSTOMER BY ..." in the terms is a sentence.
BILL_TO = re.compile(r"(?:(?:^|\s{2,}|\|)\s*\b(?:bill(?:ed)?\s*to|sold\s*to|invoice\s*to)\b\s*:?"
                     r"|\b(?:bill(?:ed)?\s*to|sold\s*to|invoice\s*to)\s*:)", re.I)


def _blocks(text: str) -> list[str]:
    """The text under each Bill To label: the rest of its line plus the next three lines."""
    lines = (text or "").splitlines()
    out = []
    for i, line in enumerate(lines):
        if m := BILL_TO.search(line):
            out.append(_squash(" ".join([line[m.end():], *lines[i + 1:i + 4]])))
    return out


def _under(name: str | None, blocks: list[str]) -> bool:
    key = _squash(name)[:12]
    return len(key) >= 6 and any(key in b for b in blocks)


def fix_bill_to(doc: ExtractedDocument, text: str) -> str | None:
    """Swap vendor and buyer when the vendor is the Bill To party. Returns a note, or None."""
    blocks = _blocks(text)
    if not blocks or not _under(doc.vendor.name, blocks) or _under(doc.buyer.name, blocks):
        return None
    before = doc.vendor.name
    if doc.buyer.name:
        doc.vendor, doc.buyer = doc.buyer, doc.vendor
    else:  # we only know who was billed; leave the issuer empty for review rather than wrong
        doc.vendor, doc.buyer = Party(), doc.vendor
    doc.buyer.state = None
    return f"'{before}' is printed under Bill To, so it is the buyer" + (
        f"; vendor is '{doc.vendor.name}'" if doc.vendor.name else "; vendor not found")


SERIAL_NO = re.compile(r"(?:\bS\s*/\s*N\b|\bSN\b(?=\s*[:#])|\bserial\s*(?:#|no\.?|number)?)\s*[:#.]?\s*([A-Z0-9][A-Z0-9-]{4,})", re.I)
STOCK_NO = re.compile(r"\b(?:stock|unit)\s*(?:#|no\.?|number)\s*[:#.]?\s*([A-Z0-9][A-Z0-9-]{2,})", re.I)
WEBSITE = re.compile(r"\b(?:https?://)?(www\.[a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", re.I)
NOT_A_VALUE = {"NUMBER", "STOCK", "SERIAL", "MODEL", "DESCRIPTION", "PRICE"}


def _one(pattern: re.Pattern, text: str) -> str | None:
    found = {m.group(1).upper().strip("-") for m in pattern.finditer(text or "")} - NOT_A_VALUE
    found = {v for v in found if re.search(r"\d", v)}  # a serial / stock number has digits
    return found.pop() if len(found) == 1 else None


def fill_identifiers(doc: ExtractedDocument, text: str) -> list[str]:
    """Stock #, serial number (S/N) and dealer website the extractor missed, when the page prints exactly one.
    Stock and serial go on the machine only when the quote has a single machine line, so they can't land on the
    wrong unit."""
    notes = []
    machines = [li for li in doc.line_items if li.model or li.base_price is not None]
    if len(machines) == 1:
        m = machines[0]
        if not m.serial_number and (v := _one(SERIAL_NO, text)):
            m.serial_number = v
            notes.append(f"serial number {v} read from the page")
        if not m.stock_number and (v := _one(STOCK_NO, text)) and v != m.serial_number:
            m.stock_number = v
            notes.append(f"stock number {v} read from the page")
    if not doc.vendor.website:
        sites = {m.group(1).lower() for m in WEBSITE.finditer(text or "")}
        sites = {s for s in sites if "kubota" not in s}  # the brand's site, not the dealer's
        if len(sites) == 1:
            doc.vendor.website = sites.pop()
    return notes
