"""The "all data" workbook in the client's Field List layout (Field List and NSP Rules, Dec 2026).

Sheets:
  Quotes        one row per quote: the client's fields in their groups, the calculated prices, a quality state per
                critical field, then every other field the app extracts
  Line items    one row per unit (multi-unit lines split) and per attachment / warranty / fee line
  Discounts     one row per discount: original label, amount, funding source, type, program number
  Fees & taxes  one row per fee or tax: category and whether it counts in the out-the-door price
  Field guide   where each of the client's fields is in this workbook
  NSP rules     how Net Selling Price and out-the-door are calculated here
"""
from __future__ import annotations

import io
import re

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app import tuning
from app.models import Dealer, Document
from app.pipeline import pricing
from app.pipeline.kubota import is_machine
from app.schemas import DocStatus

MONEY_WORDS = ("price", "discount", "fee", "tax", "insurance", "warranty", "trade value", "payoff", "payment", "subtotal",
               "total", "amount", "financed", "margin $", "shipping", "nsp", "programs")


def _flat(v):
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if v is None or isinstance(v, (int, float, str)):
        return v
    if isinstance(v, list):
        return "; ".join(str(_flat(x)) for x in v if x not in (None, "")) or None
    if isinstance(v, dict):
        return "; ".join(f"{k}: {_flat(x)}" for k, x in v.items() if x not in (None, "", [])) or None
    return str(v)


def _pick(data: dict, cf: dict, key: str, old_key: str | None = None):
    """A built-in field, or for a quote read before Dec 2026 the custom field it used to be."""
    v = data.get(key)
    return v if v is not None else cf.get(old_key or key)


def _source(doc: Document) -> tuple[str, str | None]:
    name = doc.parent.filename if doc.parent else doc.filename
    start, end = doc.page_start, doc.page_end
    if not start:  # a single quote: all its pages
        count = (doc.features or {}).get("page_count")
        start, end = (1, count) if count else (None, None)
    if not start:
        return name, None
    return name, f"p. {start}" if end in (None, start) else f"pp. {start}-{end}"


def client_issues(data: dict) -> list[dict]:
    """The client's Field List checks on a quote's current data (a reviewer's corrections included)."""
    from dataclasses import asdict

    from app.pipeline.validation import validate
    from app.schemas import ExtractedDocument

    try:
        return [asdict(i) for i in validate(ExtractedDocument.model_validate(data)).client_issues]
    except Exception:  # noqa: BLE001 - an old record that no longer fits the schema: no client checks
        return []


