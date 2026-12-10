"""Checks written as formulas on the settings page, e.g.

    total = subtotal|line_sum + taxes + shipping + round_off + [fees] - [trade_in] - [discount_total] - [down_payment]

- `a|b`   the first of a, b that the quote has
- `[x]`   x may or may not be counted: the check passes if the sides agree with or without it
- `=`, `<=`, `>=`, `<`, `>`  compare the two sides (`=` within the amount tolerance)
- `... or ...`  several formulas: the check passes when any of them holds
- a value the quote doesn't have counts as 0, except the first value on each side: when either is missing the
  check doesn't run (there's nothing to compare).
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass

from app.schemas import ExtractedDocument

# Values a formula can use, with what they mean (shown on the settings page)
VARIABLES: dict[str, str] = {
    "subtotal": "Subtotal", "discount_total": "Discount", "tax_total": "Tax total", "shipping": "Shipping",
    "other_charges": "Fees", "fees": "Fees (same as other_charges)", "trade_in": "Trade-in",
    "down_payment": "Down payment", "round_off": "Round off", "total": "Grand total",
    "margin_amount": "Margin By", "margin_percent": "Margin By %",
    "line_sum": "Sum of the quote lines' amounts (only when every line has an amount)",
    "taxes": "Tax total (same as tax_total)",
    # the client's pricing view (app/pipeline/pricing.py)
    "equipment": "Machine + purchased attachments (selling prices, one row per unit)",
    "net_selling_price": "Net Selling Price (machine + attachments - all discounts)",
    "out_the_door": "Out-the-door price (NSP + warranty + all fees and taxes)",
    "dealer_discounts": "Dealer-funded discounts", "kubota_discounts": "Kubota-funded discounts",
    "unclear_discounts": "Discounts with unclear funding", "finance_programs": "Finance-rate programs (not in price)",
    "dealer_fees": "Dealer fees (doc/admin, set-up, freight, assembly)", "card_fees": "Card processing fees",
    "government_fees": "Government fees and taxes", "insurance": "Insurance financed into the deal",
    "warranty": "Extended warranty purchased", "trade_payoff": "Trade payoff", "amount_financed": "Amount financed",
}
PRICING = {"equipment": "equipment", "net_selling_price": "nsp", "out_the_door": "otd",
           "dealer_discounts": "dealer_discounts", "kubota_discounts": "kubota_discounts",
           "unclear_discounts": "unclear_discounts", "finance_programs": "finance_programs", "dealer_fees": "dealer_fees",
           "card_fees": "card_fees", "government_fees": "government", "insurance": "insurance", "warranty": "warranty"}
OP = re.compile(r"<=|>=|=|<|>")
NUMBER = re.compile(r"\d+(?:\.\d+)?$")


@dataclass
class Term:
    sign: int
    names: list[str]
    optional: bool

    def text(self) -> str:
        body = "|".join(self.names)
        return f"[{body}]" if self.optional else body


@dataclass
class Formula:
    left: list[Term]
    op: str
    right: list[Term]


def _side(text: str, where: str, extra: frozenset[str]) -> list[Term]:
    s = text.strip()
    if not s:
        raise ValueError(f"nothing on the {where} side")
    if s[0] not in "+-":
        s = "+" + s
    parts = re.split(r"([+-])", s)[1:]
    terms = []
    for sign, body in zip(parts[0::2], parts[1::2]):
        body = body.strip()
        if not body:
            raise ValueError(f"a value is missing after '{sign}'")
        optional = body.startswith("[") or body.endswith("]")
        if optional and not (body.startswith("[") and body.endswith("]")):
            raise ValueError(f"'{body}' has an unmatched bracket")
        names = [n.strip() for n in body.strip("[]").split("|")]
        for n in names:
            if not n or not (n in VARIABLES or n in extra or NUMBER.match(n)):
                raise ValueError(f"unknown value '{n}'")
        terms.append(Term(1 if sign == "+" else -1, names, optional))
    return terms


def parse(text: str, extra: frozenset[str] = frozenset()) -> Formula:
    """Raises ValueError saying what is wrong. `extra`: custom number fields the formula may use."""
    t = (text or "").strip().lower()
    ops = OP.findall(t)
    if len(ops) != 1:
        raise ValueError("use exactly one of =, <=, >=, <, >")
    left, right = OP.split(t)
    return Formula(_side(left, "left", extra), ops[0], _side(right, "right", extra))


def values(doc: ExtractedDocument, extra: frozenset[str] = frozenset()) -> dict[str, float | None]:
    v: dict[str, float | None] = {k: getattr(doc, k, None) for k in VARIABLES if hasattr(doc, k)}
    for k in extra:
        x = (doc.custom_fields or {}).get(k)
        v[k] = float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None
    v["fees"] = doc.other_charges
    lines = doc.line_items
    v["line_sum"] = sum(li.amount or 0 for li in lines) if lines and all(li.amount is not None for li in lines) else None
    v["taxes"] = doc.tax_total
    try:
        from app.pipeline import pricing
        from app.pipeline.kubota import is_machine

        calc = pricing.calculate(doc.model_dump(mode="json"), is_machine)
        for name, key in PRICING.items():
            v[name] = calc.get(key)
    except Exception:  # noqa: BLE001 - a pricing problem never breaks the other checks
        for name in PRICING:
            v[name] = None
    return v


def _value(term: Term, vals: dict[str, float | None]) -> float | None:
    for n in term.names:
        x = float(n) if NUMBER.match(n) else vals.get(n)
        if x is not None:
            return x
    return None


def _show(term: Term, vals: dict[str, float | None], first: bool) -> str:
    name = next((n for n in term.names if NUMBER.match(n) or vals.get(n) is not None), term.names[0])
    txt = name if NUMBER.match(name) else f"{name.replace('_', ' ')} {vals.get(name) or 0:,.2f}"
    txt = f"[{txt}]" if term.optional else txt
    return txt if first else f"{'+' if term.sign > 0 else '-'} {txt}"


def evaluate(f: Formula, vals: dict[str, float | None], tol: float) -> tuple[bool, bool, str]:
    """(ran, ok, message). The message spells the sides out with the quote's numbers."""
    lv = [_value(t, vals) for t in f.left]
    rv = [_value(t, vals) for t in f.right]
    if lv[0] is None or rv[0] is None:
        return False, True, ""

    def sides(terms: list[Term], xs: list[float | None]) -> list[float]:
        fixed = sum(t.sign * (x or 0) for t, x in zip(terms, xs) if not t.optional)
        opt = [t.sign * x for t, x in zip(terms, xs) if t.optional and x][:8]
        return [fixed + sum(c) for r in range(len(opt) + 1) for c in itertools.combinations(opt, r)]

    def holds(a: float, b: float) -> bool:
        close = abs(a - b) <= max(tol, abs(b) * 0.002)
        return {"=": close, "<=": a <= b or close, ">=": a >= b or close, "<": a < b, ">": a > b}[f.op]

    ok = any(holds(a, b) for a in sides(f.left, lv) for b in sides(f.right, rv))
    if ok:
        return True, True, ""

    def render(terms: list[Term], xs: list[float | None]) -> str:
        shown = [t for i, (t, x) in enumerate(zip(terms, xs)) if i == 0 or x]
        return " ".join(_show(t, vals, i == 0) for i, t in enumerate(shown))

    neg = {"=": "!=", "<=": ">", ">=": "<", "<": ">=", ">": "<="}[f.op]
    return True, False, f"{render(f.left, lv)} {neg} {render(f.right, rv)}"


OR = re.compile(r"\s+or\s+", re.I)


def parse_any(text: str, extra: frozenset[str] = frozenset()) -> list[Formula]:
    """'a = b or a = c': the check passes when any part holds."""
    return [parse(part, extra) for part in OR.split((text or "").strip())]


def custom_names(fields: list[dict]) -> frozenset[str]:
    """Custom fields a formula can use: number fields read for the whole quote."""
    return frozenset(f["key"] for f in fields if f.get("type") == "number" and f.get("level") == "quote"
                     and f.get("key") and f["key"] not in VARIABLES)


def evaluate_any(parts: list[Formula], vals: dict[str, float | None], tol: float) -> tuple[bool, bool, str]:
    results = [evaluate(f, vals, tol) for f in parts]
    ran = [r for r in results if r[0]]
    if not ran:
        return False, True, ""
    if any(ok for _, ok, _m in ran):
        return True, True, ""
    return True, False, ran[0][2] if len(ran) == 1 else "; ".join(dict.fromkeys(m for _, _, m in ran))
