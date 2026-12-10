"""The client's pricing view of a quote (Field List and Net Selling Price Rules).

Added on top of the existing extraction, which it does not change:

* at extraction time (`enrich`, needs the document text): the client's document type, every discount with who
  funds it and the program / bulletin number, every fee and tax with its category, trade payoff and trade make /
  model, cash vs. finance, the finance program code and a competitor mentioned;
* at export time (`calculate`, from the stored data, so a reviewer's corrections count): line types, units split
  out of multi-unit lines, Net Selling Price, the version including dealer fees, the out-the-door price and a
  quality state for every critical field.

Net Selling Price = machine + purchased attachments - all discounts (dealer, Kubota, unclear). Finance-rate
programs, warranties, fees, taxes, insurance, trade-in, payoff and down payment are left out.
Out-the-door = Net Selling Price + purchased extended warranty + dealer fees + card fees + government fees and
taxes. Insurance, trade-in, payoff and down payment are left out.
"""
from __future__ import annotations

import re

AMOUNT = re.compile(r"\(?-?\$?\s?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?\)?|\(?-?\$?\s?\d+\.\d{2}\)?|\(?-?\$\s?\d+\)?")


def _amount(tok: str) -> float | None:
    try:
        return abs(float(re.sub(r"[^\d.]", "", tok)))
    except ValueError:
        return None


def _lines_with_amounts(text: str):
    """(label, amount) for each line ending in an amount: the label is the words before the last amount."""
    for raw in (text or "").splitlines():
        line = raw.strip()
        found = [m for m in AMOUNT.finditer(line) if not line[m.end():m.end() + 2].lstrip().startswith("%")]
        if not found or len(found) > 3:
            continue
        last = found[-1]
        label = re.sub(r"\s+", " ", line[:last.start()]).strip(" :.-–=|$*")
        if len(label) > 40:  # a paragraph ran into the label ("... AS WELL AS ANY Tax"): keep its tail
            label = " ".join(label.split()[-5:])
        value = _amount(last.group(0))
        if label and value and re.search(r"[A-Za-z]{3}", label) and value < 5_000_000:
            yield label[:160], value


# ---------- document type ----------
# The keyword rule: each category's words are editable on the settings page (Document type). A title near the top
# decides; otherwise the AI's reading of the document's kind; otherwise the words anywhere on the page.
from app import tuning as _tuning  # noqa: E402

_P = r"\b(?:", r")\b"
DOC_TAX_CERT = _tuning.pattern(
    "doc_type_tax_certificate", "Document type: tax-exemption certificate", "Words that mark a tax-exemption certificate "
    "(Other: excluded from prices).", _P[0], [r"tax[\s-]*exempt(?:ion)?\s+certificate", r"exemption\s+certificate",
                                              r"certificate\s+of\s+exemption", r"resale\s+certificate"], _P[1], re.I)
DOC_CREDIT = _tuning.pattern(
    "doc_type_credit_contract", "Document type: credit contract", "Words that mark a credit contract or application "
    "(Other: excluded from prices).", _P[0], [r"retail\s+installment\s+(?:sale\s+)?contract", r"credit\s+application",
                                              r"security\s+agreement", r"promissory\s+note", r"loan\s+agreement"], _P[1], re.I)
DOC_ID = _tuning.pattern(
    "doc_type_id", "Document type: customer ID", "Words that mark a customer ID (Other: excluded from prices).",
    _P[0], [r"driver'?s?\s+licen[cs]e", r"identification\s+card"], _P[1], re.I)
DOC_BILL_OF_SALE = _tuning.pattern(
    "doc_type_bill_of_sale", "Document type: bill of sale", "Title words of a bill of sale.", _P[0],
    [r"bill\s+of\s+sale"], _P[1], re.I)
DOC_SALES_ORDER = _tuning.pattern(
    "doc_type_sales_order", "Document type: sales order", "Title words of a sales order, purchase order or invoice.",
    _P[0], [r"sales?\s+order", r"purchase\s+order", r"purchase\s+agreement", r"sales\s+agreement", r"retail\s+order",
            r"order\s+form", r"invoice", r"unit\s+sale"], _P[1], re.I)
DOC_QUOTE = _tuning.pattern(
    "doc_type_quote", "Document type: quote", "Title words of a quote.", _P[0],
    [r"quot(?:e|ation)", r"proposal", r"estimate", r"price\s+sheet"], _P[1], re.I)
OTHER_DOCS = [(DOC_TAX_CERT, "Other (tax-exemption certificate)"), (DOC_CREDIT, "Other (credit contract)"),
              (DOC_ID, "Other (ID)")]
TITLES = [(DOC_BILL_OF_SALE, "Bill of sale"), (DOC_SALES_ORDER, "Sales order"), (DOC_QUOTE, "Quote")]
DOC_TYPE_PATTERNS = ["doc_type_quote", "doc_type_bill_of_sale", "doc_type_sales_order", "doc_type_credit_contract",
                     "doc_type_tax_certificate", "doc_type_id"]
