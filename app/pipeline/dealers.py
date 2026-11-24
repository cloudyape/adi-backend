"""Recognise the dealer from a known-dealer list, by web domain, letterhead phone number or name.

OCR often can't read the dealer's name: it is a logo, or it comes out as "Floridacoastea". But the
phone number and web address in the letterhead almost always survive. Matching order, strongest first:

1. a web domain on the first page (floridacoasteq.com)
2. a phone number in the first page's letterhead (top lines), all 10 digits, then the last 7
3. the extracted name against the dealer's name and aliases (word overlap)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

PHONE10 = re.compile(r"\(?\b(\d{3})\)?[\s.\-]{0,2}(\d{3})[\s.\-]{1,2}(\d{4})\b")
PHONE7 = re.compile(r"(?<!\d)(\d{3})[.\-](\d{4})(?!\d)")
DOMAIN = re.compile(r"\b(?:www\.)?([a-z0-9][a-z0-9-]{2,}\.(?:com|net|org|us|biz))\b", re.I)
STOP = {"inc", "llc", "co", "company", "the", "corp", "corporation", "ltd", "and", "of", "sales", "service"}
# Words most dealer names share: they say nothing about which dealer it is ("Wilson Tractor" is not "J & B Tractor")
GENERIC = {"tractor", "tractors", "equipment", "kubota", "implement", "implements", "power", "farm", "lawn", "outdoor",
           "machinery", "truck", "supply", "rental", "rentals", "ag", "agri", "agricultural", "turf", "garden"}
OCR_FOLD = str.maketrans({"0": "o", "1": "l", "5": "s", "8": "b"})


@dataclass
class KnownDealer:
    name: str
    phones: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)


def digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def letterhead_phones(text: str, top_lines: int = 8) -> tuple[set[str], set[str]]:
    head = "\n".join([ln for ln in text.splitlines() if ln.strip()][:top_lines])
    full = {"".join(m.groups()) for m in PHONE10.finditer(head)}
    short = {"".join(m.groups()) for m in PHONE7.finditer(head)} | {p[3:] for p in full}
    return full, short


def domains_in(text: str) -> set[str]:
    return {m.group(1).lower() for m in DOMAIN.finditer(text)}


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", (s or "").lower().translate(OCR_FOLD)) if w not in STOP}


def _distinct(s: str) -> set[str]:
    return _words(s) - GENERIC


def _squash(s: str) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower().translate(OCR_FOLD))


def _edits(a: str, b: str) -> int:
    """Levenshtein distance (small strings only)."""
    if abs(len(a) - len(b)) > 3:
        return 99
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def match(dealers: list[KnownDealer], first_page_text: str, extracted_name: str | None) -> tuple[KnownDealer, str] | None:
    """The known dealer this document came from, and how it was recognised."""
    if not dealers:
        return None
    doms = domains_in(first_page_text[:3000])
    for d in dealers:
        if any(dom.lower() in doms for dom in d.domains):
            return d, "web domain"
    full, short = letterhead_phones(first_page_text)
    hits = [d for d in dealers if full & {p for p in d.phones if len(p) == 10}]
    if len(hits) == 1:
        return hits[0], "phone number"
    # 7-digit match only for numbers printed without their area code (OCR split it off): with the area code
    # present, the last 7 digits of different dealers' numbers can collide.
    short_only = short - {p[3:] for p in full}
    hits = [d for d in dealers if short_only & {p[-7:] for p in d.phones}]
    if len(hits) == 1:
        return hits[0], "phone number"
    if extracted_name:
        squashed = _squash(extracted_name)
        words = _words(extracted_name)
        best, score = None, 0.0
        for d in dealers:
            for cand in [d.name, *d.aliases]:
                cs = _squash(cand)
                if len(squashed) >= 6 and cs and (squashed in cs or cs in squashed or cs.startswith(squashed[:10])
                                                  or (len(cs) >= 6 and _edits(squashed, cs) <= max(1, len(cs) // 8))):
                    s = 1.0  # incl. scanner slips: POWERQUIR -> PowerQuip
                else:
                    # only the distinctive words count; a name with none (J & B Tractor) must match by spelling
                    dw, cw = _distinct(extracted_name), _distinct(cand)
                    s = len(dw & cw) / min(len(dw), len(cw)) if dw and cw else 0.0
                if s > score:
                    best, score = d, s
        if best and score >= 0.6:
            return best, "name"
    return None


COMPANY_WORDS = re.compile(r"\b(inc|llc|co|company|corp|equipment|tractors?|transportation|sales|supply|motors?|ltd)\b", re.I)


def _looks_like_company(name: str | None) -> bool:
    return bool(name) and len(_words(name)) >= 2 and bool(COMPANY_WORDS.search(name))


CUSTOMER_LABEL = re.compile(r"(customer|bill\s*to|ship\s*to|sold\s*to|contact|purchaser|buyer|name\s*:)", re.I)


def _is_customer(name: str, buyer: str | None, text: str) -> bool:
    """The "dealer" we read is really the customer: it's the buyer, or it sits on a Customer / Bill To line."""
    if buyer and _squash(buyer) and (_squash(buyer) in _squash(name) or _squash(name) in _squash(buyer)):
        return True
    key = _squash(name)[:12]
    return bool(CUSTOMER_LABEL.search(name)) or any(
        key and key in _squash(line) and CUSTOMER_LABEL.search(line) for line in text.splitlines())


def apply(doc, dealers: list[KnownDealer], first_page_text: str) -> str | None:
    """Replace the extracted vendor name with the known dealer's name. Returns a note, or None."""
    hit = match(dealers, first_page_text, doc.vendor.name)
    if not hit:
        return None
    dealer, how = hit
    if doc.vendor.name == dealer.name:
        return None
    if doc.buyer.name and _is_customer(dealer.name, doc.buyer.name, ""):
        return None  # the recognised dealer is the customer here (e.g. billed by a freight carrier)
    if how != "name" and _looks_like_company(doc.vendor.name) and not _words(doc.vendor.name) & _words(dealer.name) \
            and _squash(dealer.name)[:6] not in _squash(doc.vendor.name) \
            and not _is_customer(doc.vendor.name, doc.buyer.name, first_page_text):
        # A clearly printed, different company name beats a phone/domain hit: the number may be the
        # customer's or a ship-to address (a freight company's invoice listing the dealer's phone).
        return None
    before = doc.vendor.name
    doc.vendor.name = dealer.name
    return f"dealer recognised by {how}: {dealer.name}" + (f" (read as '{before}')" if before else "")
