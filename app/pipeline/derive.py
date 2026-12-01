"""Fill derivable dealer-quote values: whichever of Margin By / Margin By % is missing.

Margin By % is taken as a percentage of the unit's pre-tax selling price:
base price + priced options (x quantity); if there's no base price, the line amount.
At quote level, the basis is the sum of the line bases, else the subtotal.
"""
from __future__ import annotations

import re

from app.pipeline.kubota import enrich_models, part_code
from app.schemas import ExtractedDocument, LineItem, OptionItem


def line_basis(li: LineItem) -> float | None:
    qty = li.quantity or 1
    if li.base_price is not None:
        return (li.base_price + sum(o.price or 0 for o in li.options)) * qty
    if li.amount is not None:
        return li.amount
    if li.unit_price is not None:
        return li.unit_price * qty
    return None


def _fill(amount: float | None, percent: float | None, basis: float | None) -> tuple[float | None, float | None, str | None]:
    if not basis:
        return amount, percent, None
    if amount is None and percent is not None:
        return round(basis * percent / 100, 2), percent, "margin amount"
    if percent is None and amount is not None:
        return amount, round(amount / basis * 100, 2), "margin %"
    return amount, percent, None


def fill_total(doc: ExtractedDocument) -> str | None:
    """Many dealer quotes never print a grand total before the trade-in or financing (a Net Selling Price column,
    or a sales order that goes subtotal, tax, fees, cash down, amount financed). The team's Total Price is then
    the printed subtotal + sales tax + fees."""
    if doc.total is not None or doc.subtotal is None or not doc.line_items:
        return None
    fees = doc.other_charges or 0
    lines = [li.amount for li in doc.line_items]
    if fees and all(a is not None for a in lines):
        inside = round(doc.subtotal - sum(lines), 2)  # "1. Admin fee 250, 2. Subtotal 46,750": that fee is already in
        if 0 < inside <= fees + 0.01:
            fees = round(fees - inside, 2)
    doc.total = round(doc.subtotal + (doc.tax_total or 0) + fees + (doc.shipping or 0), 2)
    parts = [f"subtotal {doc.subtotal:,.2f}"] + [f"{n} {v:,.2f}" for n, v in
                                                 (("tax", doc.tax_total), ("fees after the subtotal", fees), ("freight", doc.shipping)) if v]
    return f"no grand total printed: total = {' + '.join(parts)} = {doc.total:,.2f}"


def pre_trade_total(doc: ExtractedDocument) -> str | None:
    """The team's Total Price is the deal price before trade-in, down payment or payoff. When the printed total is
    clearly the amount due after them (subtotal + tax + fees - trade = total), put the deduction back."""
    if doc.total is None or doc.subtotal is None:
        return None
    after = sum(d.get("amount") or 0 for d in doc.deductions if d.get("kind") in ("trade_in", "down_payment"))
    payoff = sum(d.get("amount") or 0 for d in doc.deductions if d.get("kind") == "payoff")
    after = after or (doc.trade_in or 0) + (doc.down_payment or 0)
    if not after:
        return None
    full = doc.subtotal + (doc.tax_total or 0) + (doc.other_charges or 0)
    for candidate in (full - after + payoff, full - after):
        if abs(candidate - doc.total) <= 1.0 and abs(full - doc.total) > 1.0:
            before = doc.total
            doc.total = round(full, 2)
            return f"total {before:,.2f} was after trade-in / down payment; reported before it: {doc.total:,.2f}"
    return None


# Lines that are never options: serial / stock / VIN labels, column headers, bare numbers or punctuation
JUNK_OPTION = re.compile(r"^\s*(\d+\s+)?(serial(\s*(no\.?|number|#))?|s/?n|stock(\s*(no\.?|#))?|vin|pin|hours?|"
                         r"qty|item|description|price|amount|n/?a)\s*[:#]?\s*[A-Z0-9-]*\s*$|^[\W\d\s]*$", re.I)


# Column headings, finance / payment wording and page furniture that a table reader can mistake for an option line
NOT_AN_OPTION = re.compile(
    r"\b(list\s*price|sale\s*price|sell(?:ing)?\s*price|cash\s+with\s+order|good\s+th(?:ru|rough)|quote\s*#|"
    r"finance\s+(?:options|details|pricing)|payments?\b|printed\s*:|page\s+\d+\s+of|description\s+quantity|"
    r"additional\s+charges|signature|sub-?\s?total|sales\s+tax|grand\s+total|apr\b|amount\s+financed|"
    r"est\.?\s+monthly|purchase\s+type)\b|^\W*(engine|rebates?|discounts?|options?|accessories|"
    r"included|total|price|quantity)\W*$", re.I)


