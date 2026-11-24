"""Keep the Bill To party on the buyer side.

The issuer of a document is the vendor; whoever sits under "Bill To" / "Sold To" / "Invoice To" is the buyer,
even when that is a dealership (a freight carrier's invoice billed to a Kubota dealer). Extractors that know
the dealer list are tempted to put the dealer in the vendor slot, so this runs after every engine.
"""
from __future__ import annotations

import re

from app.pipeline.dealers import _squash
from app.schemas import ExtractedDocument, Party

BILL_TO = re.compile(r"\b(?:bill(?:ed)?\s*to|sold\s*to|invoice\s*to)\b\s*:?", re.I)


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