PRICED = re.compile(r"\$\s?\d{1,3}(?:,\d{3})+")
AI_KIND = {"quote": "Quote", "sales_order": "Sales order", "invoice": "Sales order", "purchase_order": "Sales order",
           "sale_contract": "Sales order", "bill_of_sale": "Bill of sale", "credit_application": "Other (credit contract)",
           "finance": "Other (credit contract)", "warranty": "Other", "terms": "Other", "other": "Other"}


def client_document_type(text: str, doc_type: str | None = None, ai_kind: str | None = None) -> str:
    """Quote, Bill of sale, Sales order, or Other (credit contract, tax-exemption certificate, ID)."""
    head = "\n".join((text or "").splitlines()[:20])
    priced = len(PRICED.findall(text or "")) >= 2
    for rx, kind in OTHER_DOCS:
        if rx.search(head) or (rx.search(text or "") and not priced):
            return kind
    for rx, kind in TITLES:
        if rx.search(head):
            return kind
    if ai_kind in AI_KIND:  # no title near the top: the AI's reading, when the AI read the quote
        return AI_KIND[ai_kind]
    for rx, kind in TITLES:
        if rx.search(text or ""):
            return kind
    return {"quotation": "Quote", "quote": "Quote", "invoice": "Sales order", "purchase_order": "Sales order"}.get(
        str(doc_type or "").lower(), "Other")


# ---------- discounts ----------
PROGRAM_NO = re.compile(
    r"\b((?:DSB|RFB|ASB|PSB|FSB|CSB|SB)[-\s]?20\d{2}[-\s]?[A-Z]?\d{1,4}(?:[-\s]?[A-Z]\d{1,2})*(?:\s+R\d+)?(?:\s+CIR)?)\b"
    r"|\b(Target\s+Funds?)\b", re.I)
FINANCE_CODE = re.compile(r"\b(RFB[-\s]?20\d{2}[-\s]?[A-Z]?\d{1,4}(?:[-\s]?R\d+)?)\b", re.I)
DISCOUNT_WORDS = re.compile(r"(?i)\b(discount|disc\.?|rebate|savings|incentive|promo(?:tion|tional)?|program|cir\b|"
                            r"target\s+funds?|dsb[-\s]?\d|allowance\s+off|instant\s+rebate|manager'?s\s+special|loyalty|"
                            r"price\s+reduction|cash\s+back)\b")
NOT_A_DISCOUNT = re.compile(r"(?i)\b(trade|payoff|pay-off|down\s*payment|deposit|insurance|warranty|tax|"
                            r"before|after|list\s+price|sale\s+price|financed|amount\s+financed|subtotal)\b")
TOTAL_LINE = re.compile(r"(?i)\btotal\b")
KUBOTA_FUNDED = re.compile(r"(?i)\b(kubota|kcc|dsb[-\s]?\d|cir\b|target\s+funds?|factory|manufacturer|mfr|oem|"
                           r"program|bulletin|instant\s+rebate|kubota\s+rebate)\b")
DEALER_FUNDED = re.compile(r"(?i)\b(dealer|line\s+item|customer\s+discount|loyalty|manager'?s?\s+special|store|"
                           r"house|our\s+discount|additional\s+discount|special\s+discount)\b")
FINANCE_RATE = re.compile(r"(?i)\b(financ\w*|rfb[-\s]?\d|apr|rate\s+buy[-\s]?down|low[-\s]rate|0\s*%|promo\s+rate)\b")
MULTI_UNIT = re.compile(r"(?i)\b(multi[-\s]?unit|package|fleet|bundle|volume)\b")


def classify_discount(label: str, dealer_name: str | None = None) -> dict:
    """Who funds a discount and what kind it is. A label naming Kubota and the dealer ("Kubota/Creel Tractor
    Discount") is Unclear, never guessed. CIR is a Kubota program even when it mentions a rate."""
    text = label or ""
    dealer_words = [w for w in re.findall(r"[A-Za-z]{4,}", dealer_name or "")
                    if w.lower() not in {"kubota", "tractor", "tractors", "equipment", "sales", "company", "implement"}]
    names_dealer = bool(DEALER_FUNDED.search(text)) or any(re.search(rf"(?i)\b{re.escape(w)}\b", text) for w in dealer_words)
    names_kubota = bool(KUBOTA_FUNDED.search(text))
    program = PROGRAM_NO.search(text)
    program_no = (program.group(1) or program.group(2)).strip() if program else None
    is_cir = bool(re.search(r"(?i)\bcir\b", text))
    if FINANCE_RATE.search(text) and not is_cir:
        kind, funding = "Finance-rate program", "Kubota" if names_kubota or FINANCE_CODE.search(text) else "Unclear"
    elif names_kubota and names_dealer or re.search(r"(?i)kubota\s*/\s*\w|\w\s*/\s*kubota", text):
        kind, funding = "Unclear", "Unclear"
    elif names_kubota:
        kind, funding = "Kubota program", "Kubota"
    elif MULTI_UNIT.search(text):
        kind, funding = "Multi-unit / package", "Dealer"
    else:
        kind, funding = "Dealer discount", "Dealer"
    return {"funding": funding, "type": kind, "program": program_no}


