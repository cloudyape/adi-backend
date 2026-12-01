"""Customer state from the document text, for engines that don't return it (the rules)."""
from __future__ import annotations

import re

from app import tuning

STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
          "OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()
NAMES = {"FLORIDA": "FL", "GEORGIA": "GA", "ALABAMA": "AL", "TENNESSEE": "TN", "KENTUCKY": "KY", "MISSISSIPPI": "MS",
         "CAROLINA": None, "VIRGINIA": "VA", "MISSOURI": "MO", "DELAWARE": "DE", "TEXAS": "TX", "OHIO": "OH"}
CITY_ST_ZIP = re.compile(r"\b(" + "|".join(STATES) + r"|" + "|".join(k for k, v in NAMES.items() if v) + r")\.?,?\s+(\d{5})(?:-\d{4})?\b")
CUSTOMER = tuning.pattern(
    "customer_line", "Customer address labels", "Words that start the customer's address block, used to find the customer's state.",
    "(", [r"customer", r"bill(?:ing)?\s*(?:to|address)", r"sold\s*to", r"ship(?:ping)?\s*(?:to|address)", r"purchaser", r"buyer",
          r"name\s*:"], ")", re.I)


OPTIONS_HEADING = tuning.pattern(
    "options_heading", "Options section headings", "Headings that start a list of options under a machine (Options, Optional Equipment).",
    r"^\W*(?:(?:optional|factory|selected|additional)\s+)?(?:",
    [r"options?", r"equipment\s+options", r"optional\s+equipment", r"options?\s*(?:&|and)\s*attachments",
     r"attachments?\s*(?:&|and)\s*options?"], r")\W*$", re.I | re.M)


def has_options_section(text: str) -> bool:
    """The quote prints its own Options heading (a line that is just "OPTIONS", "Optional Equipment", ...)."""
    return bool(OPTIONS_HEADING.search(text or ""))


def _code(token: str) -> str | None:
    token = token.upper()
    return token if token in STATES else NAMES.get(token)


def customer_state(text: str, name: str | None = None) -> str | None:
    """The state of the customer's address: the City ST ZIP printed under the customer's name, else the first one
    at or after a Customer / Bill To line; failing that, a City ST ZIP below the letterhead that differs from the
    dealer's own."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    key = _squash(name or "")[:14]
    if len(key) >= 5:
        for i, line in enumerate(lines):
            if key in _squash(line):
                for nxt in lines[i:i + 6]:
                    m = CITY_ST_ZIP.search(nxt.upper())
                    if m and _code(m.group(1)):
                        return _code(m.group(1))
                break
    for i, line in enumerate(lines):
        if CUSTOMER.search(line):
            for nxt in lines[i:i + 5]:
                m = CITY_ST_ZIP.search(nxt.upper())
                if m:
                    return _code(m.group(1))
    found = [_code(m.group(1)) for ln in lines for m in CITY_ST_ZIP.finditer(ln.upper())]
    found = [f for f in found if f]
    if len(found) >= 2 and found[1] != found[0]:
        return found[1]  # the first is usually the dealer's letterhead
    return None


BILL_SHIP = re.compile(r"\b(?:bill(?:ing)?|ship(?:ping)?)\s*(?:to|address)\b\s*[:\-]?\s*", re.I)
# another label further along the same line ("... Phone: 239-260-4600") ends the address part of that line
NEXT_LABEL = re.compile(r"\s{3,}|\s(?=[A-Z][A-Za-z./]{0,24}(?:\s?#)?\s?:)|\s(?=(?:phone|tel|fax|e-?mail|contact|attn)\b)", re.I)


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def customer_address(text: str, name: str | None = None) -> str | None:
    """The customer's address from the first Billing Address / Bill To / Shipping Address / Ship To block,
    whichever is printed first, on one line ("5700 Castlegate Avenue, Davie Florida 33331").
    None unless the block ends in a City ST ZIP within a few lines."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        m = BILL_SHIP.search(line)
        if not m:
            continue
        parts: list[str] = []
        for j, ln in enumerate(lines[i:i + 5]):
            if j:
                if BILL_SHIP.search(ln) or re.match(r"^\s*[A-Za-z][A-Za-z ./#]{1,24}:", ln):
                    break  # the next labelled field
                ln = ln.strip()
            else:
                ln = ln[m.end():]
                if re.match(r"^\s*[A-Za-z][A-Za-z.#/ ]{0,24}:", ln):
                    ln = ""  # "Bill To: Invoice #: 9412792": the rest of the line is the next column's field
            ln = NEXT_LABEL.split(ln, 1)[0].strip(" ,;|")
            if not ln or (name and _squash(ln) == _squash(name)):
                continue
            parts.append(ln)
            if z := CITY_ST_ZIP.search(ln.upper()):
                parts[-1] = ln[:z.end()]  # nothing after the ZIP (a PO number in the next column)
                return ", ".join(parts)
        return None  # the first block decides; it has no readable address
    return None
