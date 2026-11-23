"""Customer state from the document text, for engines that don't return it (the rules)."""
from __future__ import annotations

import re

STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
          "OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()
NAMES = {"FLORIDA": "FL", "GEORGIA": "GA", "ALABAMA": "AL", "TENNESSEE": "TN", "KENTUCKY": "KY", "MISSISSIPPI": "MS",
         "CAROLINA": None, "VIRGINIA": "VA", "MISSOURI": "MO", "DELAWARE": "DE", "TEXAS": "TX", "OHIO": "OH"}
CITY_ST_ZIP = re.compile(r"\b(" + "|".join(STATES) + r"|" + "|".join(k for k, v in NAMES.items() if v) + r")\.?,?\s+(\d{5})(?:-\d{4})?\b")
CUSTOMER = re.compile(r"(customer|bill(?:ing)?\s*(?:to|address)|sold\s*to|ship(?:ping)?\s*(?:to|address)|purchaser|buyer|name\s*:)", re.I)


OPTIONS_HEADING = re.compile(r"^\W*(?:(?:optional|factory|selected|additional)\s+)?(?:options?|equipment\s+options|optional\s+equipment|"
                             r"options?\s*(?:&|and)\s*attachments|attachments?\s*(?:&|and)\s*options?)\W*$", re.I | re.M)


def has_options_section(text: str) -> bool:
    """The quote prints its own Options heading (a line that is just "OPTIONS", "Optional Equipment", ...)."""
    return bool(OPTIONS_HEADING.search(text or ""))


def _code(token: str) -> str | None:
    token = token.upper()
    return token if token in STATES else NAMES.get(token)


def customer_state(text: str) -> str | None:
    """The state of the customer's address: the first City ST ZIP at or after a Customer / Bill To line;
    failing that, a City ST ZIP below the letterhead that differs from the dealer's own."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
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