def _discounts(doc, text: str) -> list[dict]:
    dealer = doc.vendor.name if doc.vendor else None
    rows: list[dict] = []
    for d in doc.deductions or []:  # the AI's itemised reductions
        if d.get("kind") in ("trade_in", "down_payment", "payoff", "deposit"):
            continue
        if d.get("amount"):
            rows.append({"label": d.get("label") or d.get("kind") or "discount", "amount": abs(float(d["amount"]))})
    if not rows:
        seen = set()
        for label, value in _lines_with_amounts(text):
            if not DISCOUNT_WORDS.search(label) or NOT_A_DISCOUNT.search(label) or TOTAL_LINE.search(label):
                continue
            key = (label.lower(), value)
            if key not in seen:
                seen.add(key)
                rows.append({"label": label, "amount": value})
    if not rows and doc.discount_total:
        rows.append({"label": "Discount (total as printed; no label)", "amount": abs(doc.discount_total)})
    prices = {}
    for label, value in _lines_with_amounts(text):
        low = label.lower()
        if re.search(r"\b(list|msrp|retail)\s*price\b", low):
            prices.setdefault("list", value)
        elif re.search(r"\b(sale|selling|your|customer|discounted|net)\s*price\b", low) and "total" not in low:
            prices.setdefault("sale", value)
    netted = round(prices["list"] - prices["sale"], 2) if {"list", "sale"} <= prices.keys() else None
    machines = [li for li in doc.line_items or [] if getattr(li, "model", None)] if hasattr(doc, "line_items") else []
    if "list" in prices and len(machines) == 1 and machines[0].msrp is None and \
            (machines[0].base_price is None or prices["list"] >= machines[0].base_price):
        machines[0].msrp = prices["list"]  # "LIST PRICE: $69,722" printed under the one machine
    for r in rows:
        r.update(classify_discount(r["label"], dealer))
        # "LIST PRICE 69,722 / SALE PRICE 57,646 / DISCOUNT 12,076": the line price is already after it
        r["netted"] = bool(netted and abs(netted - r["amount"]) < 1.0)
        if r["type"] == "Unclear" and "no label" in r["label"]:
            r["funding"] = "Unclear"
        r["nsp"] = "Exclude" if r["type"] == "Finance-rate program" else "Subtract"
    return rows


# ---------- fees and taxes ----------
FEE_CATEGORIES = [  # (pattern, category, in out-the-door)
    (re.compile(r"(?i)\b(card\s+(?:processing\s+)?fee|credit\s+card|convenience\s+fee|processing\s+fee\s*\(?card|surcharge)\b"),
     "Card processing fee", True),
    (re.compile(r"(?i)\b(insurance|ktac|gap\s+coverage|property\s+damage)\b"), "Insurance", False),
    (re.compile(r"(?i)\b(extended\s+warranty|ext\.?\s+warranty|warranty|orange\s+protection|k-?maintenance|"
                r"protection\s+plan|service\s+plan|powertrain\s+coverage)\b"), "Extended warranty", True),
    (re.compile(r"(?i)\b(sales\s+tax|use\s+tax|state\s+tax|county\s+tax|local\s+tax|tax|doc(?:ument)?\s+stamp|ucc|"
                r"title|dmv|registration|tire\s+fee|battery\s+fee|tire|battery|license\s+fee|lien\s+fee)\b"),
     "Government fee & tax", True),
    (re.compile(r"(?i)\b(doc(?:ument(?:ation)?)?\s+fees?|admin(?:istration|istrative)?\s+fees?|processing\s+fees?|dealer\s+fees?|"
                r"set[-\s]?up|setup|freight|assembly|delivery|transport(?:ation)?|prep(?:aration)?|pdi|handling|"
                r"shipping|destination|mileage|haul(?:ing)?)\b"), "Dealer fee", True),
]
DECLINED = re.compile(r"(?i)\b(declined?|waived?|waiver|not\s+purchased|refused|n/?a\b)\b")
NOT_A_FEE = re.compile(r"(?i)\b(total|subtotal|sub-total|before\s+tax|after\s+tax|incl\.?\s+tax|w/\s*tax|with\s+tax|"
                       r"tax\s+exempt|exempt|price|financed|payment|per\s+month|monthly|apr|trade|payoff|due|"
                       r"balance|owed|cash|deposit|down)\b")


def fee_category(label: str) -> tuple[str, bool] | None:
    for rx, cat, otd in FEE_CATEGORIES:
        if rx.search(label or ""):
            return cat, otd
    return None