def quote_sheets(data: dict, *, source: str, pages: str | None, status: str, error: str | None, link: str | None,
                 dealer_id: str | None = None, doc_id=None, issues: list[dict] | None = None) -> dict[str, list[dict] | dict]:
    """One quote's rows for every sheet: {"quote": {...}, "units": [...], "discounts": [...], "fees": [...]}."""
    calc = pricing.calculate(data, is_machine)
    issues = client_issues(data) if issues is None and data else (issues or [])
    vendor, buyer = data.get("vendor") or {}, data.get("buyer") or {}
    cf = data.get("custom_fields") or {}
    items = data.get("line_items") or []
    machines = [u for u in calc["units"] if u["type"] == "Machine"]
    discount_sum = sum(d["amount"] for d in calc["discounts"] if d.get("nsp") == "Subtract")
    down = data.get("down_payment") or next((d.get("amount") for d in data.get("deductions") or [] if d.get("kind") == "down_payment"), None)
    doc_type = data.get("client_document_type") or pricing.client_document_type("", data.get("document_type"))
    models_text = ", ".join(dict.fromkeys(u["model"] for u in machines if u["model"])) or None
    excluded = str(doc_type or "").startswith("Other (")  # credit contract, tax cert, ID: no prices
    if excluded:
        calc.update(nsp=None, nsp_with_dealer_fees=None, otd=None, nsp_basis="not a pricing document: excluded")
    values = {"Document type": doc_type, "Quote date": data.get("document_date"),
              "Dealer": vendor.get("name"), "Customer state": buyer.get("state"),
              "Model": models_text, "Quantity": len(machines) or None,
              "Selling price": machines[0]["selling_price"] if machines else None, "Discounts": discount_sum,
              "Trade value": data.get("trade_in"), "Net Selling Price": calc["nsp"], "Out-the-door price": calc["otd"]}
    states = pricing.quality(values, status, error, calc, issues)

    # the columns follow the document page: its sections, order and names
    q: dict = {}
    G = lambda group, field, value: q.__setitem__((group, field), value)  # noqa: E731
    V = "Validation & pricing"
    G(V, "Net Selling Price", calc["nsp"])
    G(V, "NSP incl. dealer fees", calc["nsp_with_dealer_fees"])
    G(V, "Out-the-door price", calc["otd"])
    G(V, "Prices based on", calc["nsp_basis"])
    for field, state in states.items():
        G(V, f"{field} – quality", state)
    G(V, "Trusted (all critical confirmed)",
      "No (not a pricing document)" if excluded else "Yes" if all(st == pricing.CONFIRMED for st in states.values()) else "No")
    G(V, "Extraction checks", (error or "")[:500] or None)
    G(V, "Client field checks", "; ".join(f"[{i['severity']}] {i['message']}" for i in issues)[:500] or None)
    G("Document", "Source file", source)
    G("Document", "Pages", pages)
    G("Document", "Document type", doc_type)
    G("Document", "Quote / document date", data.get("document_date"))
    G("Document", "Quote / document number", data.get("document_number"))
    D = "Dealer & customer"
    G(D, "Dealer name", vendor.get("name"))
    G(D, "Dealer ID", data.get("dealer_id") or dealer_id)
    G(D, "Customer state", buyer.get("state"))
    G(D, "Customer name", buyer.get("name"))
    G(D, "Salesperson", data.get("salesperson") or cf.get("salesperson"))
    G(D, "PO number", data.get("po_number"))
    G(D, "Currency", data.get("currency"))
    for who, party in (("Dealer", vendor), ("Customer", buyer)):
        for label in ("address", "phone", "email", "website"):
            G(D, f"{who} {label}", party.get(label))
    G("Equipment", "Models", models_text)
    G("Equipment", "Machine units", len(machines) or None)
    P = "Discounts & programs"
    G(P, "Program / bulletin numbers", ", ".join(data.get("program_numbers") or []) or None)
    G(P, "Discounts total", discount_sum or None)
    G(P, "Dealer-funded", calc["dealer_discounts"] or None)
    G(P, "Kubota-funded", calc["kubota_discounts"] or None)
    G(P, "Unclear-funded", calc["unclear_discounts"] or None)
    G(P, "Finance-rate programs (not in price)", calc["finance_programs"] or None)
    F_ = "Fees & taxes"
    G(F_, "Dealer fees", calc["dealer_fees"] or None)
    G(F_, "Card processing fees", calc["card_fees"])
    G(F_, "Government fees & taxes", calc["government"])
    G(F_, "Insurance (not in price)", calc["insurance"])
    G(F_, "Extended warranty purchased", calc["warranty"])
    G("Trade-in", "Trade value", data.get("trade_in"))
    G("Trade-in", "Trade payoff", _pick(data, cf, "trade_payoff", "payoff_amount"))
    G("Trade-in", "Trade make / model", data.get("trade_description"))
    G("Payment", "Cash vs. finance", data.get("payment_type"))
    G("Payment", "Finance program code", data.get("finance_program_code"))
    G("Payment", "Down payment", down)
    G("Payment", "APR %", _pick(data, cf, "finance_apr"))
    G("Payment", "Term (months)", _pick(data, cf, "finance_term_months"))
    G("Payment", "Monthly payment", _pick(data, cf, "monthly_payment"))
    G("Payment", "Amount financed", _pick(data, cf, "amount_financed"))
    G("Totals as printed", "Dealer subtotal (as printed)", data.get("subtotal"))
    G("Totals as printed", "Dealer total (as printed)", data.get("total"))
    G("Context", "Won / lost status", data.get("won_lost"))
    G("Context", "Competitor mentioned", data.get("competitor"))
    O = "Other fields"
    G(O, "Valid until", data.get("valid_until"))
    G(O, "Financing & offers", _flat([o.get("description") or _flat(o) for o in data.get("offers") or []]))
    for label, k in (("Discount", "discount_total"), ("Tax total", "tax_total"), ("Shipping", "shipping"),
                     ("Fees", "other_charges"), ("Round off", "round_off"), ("Margin By", "margin_amount"),
                     ("Margin By %", "margin_percent"), ("Payment terms", "payment_terms"), ("Comment / Notes", "notes")):
        G(O, label, data.get(k))
    for f in tuning.custom_fields("quote"):
        G(O, f["label"], _flat(cf.get(f["key"])))
    G("Review", "Status", status)
    G("Review", "Link", link)
    G("Review", "Document ID", doc_id)

    common = {"Source file": source, "Pages": pages, "Quote / document number": data.get("document_number"),
              "Dealer name": vendor.get("name")}
    units = []
    for n, u in enumerate(calc["units"], 1):
        row = {**common, "Line": n, "Line type": u["type"], "Model": u["model"], "Description": u["description"],
               "Quantity": u["quantity"], "List price": u["list_price"], "Selling price": u["selling_price"],
               "Stock number": u["stock"], "Serial number": u["serial"],
               "Line discount (already in selling price)": u["line_discount"], "Net Selling Price (line)": u.get("nsp"),
               "Attachment of": u["options_of"]}
        for f in tuning.custom_fields("line"):
            row[f["label"]] = _flat(u["custom"].get(f["key"]))
        units.append(row)
    models = [li.get("model") for li in items if li.get("model")]

    def applies_to(label: str | None) -> str:
        norm = (label or "").upper().replace("-", "").replace(" ", "")
        hit = next((m for m in models if m.upper().replace("-", "").replace(" ", "")[:5] in norm), None)
        return f"Line: {hit}" if hit else "Quote"

    discounts = [{**common, "Original label": d.get("label"), "Discount amount": d.get("amount"),
                  "Funding source": d.get("funding"), "Discount type": d.get("type"),
                  "Program / bulletin number": d.get("program"),
                  "Net Selling Price": ("Already in the selling price" if d.get("netted") else "Subtract")
                  if d.get("nsp") == "Subtract" else "Exclude (finance program)",
                  "Applies to": applies_to(d.get("label")),
                  "Quality": pricing.UNRESOLVED if d.get("funding") == "Unclear" else states["Discounts"]}
                 for d in calc["discounts"]]
    fees = [{**common, "Fee / tax": f.get("label"), "Fee / tax amount": f.get("amount"), "Fee category": f.get("category"),
             "Declined": "Yes" if f.get("declined") else None,
             "Out-the-door": "Include" if f.get("otd") == "Include" else "Exclude"} for f in calc["fees"]]
    return {"quote": q, "units": units, "discounts": discounts, "fees": fees, "issues": issues, "quality": states}


