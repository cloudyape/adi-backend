"""US equipment-dealer quotes (Kubota and allied): money lines, machines with options, US totals.

Dealer systems differ (Kubota quote tool, sales agreements, wholegood sales orders, Word/Excel forms),
but share a vocabulary this parser relies on rather than any one template:

* a priced line is text plus one or more money amounts ($82,500.00); quantity sits just before the
  first amount ("1", "1.00", "1.0000 Y");
* a machine line carries a Kubota model number; unpriced lines under it are its options/features;
  separately priced attachments (buckets, forks, mulchers) become priced options of that machine;
* fees, trade-ins, incentives and finance tables are separated from equipment;
* totals use US labels (Total Selling Price, Invoice Total, Sales Tax, Finance Subtotal ...).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app import tuning
from app.pipeline.kubota import machine_models, normalize as normalize_dashes, starts_with_attachment_code
from app.pipeline.normalize import parse_amount
from app.schemas import LineItem, OptionItem

US_STATE_ZIP = re.compile(r"\b(A[LKZR]|C[AOT]|D[EC]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\b,?\s+\d{5}\b")

# $82,500.00  ($12,038.00)  $ 7 2,683.00 (OCR spacing)  $33k is a note, not an amount
MONEY = re.compile(r"\(?-?\$\s?\(?-?\s?(\d(?:[\d,]|\s(?=[\d,]))*(?:\.\d{2})?)\)?(?![\dkK%])")
# "... IK48059 74,700.00 2434": a plain price with the dealer's stock number after it
PLAIN_BEFORE_STOCK = re.compile(r"(?<![\d.,/])(\d{1,3}(?:,\d{3})+)\.(\d{2})\s+\d{3,6}\s*$")
PLAIN_TRAILING = re.compile(r"(?<![\d.,/])(\d{1,3}(?:,\d{3})+|\d{3,})\.(\d{2})\s*$")
QTY_BEFORE_MONEY = re.compile(r"(?<![\d$.,])(\d{1,3})(?:\.\d{1,4})?\s+(?:[YN]\s+)?\(?\$")

FEE = tuning.pattern(
    "fee", "Fee labels", "Lines that are fees added to the price (doc fee, freight, title...). Read by the rules engine.",
    r"\b(", [r"doc(?:ument(?:ation)?)?\.?\s*fee", r"doc/setup", r"title\s*(?:fee|tax)?", r"ucc\b", r"cit\b", r"processing\s+fee",
             r"temp\s+tag", r"filing\s+fee", r"setup\s+fee", r"delivery(?:\s+charge)?", r"freight", r"registration",
             r"admin(?:istrative)?\s+fee", r"credit\s+card\s+fee", r"[a-z]+\s+fee"], ")", re.I)
TRADE = tuning.pattern(
    "trade_in", "Trade-in labels", "Lines that are a trade-in allowance or payoff. Read by the rules engine.",
    r"(?<!/)\b(", [r"trade[\s-]?in(?!\s+totals?:\s*\$0)", r"trade\s+(?:allowance|offer|value)", r"net\s+trade", r"less\s+lien"],
    r")\b|^\s*used\b", re.I)
# "Discount Subtotal" / "Customer Discount Price" are column and summary labels, not a deduction
INCENTIVE = tuning.pattern(
    "discount", "Discount and rebate labels", "Lines that reduce the price (discount, rebate, incentive). Read by the rules engine.",
    r"\b(", [r"total\s*adjustments?", r"total\s*savings", r"incentive", r"rebate", r"(?:[a-z]+\s+)?discount\b(?!\s*(?:net|sub[\s-]*total|price|total|pricing))",
             r"manufacturer\s+credit", r"mfg\s+credit"], ")", re.I)
FINANCE = re.compile(r"\b(months?|apr|rate|payment|financ|down\s+payment|deposit|money\s+down|term|insurance|ktac|blended|monthly)\b|%,", re.I)
TOTALISH = re.compile(r"(sub[\s-]?total|total|amount\s*due|net\s*due|balance\s*due|\btax|summary\s*of\s*charges)", re.I)
SECTION_END = re.compile(r"^\s*(cash\s*details|purchase\s*options|quote\s*summary|finance\s*pricing|summary\s*of\s*charges|"
                         r"payment\s*options|trade\s*in\s*totals|totals?\s*$)", re.I)
ITEM_BOUNDARY = re.compile(r"^\s*\(\d{4,}\)\s*(\d{6,})?\s*$")  # wholegood item-number line "(105572)"
STOCK_LINE = tuning.pattern("stock_label", "Stock # labels", "Labels of the dealer's stock / unit number line.", r"\b(?:",
                            [r"stock\s*#"], ")", re.I)
SERIAL = tuning.pattern("serial_label", "Serial number labels", "Serial number labels, and what a printed VIN / PIN looks like.", "",
                        [r"\b[A-Z0-9]{15,}\b", r"\(?serial\s*number:", r"\bS/N\b"], "", re.I)
HEADER = re.compile(r"\b(description|qty|quantity|price\s*each|sale\s+price|msrp|amount|stock\s*#|serial\s*#?)\b", re.I)
NOISE_OPTION = re.compile(r"^(s/n|serial|engine:|stock|vin\b|\(sn:|sn:|hours?:|yr:|reprint|page\s+\d|printed|signature|"
                          r"customer|dealer|thank|subject|price|pricing|this\s+quote|quote\s+valid|all\s+prices|note|remark|"
                          r"plus\s+applicable|miscellaneous|tax|---|=)", re.I)
LEGAL = re.compile(r"\b(subject to|warrant(y|ies) (is|are)|liabilit|hereby|agreement|acknowledge|terms and conditions)\b", re.I)


LIST_THEN_CUSTOMER = re.compile(
    r"\b(?:unit|list|retail)\s*price.{0,40}(?:customer|discount(?:ed)?|sale\s*price|your\s*price|net\s*price)"
    r"|\blist\b.{0,20}\bcustomer\b", re.I)


US_PHONE = re.compile(r"\(?\b\d{3}\)?[\s.\-]{0,3}\d{3}[\s.\-]{1,3}\d{4}\b")
US_STATE_NAME_ZIP = re.compile(r"\b(?:alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|"
                               r"hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|"
                               r"michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new\s+\w+|north\s+\w+|"
                               r"ohio|oklahoma|oregon|pennsylvania|rhode\s+island|south\s+\w+|tennessee|texas|utah|vermont|"
                               r"virginia|washington|west\s+virginia|wisconsin|wyoming),?\s+\d{5}\b", re.I)


def is_us(text: str) -> bool:
    """A US dealer document. Dollar amounts plus any US sign: a state and ZIP (code or full name), a US phone
    number, USD, or Kubota (US-only product line)."""
    if US_STATE_ZIP.search(text) or US_STATE_NAME_ZIP.search(text):
        return True
    return "$" in text and ("USD" in text or re.search(r"kubota", text, re.I) is not None or US_PHONE.search(text) is not None)


ANGLE = re.compile(r"<\s*\$?\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)\s*>")  # <4200> = a reduction
DASH_ZERO = re.compile(r"\$\s*-\s*(?=$|\s)")  # accounting zero: "$ -"
PLAIN_NEGATIVE = re.compile(r"(?<![\d.,/$])(\d{1,3}(?:,\d{3})+|\d{3,})\.(\d{2})-(?=\s|$)")  # 13004.92-


USD_BEFORE = re.compile(r"\b(?:USD|US\$)\s*(?=[(-]?\d)", re.I)
USD_AFTER = re.compile(r"(?<![\d.,])(\d[\d,]*\.\d{2})\s*USD\b", re.I)


def dollars(line: str) -> str:
    """Write "USD 1,450.00" and "1,450.00 USD" as "$1,450.00"."""
    return USD_AFTER.sub(r"$\1", USD_BEFORE.sub("$", line))


def money_values(line: str, plain: bool = True) -> list[float]:
    """Dollar amounts on a line, in order. Reductions come back negative whatever the notation:
    ($1,000.00), -$1,000.00, $-1,000, $1,000.00-, 13004.92-, <4200>. "$ -" is an accounting zero.
    plain=False ignores a bare trailing number (269.33) on documents that mark their money with $ / USD."""
    line = dollars(line)
    found: list[tuple[int, float]] = []
    for m in MONEY.finditer(line):
        raw = m.group(0)
        v = parse_amount(re.sub(r"\s", "", m.group(1)))
        if v is None:
            continue
        negative = (raw.strip().startswith("(") or "-$" in raw or re.match(r"\$\s?\(?-|\$\s?\(", raw.strip())
                    or line[m.end():m.end() + 1] == "-")
        found.append((m.start(), -v if negative else v))
    for m in ANGLE.finditer(line):
        found.append((m.start(), -float(m.group(1).replace(",", ""))))
    for m in DASH_ZERO.finditer(line):
        found.append((m.start(), 0.0))
    if not found:
        for m in PLAIN_NEGATIVE.finditer(line):
            found.append((m.start(), -float(m.group(1).replace(",", "") + "." + m.group(2))))
    vals = [v for _pos, v in sorted(found)]
    if plain and not vals and not re.search(r"%\s*$|\d{1,2}/\d{1,2}/\d{2,4}\s*$", line):
        m = PLAIN_TRAILING.search(line) or PLAIN_BEFORE_STOCK.search(line)
        if m and re.search(r"[A-Za-z]", line):
            vals.append(float(m.group(1).replace(",", "") + "." + m.group(2)))
    return vals


def _clean_desc(text: str) -> str:
    t = MONEY.sub(" ", dollars(text))
    t = PLAIN_TRAILING.sub(" ", t)
    t = re.sub(r"(?:\s+\d[\d,]*\.\d{1,4})+\s*$", " ", t)  # trailing quantity and rate ("Fixed Cost 1.00 1,450.00")
    t = re.sub(r"\b(?:stock\s*#?:?\s*\w+|serial\s*#?:?\s*\w+|s/n:?\s*\w+|\(sn:[^)]*\)|yr:\s*\d{4}|\bun\b|\(\d{4,}\))", " ", t, flags=re.I)
    t = re.sub(r"^\s*(?:\d{3,}\s+)+", "", t)  # leading stock / item numbers
    t = re.sub(r"^\s*\d{1,2}\s+(?=[A-Za-z])", "", t)  # leading quantity
    t = re.sub(r"\s(\d{1,3})(?:\.\d{1,4})?\s+(?:[YN]\s*)?$", " ", t)  # trailing quantity / taxable flag
    return re.sub(r"\s{2,}", " ", t).strip(" -:|•*")


def _option_names(line: str) -> list[str]:
    parts = re.split(r"\s*•\s*", line.strip(" •"))
    out = []
    for p in parts:
        p = re.sub(r";\s*serial no\..*$", "", p, flags=re.I).strip(" -:,")
        p = re.sub(r"^([A-Z]{1,4}\d{3,5}[A-Z]?):\s*", r"\1 ", p)  # "S6606: 80in Bucket" -> "S6606 80in Bucket"
        p = SERIAL.sub("", p).strip(" -:,()")
        if len(p) >= 3 and re.search(r"[A-Za-z]{2}", p) and not NOISE_OPTION.match(p) and not LEGAL.search(p):
            out.append(p[:120])
    return out


@dataclass
class USParse:
    items: list[LineItem] = field(default_factory=list)
    fees: float = 0.0
    trade_in: float = 0.0
    incentives: float = 0.0
    deductions: list[tuple[str, float]] = field(default_factory=list)  # negative lines in the item table
    line_discounts: float = 0.0  # a Discount column on the item lines (list - discount = net), summed
    notes: list[str] = field(default_factory=list)


SERIAL_TAIL = re.compile(r"\b(?:S/?N|SERIAL(?:\s*#)?)\s*:?\s*[A-Z0-9-]*\s*$", re.I)
STARTS_NEW_ITEM = re.compile(r"^\s*(?:\d{1,3}\s+[A-Z0-9]|AP-|K\d{4}|[A-Z]{1,4}\d{3,}[A-Z0-9-]*\s)", re.I)


def is_wrapped_description(line: str) -> bool:
    """An unpriced line that continues the description of the priced line above it (not a new item, total or legal)."""
    return (bool(re.search(r"[A-Za-z]{3}", line)) and not STARTS_NEW_ITEM.match(line) and not TOTALISH.search(line)
            and not LEGAL.search(line) and not FINANCE.search(line) and not re.match(r"^\s*(options?|attachments?|"
            r"accessories|includes?|notes?|remarks?)\b\s*:?\s*$", line, re.I))


SPACE_BEFORE_COMMA = re.compile(r"(?<=\d) (?=,\d{3}\.\d{2}\b)")  # "1 ,063.00" -> "1,063.00"
# "32749 7 5,501.00": OCR split an amount after its first digit. Not when the digit is the line's leading quantity.
SPLIT_AMOUNT = re.compile(r"(?<=[\s$(])(\d) (\d{1,2},\d{3}\.\d{2})\b")
# "...KBCZ053CPS IK4747076,900.00 24345": a serial number run into the price, a stock number after it
GLUED_PRICE = re.compile(r"(?<=[A-Z0-9])\d*?([1-9]\d{0,2},\d{3}\.\d{2})(?=\s+\d{3,6}\s*$)")


def repair_amounts(line: str) -> str:
    """OCR damage to the amounts on an item line."""
    line = SPACE_BEFORE_COMMA.sub("", line)
    first = re.match(r"^\s*\d{1,3}\s", line)
    line = (line[:first.end()] if first else "") + SPLIT_AMOUNT.sub(r"\1\2", line[first.end() if first else 0:])
    m = GLUED_PRICE.search(line)
    if m and not re.search(r"\$|\s\d{1,3}(?:,\d{3})*\.\d{2}\s", line):
        line = line[:m.start(1)] + " " + line[m.start(1):]  # keep the serial's digits, split off the price
    return line


TRADE_TABLE = re.compile(r"^\s*trade[\s-]*in\b.*\b(?:make|model)\b.*\b(?:allowance|value|payoff)\b", re.I)


def parse_items(lines: list[str], fees_as_items: bool = False) -> USParse:
    """The quote's machines and their options from the item table. fees_as_items reads fee lines
    ("Freight Charges 1.00 1,450.00") as lines too: for a bill that is nothing but charges."""
    out = USParse()
    lines = [repair_amounts(ln) for ln in lines]
    # A bill that writes "USD" on its amounts ("USD 1,450.00"): a bare number on another row is a weight or distance
    plain = not any(USD_BEFORE.search(ln) or USD_AFTER.search(ln) for ln in lines)
    has_msrp = any(re.search(r"\bmsrp\b", ln, re.I) for ln in lines)
    # Columns "list price" then "customer / discount / sale price": the customer pays the second one.
    # e.g. "UNIT PRICE | UNIT CUSTOMER DISCOUNT PRICE | TOTAL CUSTOMER DISCOUNT PRICE", "$ List | Customer Cost"
    two_price = any(LIST_THEN_CUSTOMER.search(ln) for ln in lines)
    # "Description ... Cash   Finance": each row prints the cash price then the price financed (a list price may come
    # first, unlabelled). The base price is the cash price.
    cash_finance = any(re.search(r"\bcash\b\s+(?:price\s+)?finance\b", ln, re.I) for ln in lines)
    current: LineItem | None = None
    pending: list[str] = []  # unpriced text since the last priced line
    needs_desc: LineItem | OptionItem | None = None
    options_budget = 0
    started = False
    skip_next_amounts = False
    table_seen = False  # passed the item table's column headings
    extend_option = 0  # unpriced lines right after a priced attachment continue its name
    cont_target: LineItem | OptionItem | None = None  # the priced line whose description may wrap onto the next lines
    cont_left = 0
    in_trade = False
    for raw in lines:
        line = normalize_dashes(raw).strip()
        if not line:
            continue
        if line.startswith("--- page") or line.startswith("=== page"):
            options_budget, extend_option, needs_desc, pending = 0, 0, None, []  # next page repeats its header
            cont_target = None
            continue
        vals = money_values(line, plain)
        if TRADE_TABLE.search(line):  # "TRADE IN MAKE MODEL SERIAL NUMBER ... ALLOWANCE PAYOFF": its rows are trades
            in_trade = True
            continue
        if in_trade:
            if vals and not re.search(r"(?i)down\s+payment|months|total|tax", line):
                continue  # "KU SVL95-2HFC 42075 $28,500.00": the machine traded in, not one being sold
            in_trade = False
        if re.match(r"^\s*remarks?\b", line, re.I):
            out.notes.append(re.sub(r"^\s*remarks?\s*(?:re\s+)?[:\-]?\s*", "", line, flags=re.I))
            continue
        if started and (SECTION_END.match(line) or (TOTALISH.search(line) and vals and not machine_models(line) and not FEE.search(line))):
            if SECTION_END.match(line) or re.search(r"(sub[\s-]?total|total)", line, re.I):
                break  # equipment section ends at the first total / summary block
            continue
        if not plain and not started and vals and re.search(r"\btotal\b|amount\s+paid|\bpaid\b|balance", line, re.I) and not machine_models(line) and not FEE.search(line):
            continue  # on a USD bill, a total or payment row above any item row is never an item itself
        if ITEM_BOUNDARY.match(line):
            options_budget, needs_desc, pending = 0, None, []
            continue
        if (FEE.search(line) and not (fees_as_items and vals)) or TRADE.search(line) or (INCENTIVE.search(line) and vals):
            skip_next_amounts = not vals
            continue  # counted by parse_charges over the whole document
        if skip_next_amounts and vals and not re.search(r"[A-Za-z]{3}", _clean_desc(line)):
            skip_next_amounts = False
            continue
        skip_next_amounts = False
        if FINANCE.search(line) and not machine_models(line):
            continue
        if vals and all(v < 0 for v in vals if v) and any(vals) and not machine_models(line):
            # A negative line in the item table is a reduction whatever its label ("DSB-2026-061 Promo ($2,800.00)"):
            # subtract it, never add it as an option.
            out.deductions.append((_clean_desc(line) or "deduction", abs(next(v for v in vals if v))))
            pending = []
            continue
        if len({m.group(0).lower() for m in HEADER.finditer(line)}) >= 2 and not STOCK_LINE.search(line) and not machine_models(line):
            table_seen = True
            continue
        if vals:
            started = True
            desc = _clean_desc(line)
            borrowed = False
            if not re.search(r"[A-Za-z]{3}", desc) and not STOCK_LINE.search(line) and not machine_models(desc):
                desc = " ".join(_clean_desc(p) for p in pending[-2:]).strip()
                borrowed = True
                if FEE.search(desc) or TRADE.search(desc):
                    pending = []
                    continue  # a fee/trade whose label was on the previous line
            if not re.search(r"[A-Za-z]{3}", desc) and not machine_models(desc):  # "1 KX057-5R3AP $92,000.00" keeps its model
                desc = ""
            qty_m = QTY_BEFORE_MONEY.search(line)
            qty = float(qty_m.group(1)) if qty_m and 0 < int(qty_m.group(1)) <= 50 else 1.0
            pos = [v for v in vals if v > 0] or vals
            msrp = None
            mag = [abs(v) for v in vals if v]  # "$49,007.00 ($13013) $35,994.00": the discount printed as a negative
            if len(pos) < 3 and len(mag) >= 3 and mag[0] > mag[2] and abs(mag[0] - mag[1] - mag[2]) <= 1:
                pos = mag
            if len(pos) >= 3 and pos[0] > pos[2] and abs(pos[0] - pos[1] - pos[2]) <= 1:
                # list price, discount, net price ("$111,919.96 $24,969.96 $86,950.00"): the net price is what is paid
                msrp, unit = pos[0], pos[2]
                amount = pos[3] if len(pos) >= 4 and abs(pos[3] - qty * unit) <= 1 else round(unit * qty, 2)
                out.line_discounts = round(out.line_discounts + pos[1] * qty, 2)
            elif len(pos) >= 3 and pos[0] > pos[1] and abs(pos[2] - qty * pos[1]) <= 1 and abs(pos[2] - qty * pos[0]) > 1:
                # list price, discounted price, extended ("$110,657.71 $105,240.23 $105,240.23"): the discounted
                # price is what is paid
                msrp, unit, amount = pos[0], pos[1], pos[2]
            elif cash_finance and len(pos) >= 2:
                if len(pos) >= 3:
                    msrp, unit = pos[0], pos[1]
                else:
                    unit = pos[0]
                amount = round(unit * qty, 2)
            elif (has_msrp or two_price) and len(pos) >= 3:
                msrp, unit, amount = pos[0], pos[1], pos[2]
            elif two_price and len(pos) == 2 and pos[1] <= pos[0]:
                msrp, unit = pos[0], pos[1]
                amount = round(unit * qty, 2)
            else:
                unit = pos[0]
                amount = pos[1] if len(pos) >= 2 and abs(pos[1] - qty * unit) <= 1 else round(unit * qty, 2)
            fee_line = fees_as_items and FEE.search(line)
            models = machine_models(" ".join([desc] + ([] if borrowed or fee_line else pending[-4:])))
            if models and current is not None and starts_with_attachment_code(line):
                # "1 K7174 74 GENERAL PURPOSE BUCKET/R530/R630": an attachment item code; the models it names
                # are the machines it fits, not a new machine
                models = []
            if models and not borrowed and models[0] not in desc.upper():
                model_line = next((p for p in reversed(pending) if models[0] in p.upper()), "")
                desc = f"{_clean_desc(model_line)} {desc}".strip()
            if models:  # a machine: new line item
                current = LineItem(description=desc or models[0], model=models[0], quantity=qty, unit_price=unit,
                                   base_price=unit, msrp=msrp, amount=amount)
                out.items.append(current)
                cont_target, cont_left = current, 4
                options_budget = 14
                needs_desc = current if not desc else None
            elif current is not None and amount == 0 and desc and re.search(r"[A-Za-z]{3}", desc):
                # A $0.00 line (included coupler, telematics harness, no-charge warranty) is still an option
                current.options.append(OptionItem(name=desc, price=0.0))
                extend_option = 2
            elif amount and abs(amount) > 0:  # priced attachment / accessory
                if current is not None:
                    opt = OptionItem(name=desc or "Attachment", price=amount)
                    current.options.append(opt)
                    cont_target, cont_left = opt, 4
                    needs_desc = opt if not desc else None
                    extend_option = 2 if desc else 0
                    current.amount = round((current.amount or 0) + amount, 2)
                    current.unit_price = round((current.base_price or 0) + sum(o.price or 0 for o in current.options), 2)
                    options_budget = max(options_budget, 6)
                else:
                    item = LineItem(description=desc or None, quantity=qty, unit_price=unit, msrp=msrp, amount=amount)
                    out.items.append(item)
                    needs_desc = item if not desc else None
            pending = []
            continue
        # unpriced line
        if FINANCE.search(line) and not machine_models(line):
            continue
        if fees_as_items and table_seen and (mm := machine_models(line)) and not TOTALISH.search(line):
            # The machine a freight bill hauls ("12000 lbs SVL97-3 Skid Steer"): a line of its own, without a price
            desc = re.sub(r"^\s*(?:[lI]bs?|kgs?|pounds)\b\.?\s*", "", _clean_desc(line), flags=re.I)
            out.items.append(LineItem(description=desc or mm[0], model=mm[0], quantity=1.0))
            pending = []
            continue
        if needs_desc is not None and re.search(r"[A-Za-z]{3}", line) and not NOISE_OPTION.match(line):
            text = _clean_desc(line)
            if isinstance(needs_desc, OptionItem):
                needs_desc.name = text
                extend_option = 1
            else:
                needs_desc.description = text
                if (mm := machine_models(line)) and not needs_desc.model:
                    needs_desc.model = mm[0]
                    if needs_desc.base_price is None:
                        needs_desc.base_price = needs_desc.unit_price
                    current, options_budget = needs_desc, 14  # it was a machine after all
            needs_desc = None
            continue
        if current is not None and (mm := machine_models(line)) and current.model and mm[0].startswith(current.model) and len(mm[0]) > len(current.model):
            current.model = mm[0]  # a fuller spelling of the same model on the next line
            current.description = _clean_desc(line)
            continue
        if cont_target is not None and cont_left > 0 and is_wrapped_description(line):
            # A priced table line whose description wraps: "COMPACT TRACK LOADER BASIC UNIT With:" then
            # "15.8" Rubber Tracks, A/C ROPS/FOPS Cab". The wrapped text describes that line; it is not an option.
            text = SERIAL_TAIL.sub("", _clean_desc(line)).strip(" ,;-")
            if text:
                if isinstance(cont_target, OptionItem):
                    cont_target.name = (cont_target.name + " " + text)[:160]
                else:
                    cont_target.description = ((cont_target.description or "") + " " + text).strip()[:300]
            cont_left -= 1
            continue
        cont_target = None if not SERIAL.search(line) else cont_target
        if current is not None and current.options and current.options[-1].price is not None and re.match(r"^[a-z]{2,4} - ", line):
            current.options[-1].name += " " + line.split(" - ", 1)[1][:80]  # description of the attachment just above
            continue
        if extend_option and current is not None and current.options and not NOISE_OPTION.match(line) and not SERIAL.search(line) \
                and len(line) < 60 and re.search(r"[A-Za-z]{3}", line):
            current.options[-1].name = (current.options[-1].name + " " + _clean_desc(line))[:160]
            extend_option -= 1
            continue
        extend_option = 0
        if current is not None and options_budget > 0 and not LEGAL.search(line) and not TOTALISH.search(line):
            names = _option_names(line)
            if names and not (current.model and all(current.model in n for n in names)):
                current.options.extend(OptionItem(name=n) for n in names if n.upper() != (current.description or "").upper())
                options_budget -= 1
                continue
        if current is not None:
            options_budget = max(0, options_budget - 1)
        pending.append(line)
        pending = pending[-4:]
    return out


def parse_charges(lines: list[str]) -> dict:
    """Fees, trade-in and incentives anywhere in the document; one value per distinct label."""
    seen: dict[tuple[str, str, float], float] = {}
    norm = [normalize_dashes(raw) for raw in lines]
    for i, line in enumerate(norm):
        for kind, rx in (("fees", FEE), ("trade_in", TRADE), ("incentives", INCENTIVE)):
            m = rx.search(line)
            if not m:
                continue
            if kind == "incentives" and re.search(r"not\s+included", line, re.I):
                break  # "Cash Incentive $3500 not included in price" is a note, not a deduction
            vals = money_values(line[m.end():])[:1]
            if not vals and re.match(r"^\s*[-(]?\s*\$", line):  # "$500 Doc fee", "-$12,119 KTT Discount"
                vals = money_values(line[:m.start()])[-1:]
            if not vals and kind == "trade_in":
                vals = money_values(line)[-1:]
            if not vals and i + 1 < len(norm) and not re.search(r"[A-Za-z]{3}", MONEY.sub("", norm[i + 1])):
                vals = money_values(norm[i + 1])[:1]  # label alone on its line, amounts on the next
            if vals and abs(vals[0]) > 0:
                # same label + same amount = a summary repeated on another page; different amounts all count
                seen[(kind, re.sub(r"\W+", "", m.group(0).lower()), round(abs(vals[0]), 2))] = abs(vals[0])
            break
    out = {"fees": 0.0, "trade_in": 0.0, "incentives": 0.0}
    # "Total Adjustments: ($2,800.00)" sums the discount lines above it: use it instead of adding them again
    adj = [v for (kind, label, _a), v in seen.items() if kind == "incentives" and label.startswith("totaladjustment")]
    if adj:
        seen = {k: v for k, v in seen.items() if k[0] != "incentives"}
        out["incentives"] = adj[0]
    for (kind, _label, _amount), v in seen.items():
        out[kind] = round(out[kind] + v, 2)
    return out


TOTAL_LABELS = {  # field -> label patterns in priority order (most specific first); first pattern with a hit wins
    "total": [r"invoice\s+total", r"quote\s+total", r"sales\s*order\s*total", r"total\s*sale\b(?!\s*price)", r"total\s+net\s+sale\s+price", r"grand\s*total",
              # the deal price before down payment / payoff (TOTAL AMOUNT DUE on these forms is after them)
              r"total\s*cash\s*price", r"total\s*delivered\s*price", r"total\s*purchase\s*price", r"after\s*tax\s*balance",
              r"total\s*price\s*w/?\s*tax", r"total\s*sales?\s*price\s*w/?\s*tax", r"finance\s+subtotal",
              r"cash\s*sub-?\s?total", r"total\s*amount(?!\s*financed)", r"total\s*due", r"\$[\d,.]+\s+total\s*$",
              r"\btotal\s*:(?=\s*\$)", r"^\s*total(?=\s*\$)", r"(?<!sub)(?<!sub\s)(?<!discount\s)\btotal(?=\s*\$)",
              r"(?<!sub)(?<!sub\s)(?<!discount\s)\btotal\s*price(?!\s*\(before)",
              r"(?<!sub)(?<!sub\s)(?<!discount\s)(?<!trade\sin\s)\btotal\s*$"],  # "... TOTAL" with the amounts on the next line
    "subtotal": [r"(?<!finance\s)(?<!cash\s)(?<!cash)(?<!discount\s)\bsub[\s-]?total(?!\s+of)", r"\$[\d,.]+\s+subtotal\s*$", r"total\s*selling\s*price",
                 r"kubota\s+total\s+sale\s+price", r"total\s+sale\s+price", r"equipment\s*total", r"total\s+equipment\s+price",
                 r"total\s+of\s+(?:new\s+|used\s+)?equipment", r"sales\s+price\s+total"],
    "tax_total": [r"total\s+tax", r"\$[\d,.]+\s+sales\s+tax\s*$", r"sales\s+tax", r"net\s+taxes(?:\s+due)?", r"state\s+tax",
                  r"\btax\s*:", r"^\s*tax\b"],
}


PLAIN_AFTER_LABEL = re.compile(r"^\s*[:\-]?\s*(\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+\.\d{2})\b")


QUOTE_TOOL_SUMMARY = re.compile(r"purchase\s+type\s+sub-?\s?total.*incentives", re.I)


def quote_tool_summary(lines: list[str]) -> dict:
    """Kubota's quote tool ends with "Purchase Type | Sub-Total | Incentives | Total After Incentives | Est. Taxes /
    Total ..." and a Cash row: "Cash $75,000.00 ($5,000.00) $70,000.00 $5,437.50 / $75,437.50". The team's Subtotal
    is the total after incentives, their Discount the incentives."""
    for i, ln in enumerate(lines):
        if not QUOTE_TOOL_SUMMARY.search(ln):
            continue
        for row in lines[i + 1:i + 6]:
            if not re.match(r"^\s*cash\b", row, re.I):
                continue
            v = money_values(row)
            if len(v) < 3 or not v[0] or abs(abs(v[0]) - abs(v[1]) - abs(v[2])) > 1:
                return {}
            out = {"list_subtotal": abs(v[0]), "discount_total": abs(v[1]), "subtotal": abs(v[2])}
            if len(v) >= 4:
                out["tax_total"] = abs(v[3])
            if len(v) >= 5:
                out["total"] = abs(v[4])
            return out
    return {}


# ---------- two-column "TRANSACTION SUMMARY" (Crystal Tractor's dealer system) ----------
LABELLED_AMOUNT = re.compile(r"([A-Z][A-Z0-9 ,&./'-]*?(?:\(\d\))?)\s*(\(?)\$\s?(\d{1,3}(?:,\d{3})*\.\d{2})\)?")
SUMMARY_KIND = [  # label words -> what the amount is (first match wins)
    (r"dealer\s+price\s+of\s+all", "list"), (r"line\s+item\s+discount|discount|rebate", "discount"),
    (r"selling\s+price", "net"), (r"trade\s+payoff|payoff", "payoff"), (r"trade\s+value|trade\s+allowance", "trade"),
    (r"sub\s*total", "subtotal"), (r"total\s+due", "total"),
    (r"orange\s+protection|warranty|protection\s+plan|maintenance\s+plan", "option"),
    (r"sales\s+tax|county\s+tax|stamp\s+tax|\btax\b", "tax"), (r"fee|freight|title|dmv", "fee"),
]


def transaction_summary(lines: list[str]) -> dict:
    """Crystal Tractor's page-2 summary, two columns per line: "DEALER PRICE OF ALL EQUIPMENT $90,669.05 SUB TOTAL
    $74,849.00", "LINE ITEM DISCOUNT ($18,519.05) TIRE FEE", ... "TOTAL DUE FROM CUSTOMER ..." with the amount at the
    end of the next line. The team's subtotal is the net price plus protection plans (an option); tax / fee is every
    fee and tax; the total is the amount due."""
    start = next((i for i, ln in enumerate(lines) if re.search(r"transaction\s+summary", ln, re.I)), None)
    if start is None or not any(re.search(r"selling\s+price,?\s+net", ln, re.I) for ln in lines[start:]):
        return {}
    out = {"discount": 0.0, "tax": 0.0, "fee": 0.0, "options": []}
    seen_sub = False
    for i, ln in enumerate(lines[start + 1:start + 30], start + 1):
        if re.search(r"total\s+due\s+from\s+customer", ln, re.I):
            nxt = " ".join(lines[i:i + 2])
            vals = money_values(nxt)
            if vals:
                out["total"] = abs(vals[-1])
            break
        for m in LABELLED_AMOUNT.finditer(ln.upper()):
            label, v = m.group(1).strip(" ,"), float(m.group(3).replace(",", ""))
            # the amount belongs to the label nearest it: "TRADE PAYOFF DOC STAMP TAX $254.10" is the stamp tax
            hits = [(mm.end(), -n, k) for n, (pat, k) in enumerate(SUMMARY_KIND) for mm in re.finditer(pat, label, re.I)]
            kind = max(hits)[2] if hits else None
            if kind in ("discount", "tax", "fee"):
                out[kind] = round(out[kind] + v, 2)
            elif kind == "option":
                out["options"].append((label.title(), v))
            elif kind == "subtotal":
                seen_sub = True
                out.setdefault("printed_subtotal", v)
            elif kind:
                out[kind] = v
    if "net" not in out or "total" not in out or not seen_sub:
        return {}
    # the team reports the printed SUB TOTAL (net + protection + doc / set-up fees, after any trade-in)
    out["subtotal"] = out.get("printed_subtotal") or round(out["net"] + sum(v for _n, v in out["options"]), 2)
    if out.get("trade"):
        out["total"] = None  # "Total due from customer" is after the trade-in: no pre-trade total is printed
    return out


SPACE_DECIMAL = re.compile(r"(\$\s?\d{1,3}(?:,?\d{3})+) (\d{2})\s*$")  # "$ 85078 13" at a line's end: the point was lost


def parse_totals(lines: list[str]) -> dict:
    found: dict = {}
    norm = [SPACE_DECIMAL.sub(r"\1.\2", dollars(normalize_dashes(raw))) for raw in lines]
    for fld, patterns in TOTAL_LABELS.items():
        for pat in patterns:
            v = _first_value(norm, pat, fld)
            if v:
                found[fld] = v
                break
    return found


def _next_amount(lines: list[str], line: str) -> float | None:
    i = lines.index(line)
    if i + 1 < len(lines):
        nxt = lines[i + 1].strip()
        vals = money_values(nxt)
        if len(vals) == 1 and not re.search(r"[A-Za-z]{3}", nxt):
            return vals[0]
        if len(vals) in (2, 3) and not re.search(r"[A-Za-z]", nxt):
            # a Cash / Finance column pair under the label ("$0.00 $67,710.00"): the first price that isn't zero
            return next((v for v in vals if v and v > 0), None)
    return None


def _first_value(lines: list[str], pat: str, fld: str) -> float | None:
    for line in lines:
        m = re.search(pat, line, re.I)
        if not m:
            continue
        after = [v for v in money_values(line[m.end():]) if v is not None]
        if fld == "tax_total" and after:
            gap = line[m.end():line.find("$", m.end()) if "$" in line[m.end():] else m.end()]
            if re.search(r"[A-Za-z]{4,}", re.sub(r"(?i)\b(rate|state|county|city|local|exempt|amount|total)\b", "", gap)):
                continue  # "SALES TAX TO BE APPLIED ON ALL PURCHASES. Equipment $91471.00": prose, the amount is another's
        inside = money_values(m.group(0))
        plain = PLAIN_AFTER_LABEL.match(line[m.end():])
        if inside:
            v = inside[-1]  # "$45,244.96 Subtotal"
        elif after:
            v = after[-1] if fld == "tax_total" and len(after) > 1 and after[0] < 1 else after[0]  # "$0.06 $4,248.00"
        elif plain:  # "Quote Total: 81470.00" (no currency symbol)
            v = float(plain.group(1).replace(",", ""))
        elif fld == "total" and not re.search(r"\d", line[m.end():]) and (nxt := _next_amount(lines, line)):
            v = nxt  # "Total Sale -" with the amount alone on the next line
        else:
            continue
        if v and v > 0:
            return v
    return None


# ---------- dealer (vendor) name ----------
DEALERISH = re.compile(r"\b(kubota|tractors?|equipment|implements?|machinery|farm\w*|power\w*|ag\b|agri\w*|rentals?|motors?|"
                       r"outdoor|turf|inc\.?|llc|l\.l\.c\.|co\.|company|corp\.?|supply)\b", re.I)
LABELISH = re.compile(r"(quoted\s+by|^\s*for\s*:|ship\s+to|bill\s+to|sold\s+to|remit|^\s*page\b|prepared\s+by|purchaser|"
                      r"customer|i\s*n\s*v\s*o\s*i\s*c\s*e|invoice\s*#|^\s*date|phone|fax|cell|www\.|@|quote\s*(?:id|number|#|:)|"
                      r"sales\s+agreement|salesperson|salesman|sold\s+by|^\s*name\s*:|we\s+are\s+pleased|kubota\s+credit|docusign|"
                      r"insurance|payment|financ|estimated|includes|indicate|stock\s*#|item\s+number|trade|\$|\bmodel\b|serial)", re.I)
NOT_DEALER_SITES = re.compile(r"(cdkglobal|docusign|kubotausa|kubotacredit|kubota\.com|adobe|google|microsoft|intuit|quickbooks)", re.I)
NOT_NAME_WORDS = {"quote", "final", "invoice", "target", "funds", "request", "cash", "price", "finance", "docs", "copy"}


def _decamel(token: str) -> str:
    t = re.sub(r"(?<=[a-z])of(?=[A-Z])", " of ", token)
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t).strip()


def _domain_name(domain: str) -> str:
    core = re.sub(r"^www\.", "", domain.lower()).split(".")[0]
    return " ".join(w.capitalize() for w in re.split(r"[-_]", core) if w)


QUOTE_TOOL_HEADER = re.compile(r"ship\s*to\s+kubota\s+dealer\s+bill\s*to", re.I)


def quote_tool_parties(lines: list[str]) -> tuple[str | None, str | None]:
    """Kubota's quote tool prints "Ship To | Kubota Dealer | Bill To", then one row: the customer, the dealer, the
    dealer's contact, the customer again ("STEVE SMITH Outdoor Power Source, Inc. Taylor Meals STEVE SMITH").
    Returns (dealer, customer)."""
    for i, ln in enumerate(lines[:14]):
        if QUOTE_TOOL_HEADER.search(ln) and i + 1 < len(lines):
            words = lines[i + 1].split()
            if len(words) == 4:  # squashed words: "LoranFortik KubotaofOmaha GeorgeMcLain LoranFortik"
                return _decamel(words[1]), _decamel(words[0])
            for n in range(len(words) // 2, 0, -1):
                if words[:n] == words[-n:]:
                    middle = words[n:-n]
                    dealer = " ".join(middle[:-2]) if len(middle) >= 3 else None  # the contact is "First Last"
                    return dealer, " ".join(words[:n])
            return None, None
    return None, None


def dealer_name(lines: list[str], filename: str = "") -> str | None:
    """The selling dealer's name, or None when it only appears in a logo (then: escalate / review)."""
    head = lines[:14]
    # customer names often appear in the file name ("RYAN ANDERSON.pdf"): never take those as the dealer
    file_words = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", filename) if not DEALERISH.search(w)} - NOT_NAME_WORDS
    # Kubota quote tool: "Ship To Kubota Dealer Bill To" then "<customer> <DealerName> <contact> <customer>"
    for i, ln in enumerate(head):
        if QUOTE_TOOL_HEADER.search(ln):
            dealer, _customer = quote_tool_parties(lines)
            first = re.match(r"^\s*(.+?)\s*quote\s*number\s*:", lines[0], re.I)  # "<Dealer> Quote Number: 1050690"
            if dealer:
                return dealer.strip(" ,")
            if first and re.search(r"[A-Za-z]{3}", first.group(1)):
                return _decamel(first.group(1).strip())
    sites = [m.group(1) for ln in lines[:40] for m in re.finditer(r"\b(?:www\.)([a-z0-9-]+\.[a-z.]{2,6})", ln, re.I)]
    sites += [m.group(1) for ln in lines[:40] for m in re.finditer(r"\b([a-z0-9-]+\.(?:com|net))\b", ln, re.I)
              if not re.search(r"@", ln[max(0, m.start() - 1):m.start()])]
    sites = [d for d in sites if not NOT_DEALER_SITES.search(d)]
    candidates = []
    for ln in head:
        clean = re.sub(r"\s+(quotation|quote|tax\s+invoice|invoice|sales\s+agreement.*)$", "", ln.strip(), flags=re.I).strip(" ,")
        words = re.findall(r"[A-Za-z]{4,}", clean)
        half = len(clean) // 2
        repeated = len(clean) > 10 and clean[:half].strip().lower() == clean[half:].strip().lower()  # bill-to/ship-to side by side
        if (DEALERISH.search(clean) and not LABELISH.search(clean) and not re.match(r"^\s*\d", clean)
                and 3 < len(clean) < 60 and not re.search(r"\d{3}[-) ]\d{3}", clean) and not machine_models(clean)
                and not repeated and not any(w.lower() in file_words for w in words)):
            candidates.append(clean)
    if sites:
        site_words = {w for d in sites for w in re.split(r"[-_.]", d.lower().split(".")[0]) if len(w) >= 4}
        site_cores = {d.lower().split(".")[0].replace("-", "") for d in sites}
        for c in candidates:
            squashed = re.sub(r"[^a-z]", "", c.lower())
            if any(w in squashed for w in site_words) or any(core.startswith(squashed[:6]) for core in site_cores if len(squashed) >= 6):
                return c
        return _domain_name(sites[0])  # the dealer's own website beats an unmatched name-like line
    return candidates[0] if candidates else None