def _fees(doc, text: str) -> list[dict]:
    rows, seen = [], set()
    for label, value in _lines_with_amounts(text):
        cat = fee_category(label)
        if not cat or NOT_A_FEE.search(re.sub(r"(?i)sales\s+tax|use\s+tax", "", label)):
            continue
        key = (label.lower(), value)
        if key in seen or value <= 0:
            continue
        seen.add(key)
        declined = bool(DECLINED.search(label))
        category, otd = cat
        rows.append({"label": label, "amount": value, "category": category, "declined": declined,
                     "nsp": "Exclude", "otd": "Exclude" if declined or not otd else "Include"})
    if not any(r["category"] == "Government fee & tax" for r in rows) and (doc.tax_total or 0) >= 20:
        rows.append({"label": "Sales tax (as printed)", "amount": doc.tax_total, "category": "Government fee & tax",
                     "declined": False, "nsp": "Exclude", "otd": "Include"})
    itemised = sum(r["amount"] for r in rows if r["category"] in ("Dealer fee", "Card processing fee"))
    same_as_tax = doc.tax_total is not None and abs((doc.other_charges or 0) - doc.tax_total) < 0.01
    if doc.other_charges and not same_as_tax and itemised + 0.01 < doc.other_charges and \
            not any(r["category"] == "Dealer fee" for r in rows):
        rows.append({"label": "Fees (total as printed; not itemised)", "amount": round(doc.other_charges - itemised, 2),
                     "category": "Dealer fee", "declined": False, "nsp": "Exclude", "otd": "Include"})
    return rows


# ---------- salesperson, trade payoff, finance: the default fields' values, or their labels as a fallback ----------
LABEL_FIELDS: list[dict] = [
    {"key": "salesperson", "label": "Salesperson", "type": "text", "level": "quote",
     "labels": [r"sales\s*person", r"salesman", r"sales\s*rep(?:resentative)?", r"sales\s*consultant", r"quoted\s+by",
                r"prepared\s+by"],
     "words": ["Salesperson", "Salesman", "Sales Rep", "Quoted By", "Prepared By"],
     "ai_rule": "The dealership employee who prepared or sold the quote (a person's name, not the dealership)."},
    {"key": "payoff_amount", "label": "Trade payoff", "type": "number", "level": "quote",
     "labels": [r"pay\s*-?\s*off\s*amount", r"trade(?:[\s-]*in)?\s*pay\s*-?\s*off", r"lien\s*pay\s*-?\s*off", r"payoff"],
     "words": ["Payoff Amount", "Trade Payoff", "Lien Payoff"],
     "ai_rule": "Loan payoff owed on the trade-in, added back to the amount due (positive number)."},
    {"key": "amount_financed", "label": "Amount financed", "type": "number", "level": "quote",
     "labels": [r"amount\s*financed", r"amount\s*to\s*(?:be\s*)?financed?"],
     "words": ["Amount Financed", "Amount to Finance"],
     "ai_rule": "The amount financed, when the quote shows financing."},
    {"key": "finance_apr", "label": "Finance APR %", "type": "number", "level": "quote",
     "labels": [r"apr\b", r"annual\s*percentage\s*rate", r"interest\s*rate", r"finance\s*rate"],
     "words": ["APR", "Rate", "Interest Rate"],
     "ai_rule": "The finance rate in percent (0 for a 0% offer), when the quote shows financing."},
    {"key": "finance_term_months", "label": "Finance term (months)", "type": "number", "level": "quote",
     "labels": [r"term\s*\(?(?:in\s*)?months?\)?", r"finance\s*term", r"no\.?\s*of\s*payments"],
     "words": ["Term (months)", "Finance Term", "No. of Payments"],
     "ai_rule": "The finance term in months, when the quote shows financing."},
    {"key": "monthly_payment", "label": "Monthly payment", "type": "number", "level": "quote",
     "labels": [r"monthly\s*payment", r"est(?:imated)?\.?\s*(?:monthly\s*)?payment", r"payment\s*amount"],
     "words": ["Monthly Payment", "Est. Payment", "Payment Amount"],
     "ai_rule": "The monthly payment, when the quote shows financing."},
]
LABEL_ATTR = {"salesperson": "salesperson", "payoff_amount": "trade_payoff", "amount_financed": "amount_financed",
              "finance_apr": "finance_apr", "finance_term_months": "finance_term_months", "monthly_payment": "monthly_payment"}


def _label_fields(doc, text: str) -> None:
    """Salesperson, trade payoff and the finance figures from the words printed before them, unless already read."""
    from app.pipeline import custom

    cf = getattr(doc, "custom_fields", None) or {}
    values = {k: getattr(doc, attr, None) if getattr(doc, attr, None) is not None else cf.get(k)
              for k, attr in LABEL_ATTR.items()}  # the default fields (Settings) first, read by the AI or their labels
    custom._fill_from_labels(LABEL_FIELDS, values, text or "", False)
    for k, attr in LABEL_ATTR.items():
        if getattr(doc, attr, None) is None and values.get(k) is not None:
            setattr(doc, attr, values[k])