def client_view(doc: Document, dealer_id: str | None = None) -> dict | None:
    """The client's view of one quote for the document page: field groups, quality states, discounts, fees, units
    and the client's checks, with the settings in use."""
    from sqlalchemy.orm import object_session

    from app import settings_store

    if not doc.record:
        return None
    session = object_session(doc)
    data, _v = settings_store.active_data(session) if session else (None, None)
    with tuning.use(data):
        source, pages = _source(doc)
        out = quote_sheets(doc.record.data or {}, source=source, pages=pages, status=str(doc.status), error=doc.error,
                           link=None, dealer_id=dealer_id, doc_id=doc.id)
    groups: list[dict] = []
    for (group, label), value in out["quote"].items():
        if group in ("Review", "Other fields"):
            continue
        if not groups or groups[-1]["group"] != group:
            groups.append({"group": group, "fields": []})
        groups[-1]["fields"].append({"label": label, "value": _flat(value)})
    return {"groups": groups, "quality": out["quality"], "issues": out["issues"],
            "discounts": out["discounts"], "fees": out["fees"], "units": out["units"]}


FIELD_GUIDE = [  # (group, field, level, priority, where)
    ("Document", "Source file + page", "Quote", "Critical", "Quotes: Source file, Pages"),
    ("Document", "Document type", "Quote", "Critical", "Quotes: Document type"),
    ("Document", "Quote / document date", "Quote", "Critical", "Quotes: Quote / document date"),
    ("Document", "Quote / document number", "Quote", "Important", "Quotes: Quote / document number"),
    ("Dealer & customer", "Dealer name → Dealer ID", "Quote", "Critical", "Quotes: Dealer name, Dealer ID"),
    ("Dealer & customer", "Customer state", "Quote", "Critical", "Quotes: Customer state"),
    ("Dealer & customer", "Customer name", "Quote", "Important", "Quotes: Customer name"),
    ("Dealer & customer", "Salesperson", "Quote", "Optional", "Quotes: Salesperson"),
    ("Equipment", "Model", "Line", "Critical", "Line items: Model"),
    ("Equipment", "Line type", "Line", "Critical", "Line items: Line type"),
    ("Equipment", "Quantity", "Line", "Critical", "Line items: one row per unit, Quantity 1"),
    ("Equipment", "Selling price per line", "Line", "Critical", "Line items: Selling price"),
    ("Equipment", "List price per line", "Line", "Important", "Line items: List price"),
    ("Equipment", "Serial number", "Line", "Important", "Line items: Serial number"),
    ("Equipment", "Description", "Line", "Optional", "Line items: Description"),
    ("Discounts", "Discount amount", "Quote/Line", "Critical", "Discounts: Discount amount"),
    ("Discounts", "Funding source", "Quote/Line", "Critical", "Discounts: Funding source, Discount type"),
    ("Discounts", "Program / bulletin number", "Quote/Line", "Critical", "Discounts: Program / bulletin number"),
    ("Discounts", "Original label", "Quote/Line", "Important", "Discounts: Original label"),
    ("Fees & taxes", "Fee / tax amount", "Quote", "Important", "Fees & taxes: Fee / tax amount"),
    ("Fees & taxes", "Fee category", "Quote", "Important", "Fees & taxes: Fee category"),
    ("Trade-in", "Trade value", "Quote", "Critical", "Quotes: Trade value"),
    ("Trade-in", "Trade payoff", "Quote", "Important", "Quotes: Trade payoff"),
    ("Trade-in", "Trade make / model", "Quote", "Optional", "Quotes: Trade make / model"),
    ("Payment", "Cash vs. finance", "Quote", "Important", "Quotes: Cash vs. finance"),
    ("Payment", "Finance program code", "Quote", "Important", "Quotes: Finance program code"),
    ("Payment", "Down payment, APR, term", "Quote", "Optional", "Quotes: Down payment, APR %, Term (months)"),
    ("Printed totals", "Dealer subtotal / total as printed", "Quote", "Important", "Quotes: Dealer subtotal / total (as printed)"),
    ("Calculated", "Net Selling Price", "Quote/Line", "Critical", "Quotes: Validation & pricing; Line items: Net Selling Price (line)"),
    ("Calculated", "Out-the-door price", "Quote", "Critical", "Quotes: Validation & pricing"),
    ("Calculated", "Quality state (per critical field)", "Field", "Critical", "Quotes: Validation & pricing, the \u2026 – quality columns"),
    ("Context", "Won / lost status", "Quote", "Optional", "Quotes: Won / lost status (empty until Kubota records are linked)"),
    ("Context", "Competitor mentioned", "Quote", "Optional", "Quotes: Competitor mentioned"),
]
NSP_RULES = [  # (component, NSP, out-the-door, how it is applied here)
    ("Machine price", "Include", "Include", "Machine lines' selling price (one row per unit)."),
    ("Attachments purchased", "Include", "Include", "Attachment lines and option prices."),
    ("Items offered but declined", "Exclude", "Exclude", "Fee or warranty lines marked declined / waived."),
    ("Extended warranty purchased", "Exclude", "Include", "Warranty / Orange Protection / K-Maintenance lines."),
    ("Dealer discount", "Subtract", "Subtract", "Funding = Dealer."),
    ("Kubota program discount", "Subtract", "Subtract", "Funding = Kubota (Kubota, DSB, CIR, Target Funds, program)."),
    ("Unclear-funded discount", "Subtract", "Subtract", "Funding = Unclear (mixed labels); quality Unresolved, goes to review."),
    ("Finance-rate program", "Exclude", "Exclude", "Finance / RFB / APR wording (CIR excepted); shown separately."),
    ("Multi-unit or package discount", "Subtract (split)", "Subtract (split)", "Quote-level discounts spread over units by price."),
    ("Dealer fees", "Exclude", "Include", "Doc / admin, set-up, freight, assembly, delivery. NSP incl. dealer fees also given."),
    ("Card processing fee", "Exclude", "Include", "Card / convenience fees."),
    ("Government fees & taxes", "Exclude", "Include", "Sales tax, doc stamp, UCC, title / DMV, tire & battery."),
    ("Insurance financed into the deal", "Exclude", "Exclude", "Captured separately (Insurance column)."),
    ("Trade value", "Exclude", "Exclude", "Captured separately."),
    ("Trade payoff", "Exclude", "Exclude", "Captured separately."),
    ("Down payment", "Exclude", "Exclude", "Payment, not price."),
    ("Finance charges / interest", "Exclude", "Exclude", "APR, term and payment are shown, never added."),
]