def _looks_garbled(name: str) -> bool:
    """OCR debris rather than an item: "965-166/ bide 3, FO°, Lo I Geh, Cabs 74 B be" (odd symbols, few real words)."""
    odd = len(re.findall(r"[^A-Za-z0-9\s\-/\"'.,#&():+%*]", name))
    return len(name) > 25 and odd >= 3


def clean_option_name(name: str) -> str | None:
    """The option's name without headings or totals read onto its line; None when nothing of an option is left."""
    m = NOT_AN_OPTION.search(name)
    if m:
        if m.start() < 6:
            return None
        name = name[:m.start()].strip(" ,;:$-|")  # "AP-BR560 HYDRAULIC BREAKER ... Customer Signature Yes No"
    return None if _looks_garbled(name) or not re.search(r"[A-Za-z]", name) else name


def _same_option(o: OptionItem, name: str, price: float | None) -> bool:
    """'36" Low Profile Tooth Bucket' and 'AP-CL136LT 36" Low Profile Tooth Bucket' at the same price."""
    a, b = (re.sub(r"[^a-z0-9]", "", (x or "").lower()) for x in (o.name, name))
    return bool(a and b) and o.price == price and (a in b or b in a)


def tidy_items(doc: ExtractedDocument) -> list[str]:
    """Every quote line ends up in one place: machines are line items; attachments, options, warranties and
    $0 lines are options of the machine above them. Fixes engines that list an attachment as a second machine
    ("K7910A KX040 HYD THUMB KIT") or keep stray serial-number lines as options."""
    from app.pipeline.kubota import is_machine, starts_with_attachment_code

    notes: list[str] = []
    if not doc.line_items:
        return notes
    kept: list[LineItem] = []
    for li in doc.line_items:
        for o in li.options:
            o.name = (clean_option_name(o.name) or "") if o.name else o.name
        li.options = [o for o in li.options if o.name and not JUNK_OPTION.match(o.name)
                      and not (o.price in (None, 0) and SERIAL_ONLY.match(o.name))]
        machine = is_machine(li.model)
        if machine and kept and starts_with_attachment_code(li.description):
            machine = False  # "K7174 74 BUCKET/R530/R630": the attachment's code comes first; R530 is what it fits
        key = re.sub(r"[^A-Z0-9]", "", (li.model or "").upper())
        if machine and any(is_machine(k.model) and len(re.sub(r"[^A-Z0-9]", "", k.model.upper())) > len(key)
                           and re.sub(r"[^A-Z0-9]", "", k.model.upper()).startswith(key) for k in kept):
            machine = False  # "KX040 ... THUMB KIT" after "KX040-5R3TP": an attachment for that machine
        if not machine and kept and any(is_machine(k.model) for k in kept):
            owner = next(k for k in reversed(kept) if is_machine(k.model))
            price = li.base_price if li.base_price is not None else (li.unit_price if li.unit_price is not None else li.amount)
            name = " ".join(x for x in (li.model if li.model and li.model not in (li.description or "") else None,
                                        li.description) if x) or "Attachment"
            same = next((o for o in owner.options if _same_option(o, name, price)), None)
            if same is not None:
                # the engine listed it twice: as the machine's option and as its own line (already in the amount)
                if len(name) > len(same.name):
                    same.name = name[:160]
                same.stock_number = same.stock_number or li.stock_number
                same.serial_number = same.serial_number or li.serial_number
                notes.append(f"'{name[:40]}' was already an option of {owner.model}")
                continue
            owner.options.append(OptionItem(name=name[:160], price=price, stock_number=li.stock_number,
                                            serial_number=li.serial_number))
            owner.options.extend(li.options)
            if owner.amount is not None and li.amount:
                owner.amount = round(owner.amount + li.amount, 2)
            notes.append(f"'{name[:40]}' listed as an option of {owner.model}")
            continue
        kept.append(li)
    doc.line_items = kept
    for li in doc.line_items:  # "1 = R640R41 WHEEL LOADER" -> "R640R41 WHEEL LOADER"
        # only scanner debris (= « » | ~ *), never a decimal point: "74.3 hp" must stay "74.3 hp"
        if li.description and re.match(r"^\s*\d{1,3}\s*[=«»|~*_]+\s*", li.description):
            li.description = re.sub(r"^\s*\d{1,3}\s*[=«»|~*_]+\s*", "", li.description)
    for li in doc.line_items:  # "1 =K6704A Telematics" -> "K6704A Telematics" (qty and OCR debris before the code)
        for o in li.options:
            if o.name and starts_with_attachment_code(o.name):
                o.name = re.sub(r"^\s*(?:\d{1,3}(?:\.\d+)?)?[\s\W_]*", "", o.name)
    for li in doc.line_items:  # same option twice (read from two pages)
        seen, unique = set(), []
        for o in li.options:
            key = (re.sub(r"\W", "", (o.name or "").lower())[:40], o.price)
            if key not in seen:
                seen.add(key)
                unique.append(o)
        li.options = unique
    return notes