# ---------- trade, payment, competitor ----------
BRANDS = (r"john\s+deere|deere|case|bobcat|caterpillar|cat|takeuchi|jcb|new\s+holland|kioti|mahindra|yanmar|"
          r"massey\s+ferguson|massey|ls\s+tractor|volvo|komatsu|hitachi|develon|doosan|gehl|wacker\s+neuson|"
          r"mustang|ditch\s+witch|toro|vermeer|kubota")
TRADE_UNIT = re.compile(rf"(?i)\b((?:19|20)\d{{2}}\s+)?({BRANDS})\s+([A-Z]{{0,4}}\d[\w-]*)")
COMPETITOR_CONTEXT = re.compile(r"(?i)\b(competitor|competition|competing|compared?|vs\.?|versus|beat|match(?:ing)?|"
                                r"their\s+quote|other\s+dealer|quoted\s+by|cross[-\s]?shop)\b")
PAYOFF = re.compile(r"(?i)\b(pay[-\s]?off|amount\s+owed|lien|balance\s+owed|less\s+amount\s+owed)\b")


def _trade(doc, text: str) -> tuple[float | None, str | None]:
    payoff = next((abs(float(d["amount"])) for d in doc.deductions or [] if d.get("kind") == "payoff" and d.get("amount")), None)
    if payoff is None:
        payoff = getattr(doc, "trade_payoff", None)
    if payoff is None:
        for label, value in _lines_with_amounts(text):
            if PAYOFF.search(label) and not TOTAL_LINE.search(label):
                payoff = value
                break
    unit = None
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if re.search(r"(?i)\btrade[-\s]?in\b|\btrade\b", line):
            for near in lines[i:i + 4]:
                m = TRADE_UNIT.search(near)
                if m and not re.search(r"(?i)allowance|value|payoff", near[:m.start()]):
                    unit = re.sub(r"\s+", " ", m.group(0)).strip()
                    break
        if unit:
            break
    return payoff, unit


def _payment(doc, text: str) -> tuple[str | None, str | None]:
    cf = {k: getattr(doc, k, None) for k in ("amount_financed", "monthly_payment", "finance_apr", "finance_term_months")}
    code = FINANCE_CODE.search(text or "")
    finance = any(v is not None for v in cf.values()) \
        or bool(code) or any((o.get("kind") in ("finance_rate", "payment_plan")) for o in doc.offers or [])
    if re.search(r"(?i)\b(cash\s+(?:price|sale|transaction|deal)|paid\s+in\s+full|cash\s+with\s+order)\b", text or "") and \
            not (cf.get("amount_financed") or cf.get("monthly_payment")):
        kind = "Cash"
    elif finance:
        kind = "Finance"
    else:
        kind = None
    return kind, (re.sub(r"\s+", "-", code.group(1).upper()) if code else None)


def _competitor(text: str) -> str | None:
    for line in (text or "").splitlines():
        if COMPETITOR_CONTEXT.search(line):
            m = TRADE_UNIT.search(line)
            if m and "kubota" not in m.group(2).lower():
                return re.sub(r"\s+", " ", m.group(0)).strip()
    return None


APR = re.compile(r"(?i)\b(?:est\.?\s*)?apr\s*[:=]?\s*(\d{1,2}(?:\.\d{1,3})?)\s*%|(\d{1,2}\.\d{1,3})\s*%\s*apr\b")
TERM = re.compile(r"(?i)\bterm\s*[:=]?\s*(\d{2,3})\s*(?:months?|mos?\.?)\b|\b(\d{2,3})\s*(?:months?|mos?\.?)\s+term\b")
QUOTE_TOOL_ROW = re.compile(r"^\s*(Finance|Cash|Lease)\b(.*)$", re.I | re.M)
MONEY = re.compile(r"\$\s?(?:\d{1,3}(?:,\d{3})*|\d*)\.\d{2}")