def _is_money(col: str) -> bool:
    c = col.lower()
    return any(w in c for w in MONEY_WORDS) and not any(w in c for w in ("%", "numbers", "code", "type", "label",
                                                                        "category", "funding", "based", "quality", "declined",
                                                                        "in net", "in out", "make", "months", "status"))


def workbook(quote_rows: list[dict], units: list[dict], discounts: list[dict], fees: list[dict]) -> bytes:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill("solid", fgColor="1F2A44")
    group_fill = PatternFill("solid", fgColor="D9E1F2")
    bold_white = Font(bold=True, color="FFFFFF")
    state_fill = {"Confirmed": "E2EFDA", "Probable": "FFF2CC", "Unresolved": "FCE4D6", "Conflict": "F8CBAD"}
    wb = openpyxl.Workbook()

    def widths(ws, cols, first_data_row):
        for j, c in enumerate(cols, 1):
            longest = max([len(str(c))] + [len(str(ws.cell(k, j).value or "")) for k in range(first_data_row, min(ws.max_row, 300) + 1)])
            ws.column_dimensions[get_column_letter(j)].width = min(max(longest + 2, 10), 48)

    def fmt(ws, cols, first_data_row):
        for j, c in enumerate(cols, 1):
            letter = get_column_letter(j)
            for cell in ws[letter][first_data_row - 1:]:
                if _is_money(c) and isinstance(cell.value, (int, float)):
                    cell.number_format = "#,##0.00"
                if c == "Link" and cell.value:
                    cell.hyperlink, cell.value = cell.value, "Open"
                    cell.font = Font(color="0563C1", underline="single")
                if isinstance(cell.value, str) and cell.value in state_fill:
                    cell.fill = PatternFill("solid", fgColor=state_fill[cell.value])

    # Quotes: a group row over the field row
    ws = wb.active
    ws.title = "Quotes"
    keys = list(dict.fromkeys(k for r in quote_rows for k in r)) or [("Document", "Source file")]
    ws.append([g for g, _ in keys])
    ws.append([f for _, f in keys])
    start = 1
    for j in range(2, len(keys) + 2):
        if j == len(keys) + 1 or keys[j - 1][0] != keys[start - 1][0]:
            if j - 1 > start:
                ws.merge_cells(start_row=1, start_column=start, end_row=1, end_column=j - 1)
            start = j
    for c in ws[1]:
        c.font, c.fill, c.alignment = Font(bold=True), group_fill, Alignment(horizontal="center")
    for c in ws[2]:
        c.font, c.fill, c.alignment = bold_white, head_fill, Alignment(wrap_text=True, vertical="top")
    for r in quote_rows:
        ws.append([_flat(r.get(k)) for k in keys])
    fields = [f for _, f in keys]
    widths(ws, fields, 3)
    fmt(ws, fields, 3)
    ws.freeze_panes = "C3"

    for title, rows in (("Line items", units), ("Discounts", discounts), ("Fees & taxes", fees)):
        s = wb.create_sheet(title)
        cols = list(dict.fromkeys(k for r in rows for k in r)) or ["Source file"]
        s.append(cols)
        for c in s[1]:
            c.font, c.fill = bold_white, head_fill
        for r in rows:
            s.append([_flat(r.get(c)) for c in cols])
        widths(s, cols, 2)
        fmt(s, cols, 2)
        s.freeze_panes = "B2"

    g = wb.create_sheet("Field guide")
    g.append(["Group", "Field", "Level", "Priority", "Where in this workbook"])
    for row in FIELD_GUIDE:
        g.append(list(row))
    n = wb.create_sheet("NSP rules")
    n.append(["Component", "Net Selling Price", "Out-the-door", "How it is applied"])
    for row in NSP_RULES:
        n.append(list(row))
    n.append([])
    n.append(["Net Selling Price", "Machine + purchased attachments − all discounts (dealer, Kubota, unclear)."])
    n.append(["Out-the-door price", "Net Selling Price + purchased warranty + all fees and taxes (before trade-in and down payment)."])
    n.append(["Quality states", "Confirmed: reviewer-approved, or auto-accepted with no problem on the field. Probable: waiting "
                                "for review. Unresolved: missing, or discount funding unclear. Conflict: a check failed on it. "
                                "Only Confirmed values belong in the trusted dataset."])
    for s in (g, n):
        for c in s[1]:
            c.font, c.fill = bold_white, head_fill
        widths(s, [c.value for c in s[1]], 2)
        s.column_dimensions["B"].width = 40 if s is g else 22
        s.column_dimensions["D" if s is n else "E"].width = 70
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