SERIAL_ONLY = re.compile(r"^\s*(\(?(s/?n|serial)[:#\s]*\)?)?\s*[A-Z0-9-]{8,}\s*\)?\s*$", re.I)


def derive(doc: ExtractedDocument) -> list[str]:
    """Mutates `doc`; returns notes describing what was calculated."""
    enrich_models(doc)
    notes = tidy_items(doc)
    if (note := fill_total(doc)):
        notes.append(note)
    if (note := pre_trade_total(doc)):
        notes.append(note)
    for i, li in enumerate(doc.line_items):
        li.margin_amount, li.margin_percent, what = _fill(li.margin_amount, li.margin_percent, line_basis(li))
        if what:
            notes.append(f"line {i + 1}: {what} calculated")

    line_margins = [li.margin_amount for li in doc.line_items if li.margin_amount is not None]
    if doc.margin_amount is None and line_margins and len(line_margins) == len(doc.line_items):
        doc.margin_amount = round(sum(line_margins), 2)
        notes.append("quote margin = sum of line margins")
    bases = [line_basis(li) for li in doc.line_items]
    quote_basis = sum(bases) if bases and all(b is not None for b in bases) else doc.subtotal
    doc.margin_amount, doc.margin_percent, what = _fill(doc.margin_amount, doc.margin_percent, quote_basis)
    if what:
        notes.append(f"quote {what} calculated")
    return notes


def equipment_price(li: LineItem) -> float | None:
    """Per-unit Base Price as the CE team reports it: machine + priced options, before quote-level discounts."""
    if li.base_price is not None:
        return round(li.base_price + sum(o.price or 0 for o in li.options), 2)
    if li.unit_price is not None:
        return li.unit_price
    return None


def apply_dealer_costs(doc: ExtractedDocument, lookup) -> list[str]:
    """Margin By = Base Price - dealer net for the model (active price file / Pricebook);
    Margin By % = margin / Base Price. The CE team's Base Price is the equipment price before quote-level
    discounts: the machine plus its priced options (Base Price - Discount = Subtotal).
    Only fills margins the document didn't print.
    """
    if not lookup:
        return []
    notes = []
    total_margin = total_selling = 0.0
    for i, li in enumerate(doc.line_items):
        fixed = lookup.canonical(li.model) if hasattr(lookup, "canonical") else None
        if fixed and fixed != li.model:
            notes.append(f"line {i + 1}: model {li.model} read as {fixed} (price file spelling)")
            li.model = fixed
        unit_cost = lookup.cost(li.model)
        if unit_cost is None:
            continue
        qty = li.quantity or 1
        priced = [o for o in li.options if o.price]
        machine_price = equipment_price(li)
        if machine_price is not None:
            selling, cost, scope = machine_price * qty, unit_cost * qty, "machine only"
        elif li.amount is not None and not priced:
            selling, cost, scope = li.amount, unit_cost * qty, "machine only"
        else:
            continue
        if selling <= 0:
            continue
        if li.margin_amount is None and li.margin_percent is None:
            li.margin_amount = round(selling - cost, 2)
            li.margin_percent = round((selling - cost) / selling * 100, 2)
            notes.append(f"line {i + 1}: margin from dealer cost ({scope})")
        total_margin += li.margin_amount if li.margin_amount is not None else 0
        total_selling += selling
    if notes and doc.margin_amount is None and doc.margin_percent is None and total_selling:
        doc.margin_amount = round(total_margin, 2)
        doc.margin_percent = round(total_margin / total_selling * 100, 2)
        doc.margin_source = f"dealer cost: {lookup.source}" if lookup.source else "dealer cost price file"
    return notes