def _quote_tool_purchase_options(doc, text: str) -> None:
    """Kubota Quote Tool "Purchase Options" table: Sub-Total, Incentives, Total After Incentives, Est. Taxes,
    Equipment Total, Down Payment, Est. KTAC Insurance, Amount Financed at Rate, at 0%, Est. Monthly Payment."""
    if not re.search(r"(?i)purchase\s+options", text or "") or not re.search(r"(?i)financed\s+at|amount\s+financed|monthly", text or ""):
        return
    for m in QUOTE_TOOL_ROW.finditer(text):
        vals = [_amount(v) or 0.0 for v in MONEY.findall(m.group(2))]
        if len(vals) < 10:
            continue
        sub, incentives, _after, tax, _equip, down, insurance, at_rate, at_zero, monthly = vals[:10]
        doc.payment_type = doc.payment_type or ("Finance" if m.group(1).lower() == "finance" else m.group(1).capitalize())
        # the estimated tax stays in the client's fees (out-the-door), never in tax_total: the printed total excludes it
        if doc.down_payment is None and down:
            doc.down_payment = down
        if getattr(doc, "amount_financed", None) is None and (at_rate or at_zero):
            doc.amount_financed = round(at_rate + at_zero, 2)
        if getattr(doc, "monthly_payment", None) is None and monthly:
            doc.monthly_payment = monthly
        if incentives:
            doc.discounts.append({"label": "Incentives (Kubota Quote Tool)", "amount": incentives, "funding": "Kubota",
                                  "type": "Kubota program", "program": None, "nsp": "Subtract", "netted": False})
        if insurance and not any(f["category"] == "Insurance" for f in doc.fees):
            doc.fees.append({"label": "Est. KTAC insurance", "amount": insurance, "category": "Insurance",
                             "declined": False, "nsp": "Exclude", "otd": "Exclude"})
        if tax and not any(f["category"] == "Government fee & tax" for f in doc.fees):
            doc.fees.append({"label": "Est. taxes", "amount": tax, "category": "Government fee & tax",
                             "declined": False, "nsp": "Exclude", "otd": "Include"})
        return


def _finance_terms(doc, text: str) -> None:
    """APR and term wherever printed (not just the first mention: disclaimers say "APR" too)."""
    if getattr(doc, "finance_apr", None) is None:
        for m in APR.finditer(text or ""):
            v = float(m.group(1) or m.group(2))
            if 0 <= v <= 30:
                doc.finance_apr = v
                break
    if getattr(doc, "finance_term_months", None) is None:
        for m in TERM.finditer(text or ""):
            v = int(m.group(1) or m.group(2))
            if 6 <= v <= 120:
                doc.finance_term_months = float(v)
                break


def enrich(doc, text: str) -> None:
    """Store the client's fields on the extracted document (see the module doc)."""
    _label_fields(doc, text)
    doc.client_document_type = client_document_type(text, getattr(doc.document_type, "value", doc.document_type),
                                                     getattr(doc, "document_kind", None))
    doc.discounts = _discounts(doc, text)
    doc.fees = _fees(doc, text)
    doc.trade_payoff, doc.trade_description = _trade(doc, text)
    _finance_terms(doc, text)
    doc.payment_type, doc.finance_program_code = _payment(doc, text)
    _quote_tool_purchase_options(doc, text)
    programs = [p for p in dict.fromkeys(r["program"] for r in doc.discounts if r.get("program"))]
    for m in PROGRAM_NO.finditer(text or ""):
        p = (m.group(1) or m.group(2)).strip()
        if p not in programs:
            programs.append(p)
    doc.program_numbers = programs[:20]
    doc.competitor = _competitor(text)


# ---------- export-time calculations ----------
WARRANTY = re.compile(r"(?i)\b(warranty|orange\s+protection|k-?maintenance|protection\s+plan|service\s+plan)\b")
FEE_LINE = re.compile(r"(?i)\b(fee|freight|set[-\s]?up|assembly|delivery|transport|prep|title|ucc|tax)\b")


def line_type(name: str | None, is_machine_line: bool) -> str:
    if is_machine_line:
        return "Machine"
    if WARRANTY.search(name or ""):
        return "Extended warranty"
    if FEE_LINE.search(name or "") and not re.search(r"(?i)bucket|fork|blade|coupler|attachment", name or ""):
        return "Fee"
    return "Attachment"


def _r(v):
    return None if v is None else round(v, 2)