PERIODS = {"1m": 1, "3m": 3, "6m": 6}


def months_ago(day, months: int):
    """The same day `months` calendar months earlier (the last day of a shorter month)."""
    import calendar
    from datetime import date

    y, m = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(y, m + 1, min(day.day, calendar.monthrange(y, m + 1)[1]))


def period_range(period: str | None, start: str | None, end: str | None, today=None):
    """(from, to) dates of the received date, both included; (None, None) = everything. Raises ValueError."""
    from datetime import date

    today = today or date.today()
    if not period or period == "all":
        return None, None
    if period in PERIODS:
        return months_ago(today, PERIODS[period]), today
    if period != "custom":
        raise ValueError("period must be 1m, 3m, 6m, custom or all")
    try:
        a, b = date.fromisoformat(start or ""), date.fromisoformat(end or "")
    except ValueError:
        raise ValueError("a custom period needs a from and a to date (YYYY-MM-DD)") from None
    from datetime import timedelta

    if a > today + timedelta(days=1) or b > today + timedelta(days=1):  # a day's grace: the user's "today" may be ahead
        raise ValueError("a custom date can't be later than today")
    if a > b:
        raise ValueError("the from date is after the to date")
    return a, b


# The CSV is one flat table for Power BI: one row per equipment line, every quote-level field repeated on each row.
QUOTE_CSV: list[tuple[str, tuple[str, str]]] = [  # CSV column <- (Quotes sheet group, field)
    ("Source File", ("Document", "Source file")),
    ("Document Type", ("Document", "Document type")), ("Document Date", ("Document", "Quote / document date")),
    ("Quote Number", ("Document", "Quote / document number")), ("Valid Until", ("Other fields", "Valid until")),
    ("Dealer Name", ("Dealer & customer", "Dealer name")), ("Dealer ID", ("Dealer & customer", "Dealer ID")),
    ("Salesperson", ("Dealer & customer", "Salesperson")), ("Customer Name", ("Dealer & customer", "Customer name")),
    ("Customer State", ("Dealer & customer", "Customer state")), ("PO Number", ("Dealer & customer", "PO number")),
    ("Program Numbers", ("Discounts & programs", "Program / bulletin numbers")),
    ("Discounts Total", ("Discounts & programs", "Discounts total")),
    ("Dealer Funded Discounts", ("Discounts & programs", "Dealer-funded")),
    ("Kubota Funded Discounts", ("Discounts & programs", "Kubota-funded")),
    ("Unclear Funded Discounts", ("Discounts & programs", "Unclear-funded")),
    ("Finance Rate Programs", ("Discounts & programs", "Finance-rate programs (not in price)")),
    ("Dealer Fees", ("Fees & taxes", "Dealer fees")), ("Card Processing Fees", ("Fees & taxes", "Card processing fees")),
    ("Government Fees And Taxes", ("Fees & taxes", "Government fees & taxes")),
    ("Insurance", ("Fees & taxes", "Insurance (not in price)")),
    ("Extended Warranty", ("Fees & taxes", "Extended warranty purchased")),
    ("Trade Value", ("Trade-in", "Trade value")), ("Trade Payoff", ("Trade-in", "Trade payoff")),
    ("Trade Make Model", ("Trade-in", "Trade make / model")),
    ("Cash Or Finance", ("Payment", "Cash vs. finance")), ("Finance Program Code", ("Payment", "Finance program code")),
    ("Down Payment", ("Payment", "Down payment")), ("APR Percent", ("Payment", "APR %")),
    ("Term Months", ("Payment", "Term (months)")), ("Monthly Payment", ("Payment", "Monthly payment")),
    ("Amount Financed", ("Payment", "Amount financed")),
    ("Dealer Subtotal Printed", ("Totals as printed", "Dealer subtotal (as printed)")),
    ("Dealer Total Printed", ("Totals as printed", "Dealer total (as printed)")),
    ("Net Selling Price", ("Validation & pricing", "Net Selling Price")),
    ("NSP Incl Dealer Fees", ("Validation & pricing", "NSP incl. dealer fees")),
    ("Out The Door Price", ("Validation & pricing", "Out-the-door price")),
    ("Trusted", ("Validation & pricing", "Trusted (all critical confirmed)")),
    ("Won Lost", ("Context", "Won / lost status")), ("Competitor", ("Context", "Competitor mentioned")),
    ("Status", ("Review", "Status")),
]
LINE_CSV = ["Equipment", "Category", "Make", "Model", "Description", "Serial Number", "Stock Number", "Hours", "Quantity",
            "Unit Price", "Line Amount", "Line Notes"]