# ---------- customer ----------
CUSTOMER_LABEL = tuning.pattern(
    "customer_label", "Customer labels", "Labels printed before the customer's name (Customer:, Sold To:). Read by the rules engine.",
    r"\b(?:", [r"customer\s*name", r"customer", r"sold\s*to", r"bill\s*to\s*name\s*\d?", r"bill(?:ed)?\s*to",
               r"purchaser(?:'s)?\s*(?:full\s*)?name", r"purchaser", r"buyer", r"quotation\s+for", r"quote\s+for",
               r"(?<![a-z]\s)(?<![a-z])name", r"(?<![a-z]\s)(?<![a-z])for"],  # "Name: John Bass", "FOR: CURTIS CULPEPPER"
    r")\s*[:#]\s*", re.I)
NEXT_LABEL = re.compile(r"\s{2,}|\b(?:contact|date|phone|cell|email|e-mail|quote|salesperson|salesman|address|acct|account|"
                        r"po\s*#|cust(?:omer)?\s*(?:#|no)|ship\s*to|deliver)\b\s*[:#]?", re.I)


def customer_name(lines: list[str]) -> str | None:
    """The customer from a labelled field: "Customer Name: SAMPLE FARMS LLC  Contact: ...", "Sold To: ..."."""
    _dealer, tool_customer = quote_tool_parties(lines)
    if tool_customer:
        return tool_customer
    for i, line in enumerate(lines[:60]):
        m = CUSTOMER_LABEL.search(line)
        if not m:
            continue
        rest = line[m.end():]
        cut = NEXT_LABEL.search(rest)
        value = (rest[:cut.start()] if cut else rest).strip(" :-|,")
        if not re.search(r"[A-Za-z]{2}", value) and i + 1 < len(lines):
            nxt = lines[i + 1]
            cut = NEXT_LABEL.search(nxt)
            value = (nxt[:cut.start()] if cut else nxt).strip(" :-|,")
        if re.search(r"[A-Za-z]{2}", value) and not re.search(r"\d{4,}", value) and len(value) <= 80 \
                and not re.match(r"(?i)(signature|number|no\.?|#|information)\b", value):
            return value
    if lines and re.match(r"(?i)^\s*date:.*expiration\s+date:.*reference\s+number", lines[0]) and len(lines) > 2:
        # "Date: ... Expiration Date: ... Reference Number:", the dealer, then "<CUSTOMER> <street address>"
        value = re.split(r"\s+\d+\s", lines[2] + " ", maxsplit=1)[0].strip(" ,")
        if re.search(r"[A-Za-z]{3}", value) and not LABELISH_VALUE.search(value):
            return value
    for line in lines[:20]:  # "Quote: 9083.01 RICK BLEY ~ Customer: 45875": the name between quote no. and account
        m = re.search(r"(?i)\bquote:\s*[\d.]+\s+(?P<v>[A-Za-z][A-Za-z .,&'-]{2,50}?)\s*[~|-]?\s*customer:\s*\d+", line)
        if m:
            return m.group("v").strip(" ,~")
    for i, line in enumerate(lines[:30]):  # dealer systems print "ACCOUNT PHONE DOC#" with the customer below it
        if ACCOUNT_PHONE_DOC.match(line) and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if re.match(r"^[A-Za-z][A-Za-z.&,'() -]{2,60}$", nxt) and not LABELISH_VALUE.search(nxt) \
                    and not re.search(r"(?i)\b(ship|via|purchase|order|same\s+as)\b", nxt):
                return nxt
    for line in lines[:40]:  # labels without a colon, and a name followed by its account number
        m = UNLABELLED_CUSTOMER.match(line) or NAME_THEN_ACCOUNT.match(line)
        if m:
            value = m.group("v").strip(" :-|,")
            if re.search(r"[A-Za-z]{2}", value) and not LABELISH_VALUE.search(value):
                return value
    return None


# "Customer E&E Towing and Recovery Date 1/8/2026", "Name Nowak Equipment Date 5/19/2026": a label at the line's
# start with no colon; the name runs to the next label
UNLABELLED_CUSTOMER = re.compile(r"^\s*(?:customer|name)\s+(?!name\b|number\b|no\b|signature\b|#)(?P<v>[A-Za-z0-9&][^:]{1,60}?)"
                                 r"\s+(?:date|address|phone|cell|email|all\s+quotes|quote|contact)\b", re.I)
# "LEVI THOMAS (50719) Ship To:": the customer, then their account number in brackets
NAME_THEN_ACCOUNT = re.compile(r"^\s*(?P<v>[A-Za-z][A-Za-z.&,' -]{2,60}?)\s*\(\d{4,}\)\s*ship\s*to\b", re.I)
ACCOUNT_PHONE_DOC = re.compile(r"^\s*[A-Z]{2,8}\d{2,4}\s+\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\s+[A-Z]*\d{4,}\s*$")  # SWEE001 6158920599 Q00453
LABELISH_VALUE = re.compile(r"(?i)\b(signature|quote|invoice|page|total|price|kubota\s+dealer)\b")