def calculate(data: dict, is_machine) -> dict:
    """Unit rows (one per unit and attachment), Net Selling Price, the version with dealer fees and the
    out-the-door price, from a quote's stored data."""
    items = data.get("line_items") or []
    units: list[dict] = []
    for li in items:
        qty = li.get("quantity") or 1
        qty_int = int(qty) if float(qty).is_integer() and 1 <= qty <= 50 else 1
        machine = is_machine(li.get("model"))
        own = li.get("base_price") if li.get("base_price") is not None else li.get("unit_price")
        if own is None and li.get("amount") is not None and not li.get("options"):
            own = li["amount"] / (qty or 1)
        line_disc = (li.get("discount") or 0) / (qty_int or 1)
        for u in range(qty_int):
            unit_no = f" (unit {u + 1} of {qty_int})" if qty_int > 1 else ""
            units.append({"type": line_type(li.get("description") or li.get("model"), machine), "model": li.get("model"),
                          "description": (li.get("description") or "") + unit_no, "quantity": 1,
                          "list_price": li.get("msrp"), "selling_price": None if own is None else own - line_disc,
                          "line_discount": line_disc or None, "serial": li.get("serial_number") if u == 0 else None,
                          "stock": li.get("stock_number") if u == 0 else None, "options_of": None,
                          "custom": li.get("custom_fields") or {}})
            for o in li.get("options") or []:
                units.append({"type": line_type(o.get("name"), False), "model": None, "description": o.get("name"),
                              "quantity": 1, "list_price": None, "selling_price": o.get("price"), "line_discount": None,
                              "serial": o.get("serial_number"), "stock": o.get("stock_number"), "options_of": li.get("model"),
                              "custom": {}})
    equipment = [u for u in units if u["type"] in ("Machine", "Attachment") and u["selling_price"] is not None]
    equip_total = sum(u["selling_price"] for u in equipment)
    discounts = data.get("discounts")
    if discounts is None:  # extracted before the pricing fields existed
        discounts = ([{"label": "Discount (total as printed)", "amount": data["discount_total"], "funding": "Unclear",
                       "type": "Unclear", "program": None, "nsp": "Subtract"}] if data.get("discount_total") else [])
    line_discounts = sum((u["line_discount"] or 0) for u in units)
    quote_cuts = sum(d["amount"] for d in discounts if d.get("nsp") == "Subtract" and not d.get("netted"))
    remaining = max(0.0, quote_cuts - line_discounts)  # line discounts already netted into the line price
    basis = "line items"
    if not equipment:
        basis = "printed subtotal (no priced lines)"
        sub = data.get("subtotal")
        nsp = None if sub is None else sub - (remaining if data.get("discount_total") is None else 0)
    else:
        nsp = equip_total - remaining
        printed = data.get("subtotal")
        if printed is None and data.get("total") is not None:
            fees_printed = data.get("other_charges") or 0
            if data.get("tax_total") is not None and abs(fees_printed - data["tax_total"]) < 0.01:
                fees_printed = 0  # the tax read twice, as tax and as fees
            printed = data["total"] - (data.get("tax_total") or 0) - fees_printed
        if printed and nsp > printed * 1.05 + 1:  # the lines were misread (a total read as a line, a wrong quantity)
            nsp, basis = printed, "printed subtotal (line items did not add up)"
        for u in equipment:  # quote-level discounts spread across units by price (multi-unit rule)
            share = (u["selling_price"] / equip_total) if equip_total else 0
            u["nsp"] = _r(u["selling_price"] - remaining * share)
    fees = data.get("fees")
    if fees is None:
        fees = []
        if data.get("tax_total"):
            fees.append({"label": "Sales tax (as printed)", "amount": data["tax_total"], "category": "Government fee & tax", "otd": "Include"})
        if data.get("other_charges"):
            fees.append({"label": "Fees (as printed)", "amount": data["other_charges"], "category": "Dealer fee", "otd": "Include"})
    by_cat: dict[str, float] = {}
    for f in fees:
        if f.get("otd") == "Include" or f.get("category") == "Insurance":
            by_cat[f["category"]] = by_cat.get(f["category"], 0) + f["amount"]
    warranty_lines = sum(u["selling_price"] or 0 for u in units if u["type"] == "Extended warranty")
    warranty = by_cat.get("Extended warranty", 0) + warranty_lines
    dealer_fees = by_cat.get("Dealer fee", 0) + sum(u["selling_price"] or 0 for u in units if u["type"] == "Fee")
    otd = None if nsp is None else nsp + warranty + dealer_fees + by_cat.get("Card processing fee", 0) + \
        by_cat.get("Government fee & tax", 0)
    nsp_fees = None if nsp is None else nsp + dealer_fees
    entered = {k: data.get(k) for k in ("net_selling_price", "nsp_with_dealer_fees", "out_the_door_price")}
    if any(v is not None for v in entered.values()):  # a reviewer's values win over the calculation
        nsp = entered["net_selling_price"] if entered["net_selling_price"] is not None else nsp
        nsp_fees = entered["nsp_with_dealer_fees"] if entered["nsp_with_dealer_fees"] is not None else nsp_fees
        otd = entered["out_the_door_price"] if entered["out_the_door_price"] is not None else otd
        basis = "entered by a reviewer"
    return {
        "units": units, "equipment": _r(equip_total) if equipment else None, "nsp": _r(nsp), "nsp_with_dealer_fees": _r(nsp_fees),
        "otd": _r(otd), "nsp_basis": basis, "discounts": discounts, "fees": fees,
        "dealer_discounts": _r(sum(d["amount"] for d in discounts if d.get("funding") == "Dealer" and d.get("nsp") == "Subtract")),
        "kubota_discounts": _r(sum(d["amount"] for d in discounts if d.get("funding") == "Kubota" and d.get("nsp") == "Subtract")),
        "unclear_discounts": _r(sum(d["amount"] for d in discounts if d.get("funding") == "Unclear" and d.get("nsp") == "Subtract")),
        "finance_programs": _r(sum(d["amount"] for d in discounts if d.get("nsp") == "Exclude")),
        "dealer_fees": _r(dealer_fees), "card_fees": _r(by_cat.get("Card processing fee")),
        "government": _r(by_cat.get("Government fee & tax")), "insurance": _r(by_cat.get("Insurance")),
        "warranty": _r(warranty or None),
    }