CSV_COLUMNS = [c for c, _k in QUOTE_CSV] + LINE_CSV  # no IDs, line numbers or flags: the CE team doesn't need them
ATTACHMENT_WORDS = re.compile(r"(?i)\b(bucket|forks?|blade|breaker|hammer|auger|thumb|grapple|mower|wheel|coupler|"
                              r"teeth|tooth|cutter|mulcher|trencher|tiller|rake|broom|loader|backhoe|ripper|plow|box\s*blade)\b")
ANY_CODE = re.compile(r"\b((?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9][A-Z0-9-]{3,})\b")  # DCU6770, AP-CB2574
MAKES = [("land pride", "Land Pride"), ("landpride", "Land Pride"), ("kubota", "Kubota"), ("werk brau", "Werk Brau"),
         ("cid", "CID"), ("blue diamond", "Blue Diamond"), ("bradco", "Bradco"), ("woods", "Woods"), ("danuser", "Danuser"),
         ("virnig", "Virnig"), ("stinger", "Stinger"), ("bobcat", "Bobcat"), ("john deere", "John Deere")]
OPTION_CODE = re.compile(r"^\s*(?:(\d+)\s*x\s+)?((?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{3,})\s+(.*)$")  # "K9943A ...", "04MHD18 ..."


JUNK_LINE = re.compile(r"(?i)://|cgi-bin|\bwww\.|\bhttps?\b|\.(?:com|net)\b|\bpage\s+\d+\s+of\s+\d+\b|lansaweb|webevent")
OCR_FOLD = str.maketrans("SOIlBZ", "501182")


def _fold(token: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", token.upper()).translate(OCR_FOLD)


def clean_description(text: str | None, *drop: str | None) -> str | None:
    """A line's description without what has its own column: the make, the model code (OCR variants too), stock
    and serial numbers, and scan noise ("?", "~", "(cid:0)", "Machine")."""
    t = re.sub(r"\(cid:\d+\)", "", text or "")
    gone = {_fold(d) for d in drop if d and len(_fold(d)) >= 3}
    words = []
    for w in t.split():
        f = _fold(w)
        if f and (f in gone or any(len(g) >= 5 and (f.startswith(g) or g.startswith(f)) and len(f) >= 5 for g in gone)):
            continue
        if re.fullmatch(r"[?~*#|]+|(?i:machine|kubota|new)", w):
            continue
        if (re.fullmatch(r"[A-Z0-9]{10,}", w) and re.search(r"\d", w) and re.search(r"[A-Z]", w)) or \
                re.fullmatch(r"KBC[A-Z0-9]{5,}", w):
            continue  # a serial / VIN printed inside the description (Kubota serials start KBC)
        words.append(w)
    out = re.sub(r"\s+", " ", " ".join(words)).strip(" -,;:/~")
    return out or None


def _money(v):
    return None if v is None else round(float(v), 2)


def csv_rows(data: dict, doc_id) -> list[dict]:
    """One quote's lines for the CSV: each machine line, then its options and attachments, with the quote's
    customer, dealer, number and date on every row."""
    rows: list[dict] = []
    equipment: list[str | None] = [None]  # the machine the following lines belong to

    def add(**kw):
        row = {"Doc ID": doc_id, "Line Number": len(rows) + 1, "Equipment": equipment[0]}
        for k, v in kw.items():  # the line columns under their Power BI names
            row[{"Category": "Category", "Make": "Make", "Model #": "Model", "Description": "Description",
                 "Serial #": "Serial Number", "Stock #": "Stock Number", "Hours": "Hours", "Qty": "Quantity",
                 "Unit Price": "Unit Price", "Amount": "Line Amount", "Notes": "Line Notes"}[k]] = v
        rows.append(row)

    for li in data.get("line_items") or []:
        qty = li.get("quantity") or 1
        qty = int(qty) if float(qty).is_integer() else qty
        unit = next((li.get(k) for k in ("base_price", "unit_price") if li.get(k) is not None), None)
        if unit is None and li.get("amount") is not None and not li.get("options"):
            unit = li["amount"] / qty
        machine = is_machine(li.get("model"))
        hours = (li.get("custom_fields") or {}).get("hours")
        equipment[0] = " ".join(x for x in ("Kubota" if machine else None, li.get("model")) if x) or li.get("description")
        add(Category="Machine" if machine else pricing.line_type(li.get("description"), False),
            Make="Kubota" if machine else None, **{"Model #": li.get("model"),
            "Description": clean_description(li.get("description"), li.get("model"), li.get("serial_number"),
                                             li.get("stock_number"), "Kubota"),
            "Serial #": li.get("serial_number"), "Stock #": li.get("stock_number"), "Hours": hours, "Qty": qty,
            "Unit Price": _money(unit), "Amount": _money(None if unit is None else unit * qty),
            "Notes": None if unit is not None else "No price shown"})
        for o in li.get("options") or []:
            name = o.get("name") or ""
            if JUNK_LINE.search(name) or not re.search(r"[A-Za-z]{3}", name):
                continue  # a page footer or web address read as a line
            m = OPTION_CODE.match(name)
            oqty = int(m.group(1)) if m and m.group(1) else 1
            code, desc = (m.group(2), m.group(3)) if m else (None, name)
            if code is None and (c := ANY_CODE.search(name)):  # "AT&T ... MODEM Kubota DCU6770": the code inside
                code = c.group(1)
            make = next((label for word, label in MAKES if re.search(rf"(?i)\b{word}\b", name)), None)
            kind = pricing.line_type(o.get("name"), False)
            category = ("Attachment" if ATTACHMENT_WORDS.search(o.get("name") or "") else "Option / accessory") \
                if kind == "Attachment" else kind
            price = o.get("price")
            add(Category=category, Make=make, **{"Model #": code,
                "Description": clean_description(desc, code, make, o.get("serial_number"), o.get("stock_number"),
                                                 li.get("stock_number"), li.get("serial_number")),
                "Serial #": o.get("serial_number"), "Stock #": o.get("stock_number"), "Hours": None, "Qty": oqty,
                "Unit Price": _money(None if price is None else price / oqty), "Amount": _money(price),
                "Notes": "Included - no separate price shown" if price is None else None})
    if not rows:
        add(Category=None, Make=None, **{"Model #": None, "Description": "No lines read", "Serial #": None,
            "Stock #": None, "Hours": None, "Qty": None, "Unit Price": None, "Amount": None, "Notes": None})
    return rows


def flat_rows(quote: dict, lines: list[dict]) -> list[dict]:
    """A quote's lines with every quote-level field repeated, and "Quote Row" 1 on the first line only."""
    head = {c: quote.get(k) for c, k in QUOTE_CSV}
    return [{**head, **line, "Quote Row": 1 if n == 0 else 0} for n, line in enumerate(lines)]


def _csv_value(v) -> str:
    """Plain values Power BI types cleanly: numbers without thousands separators, ISO dates, empty for none."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else f"{v:.4f}".rstrip("0").rstrip(".")
    return str(_flat(v)).replace("\r", " ").replace("\n", " ")


def to_csv(rows: list[dict]) -> bytes:
    """The flat table: one header row, one row per equipment line, readable by Power BI and Excel."""
    import csv

    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for r in rows:
        w.writerow([_csv_value(r.get(c)) for c in CSV_COLUMNS])
    return buf.getvalue().encode("utf-8-sig")


def all_data(session: Session, base_url: str, statuses: list[str] | None = None, owner_id: str | None = None,
             received_from=None, received_to=None, fmt: str = "xlsx") -> bytes:
    """Every document that has been read (all statuses unless `statuses` narrows it), in the client's layout;
    only those received between the two dates when given. `fmt`: xlsx (all sheets) or csv (the Quotes sheet)."""
    from datetime import datetime, time, timedelta, timezone

    query = select(Document).where(Document.status != DocStatus.SPLIT)
    if received_from is not None:
        query = query.where(Document.created_at >= datetime.combine(received_from, time.min, timezone.utc))
    if received_to is not None:
        query = query.where(Document.created_at < datetime.combine(received_to + timedelta(days=1), time.min, timezone.utc))
    if statuses:
        query = query.where(Document.status.in_(statuses))
    if owner_id is not None:
        query = query.where(Document.owner_id == owner_id)
    docs = session.scalars(query.options(selectinload(Document.record), selectinload(Document.parent))
                           .order_by(Document.id)).all()
    dealers = {d.name: d.number for d in session.scalars(select(Dealer))}
    from app import settings_store

    settings, _v = settings_store.active_data(session)
    with tuning.use(settings):  # the client's checks with their settings (on / off, severity)
        return _all_data(docs, dealers, base_url, fmt)


def _all_data(docs, dealers: dict, base_url: str, fmt: str = "xlsx") -> bytes:
    quotes, units, discounts, fees, lines = [], [], [], [], []
    for d in docs:
        if d.status in (DocStatus.RECEIVED, DocStatus.PROCESSING) and d.record is None:
            continue  # not read yet
        if fmt == "csv" and d.status == DocStatus.IGNORED:
            continue  # the CSV lists quote lines: a page that isn't a quote has none
        data = (d.record.data if d.record else None) or {}
        source, pages = _source(d)
        out = quote_sheets(data, source=source, pages=pages, status=str(d.status), error=d.error,
                           link=f"{base_url.rstrip('/')}/documents/{d.id}", doc_id=d.id,
                           dealer_id=dealers.get((data.get("vendor") or {}).get("name") or ""))
        quotes.append(out["quote"])
        units.extend(out["units"])
        discounts.extend(out["discounts"])
        fees.extend(out["fees"])
        if fmt == "csv":
            lines.extend(flat_rows(out["quote"], csv_rows(data, d.id)))
    return to_csv(lines) if fmt == "csv" else workbook(quotes, units, discounts, fees)