# ---------- quality states ----------
CONFIRMED, PROBABLE, UNRESOLVED, CONFLICT = "Confirmed", "Probable", "Unresolved", "Conflict"
CRITICAL = {  # field -> the validation keys whose problems put it in conflict
    "Document type": (), "Quote date": ("document_date",), "Dealer": ("vendor",), "Customer state": ("buyer.state", "state"),
    "Model": ("model", "line_items"), "Quantity": ("quantity",), "Selling price": ("line_items", "amount", "base_price"),
    "Discounts": ("discount",), "Trade value": ("trade",), "Net Selling Price": ("total", "subtotal", "discount"),
    "Out-the-door price": ("total", "tax", "fee"),
}


# which client check (by the field its problem names) sets the quality state of which critical field
ISSUE_FIELD = [("client_document_type", "Document type"), ("buyer.state", "Customer state"), ("line_items[", None),
               ("line_items", "Model"), ("discounts", "Discounts"), ("net_selling_price", "Net Selling Price")]


def _issue_target(field_name: str) -> str | None:
    if field_name.startswith("line_items["):
        return {"quantity": "Quantity", "base_price": "Selling price"}.get(field_name.rsplit(".", 1)[-1])
    return next((t for prefix, t in ISSUE_FIELD if t and field_name.startswith(prefix)), None)


def quality(values: dict, status: str, error: str | None, calc: dict, client_issues: list | None = None) -> dict[str, str]:
    """Confirmed / Probable / Unresolved / Conflict for each critical field. A reviewer's approval confirms; a
    validation problem naming the field is a conflict; a missing value or an unclear funding source is unresolved;
    otherwise an auto-accepted quote is confirmed and one waiting for review is probable."""
    out = {}
    approved = status in ("approved",)
    issues = (error or "").lower()
    blocking = {}  # the client's checks set to error / critical in Settings
    for i in client_issues or []:
        sev = i["severity"] if isinstance(i, dict) else i.severity
        if sev in ("error", "critical"):
            fld, code = (i["field"], i["code"]) if isinstance(i, dict) else (i.field, i.code)
            target = _issue_target(fld)
            if target:
                blocking[target] = UNRESOLVED if code == "missing" or code == "unclear_funding" else CONFLICT
    for field, keys in CRITICAL.items():
        v = values.get(field)
        if field in blocking and not approved:
            out[field] = blocking[field]
            continue
        if field == "Discounts":
            if not calc["discounts"]:
                out[field] = CONFIRMED if approved or status == "extracted" else PROBABLE
                continue
            if any(d.get("funding") == "Unclear" for d in calc["discounts"]):
                out[field] = UNRESOLVED
                continue
        elif field == "Trade value" and v is None:
            out[field] = CONFIRMED if approved or status == "extracted" else PROBABLE
            continue
        elif v in (None, "", "Other"):
            out[field] = UNRESOLVED
            continue
        if approved:
            out[field] = CONFIRMED
        elif any(k in issues for k in keys if k) and ("[error]" in issues or "[critical]" in issues):
            out[field] = CONFLICT
        elif status == "extracted":
            out[field] = CONFIRMED
        else:
            out[field] = PROBABLE
    return out


# ---------- the client's rules as formula checks (Settings → Checks → Formulas) ----------
def _register_formulas() -> None:
    from app import tuning

    tuning.register_formula(
        "client_net_selling_price", "Net Selling Price (client rule)",
        "net_selling_price = equipment - [dealer_discounts] - [kubota_discounts] - [unclear_discounts]", "warning",
        "Machine + purchased attachments - all discounts (dealer, Kubota, unclear). Finance-rate programs, warranty, "
        "fees, taxes, insurance, trade-in, payoff and down payment stay out. Fails when the quote's lines don't add up.")
    tuning.register_formula(
        "client_out_the_door", "Out-the-door price (client rule)",
        "out_the_door = net_selling_price + [warranty] + [dealer_fees] + [card_fees] + [government_fees]", "warning",
        "Net Selling Price + purchased extended warranty + all fees and taxes; before trade-in and down payment. "
        "Insurance is left out.")
    tuning.register_formula(
        "client_discount_split", "Discounts by funding add up to the discount total",
        "discount_total = [dealer_discounts] + [kubota_discounts] + [unclear_discounts] + [finance_programs]", "warning",
        "Every discount on the quote is classified as dealer, Kubota, unclear or a finance-rate program.")
    tuning.register_formula(
        "client_printed_total", "Printed total matches the out-the-door price",
        "total = out_the_door + [insurance] - [trade_in] + [trade_payoff] - [down_payment]", "warning",
        "Reconciles the dealer's printed total with the calculated out-the-door price. Off by default: switch it on "
        "once the fee and tax rules have been signed off.", enabled=False)


_register_formulas()
