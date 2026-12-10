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
    q: dict = {}
    G = lambda group, field, value: q.__setitem__((group, field), value)  # noqa: E731
    G("Document", "Source file", source)
    G("Document", "Pages", pages)
    G("Document", "Document type", data.get("client_document_type") or pricing.client_document_type("", data.get("document_type")))
    G("Document", "Quote / document date", data.get("document_date"))
    G("Document", "Quote / document number", data.get("document_number"))
    G("Dealer & customer", "Dealer name", vendor.get("name"))
    G("Dealer & customer", "Dealer ID", dealer_id)
    G("Dealer & customer", "Customer state", buyer.get("state"))
    G("Dealer & customer", "Customer name", buyer.get("name"))
    G("Dealer & customer", "Salesperson", data.get("salesperson") or cf.get("salesperson"))
    G("Equipment", "Models", ", ".join(dict.fromkeys(u["model"] for u in machines if u["model"])) or None)
    G("Equipment", "Machine units", len(machines) or None)
    G("Discounts & programs", "Discounts total", discount_sum or None)
    G("Discounts & programs", "Dealer-funded", calc["dealer_discounts"] or None)
    G("Discounts & programs", "Kubota-funded", calc["kubota_discounts"] or None)
    G("Discounts & programs", "Unclear-funded", calc["unclear_discounts"] or None)
    G("Discounts & programs", "Finance-rate programs (not in price)", calc["finance_programs"] or None)
    G("Discounts & programs", "Program / bulletin numbers", ", ".join(data.get("program_numbers") or []) or None)
    G("Fees & taxes", "Dealer fees", calc["dealer_fees"] or None)
    G("Fees & taxes", "Card processing fees", calc["card_fees"])
    G("Fees & taxes", "Government fees & taxes", calc["government"])
    G("Fees & taxes", "Insurance (not in price)", calc["insurance"])
    G("Fees & taxes", "Extended warranty purchased", calc["warranty"])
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
    G("Totals as printed", "Dealer subtotal (printed)", data.get("subtotal"))
    G("Totals as printed", "Dealer total (printed)", data.get("total"))
    excluded = str(q[("Document", "Document type")] or "").startswith("Other (")  # credit contract, tax cert, ID
    if excluded:
        calc.update(nsp=None, nsp_with_dealer_fees=None, otd=None, nsp_basis="not a pricing document: excluded")
    G("Calculated", "Net Selling Price", calc["nsp"])
    G("Calculated", "NSP incl. dealer fees", calc["nsp_with_dealer_fees"])
    G("Calculated", "Out-the-door price", calc["otd"])
    G("Calculated", "NSP based on", calc["nsp_basis"])
    values = {"Document type": q[("Document", "Document type")], "Quote date": data.get("document_date"),
              "Dealer": vendor.get("name"), "Customer state": buyer.get("state"),
              "Model": q[("Equipment", "Models")], "Quantity": len(machines) or None,
              "Selling price": machines[0]["selling_price"] if machines else None, "Discounts": discount_sum,
              "Trade value": data.get("trade_in"), "Net Selling Price": calc["nsp"], "Out-the-door price": calc["otd"]}
    states = pricing.quality(values, status, error, calc, issues)
    for field, state in states.items():
        G("Quality (critical fields)", f"{field} – quality", state)
    G("Quality (critical fields)", "Trusted (all critical confirmed)",
      "No (not a pricing document)" if excluded else "Yes" if all(s == pricing.CONFIRMED for s in states.values()) else "No")
    G("Context", "Won / lost status", None)  # from Kubota's retail records, when provided
    G("Context", "Competitor mentioned", data.get("competitor"))
    O = "Other extracted fields"
    for label, k in (("Valid until", "valid_until"), ("PO number", "po_number"), ("Currency", "currency"),
                     ("Tax (printed)", "tax_total"), ("Other fees (printed)", "other_charges"), ("Shipping", "shipping"),
                     ("Margin $", "margin_amount"), ("Margin %", "margin_percent"), ("Payment terms", "payment_terms")):
        G(O, label, data.get(k))
    for who, party in (("Dealer", vendor), ("Customer", buyer)):
        for label in ("address", "phone", "email", "website"):
            G(O, f"{who} {label}", party.get(label))
    G(O, "Offers printed", _flat([o.get("description") or _flat(o) for o in data.get("offers") or []]))
    G(O, "Notes", data.get("notes"))
    for f in tuning.custom_fields("quote"):
        if f["key"] not in ("salesperson", "payoff_amount", "finance_apr", "finance_term_months", "monthly_payment",
                            "amount_financed"):
            G(O, f["label"], _flat(cf.get(f["key"])))
    G("Review", "Status", status)
    G("Review", "Review note", (error or "")[:500] or None)
    G("Review", "Client field checks", "; ".join(f"[{i['severity']}] {i['message']}" for i in issues)[:500] or None)
    G("Review", "Link", link)
    G("Review", "Document ID", doc_id)

    common = {"Source file": source, "Pages": pages, "Quote / document number": data.get("document_number"),
              "Dealer name": vendor.get("name")}
    units = []
    for n, u in enumerate(calc["units"], 1):
        row = {**common, "Line": n, "Line type": u["type"], "Model": u["model"], "Description": u["description"],
               "Quantity": u["quantity"], "List price per line": u["list_price"], "Selling price per line": u["selling_price"],
               "Line discount (already in selling price)": u["line_discount"],
               "Net Selling Price (line)": u.get("nsp"), "Serial number": u["serial"], "Stock number": u["stock"],
               "Attachment of": u["options_of"]}
        for f in tuning.custom_fields("line"):
            row[f["label"]] = _flat(u["custom"].get(f["key"]))
        units.append(row)
    models = [li.get("model") for li in items if li.get("model")]

    def applies_to(label: str | None) -> str:
        norm = (label or "").upper().replace("-", "").replace(" ", "")
        hit = next((m for m in models if m.upper().replace("-", "").replace(" ", "")[:5] in norm), None)
        return f"Line: {hit}" if hit else "Quote"

    discounts = [{**common, "Original label": d.get("label"), "Applies to": applies_to(d.get("label")),
                  "Discount amount": d.get("amount"),
                  "Funding source": d.get("funding"), "Discount type": d.get("type"),
                  "Program / bulletin number": d.get("program"),
                  "In Net Selling Price": ("Already in the selling price" if d.get("netted") else "Subtracted")
                  if d.get("nsp") == "Subtract" else "Not included (finance program)",
                  "Quality": pricing.UNRESOLVED if d.get("funding") == "Unclear" else states["Discounts"]}
                 for d in calc["discounts"]]
    fees = [{**common, "Original label": f.get("label"), "Amount": f.get("amount"), "Fee category": f.get("category"),
             "Offered but declined": "Yes" if f.get("declined") else None, "In Net Selling Price": "No",
             "In out-the-door price": "Yes" if f.get("otd") == "Include" else "No"} for f in calc["fees"]]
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
        if group in ("Review", "Quality (critical fields)", "Other extracted fields"):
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
    ("Dealer & customer", "Dealer name → Dealer ID", "Quote", "Critical", "Quotes: Dealer name, Dealer ID (from the dealer list)"),
    ("Dealer & customer", "Customer state", "Quote", "Critical", "Quotes: Customer state"),
    ("Dealer & customer", "Customer name", "Quote", "Important", "Quotes: Customer name"),
    ("Dealer & customer", "Salesperson", "Quote", "Optional", "Quotes: Salesperson"),
    ("Equipment", "Model", "Line", "Critical", "Line items: Model"),
    ("Equipment", "Line type", "Line", "Critical", "Line items: Line type"),
    ("Equipment", "Quantity", "Line", "Critical", "Line items: one row per unit, Quantity 1"),
    ("Equipment", "Selling price per line", "Line", "Critical", "Line items: Selling price per line"),
    ("Equipment", "List price per line", "Line", "Important", "Line items: List price per line"),
    ("Equipment", "Serial number", "Line", "Important", "Line items: Serial number"),
    ("Equipment", "Description", "Line", "Optional", "Line items: Description"),
    ("Discounts", "Discount amount", "Quote/Line", "Critical", "Discounts: Discount amount"),
    ("Discounts", "Funding source", "Quote/Line", "Critical", "Discounts: Funding source, Discount type"),
    ("Discounts", "Program / bulletin number", "Quote/Line", "Critical", "Discounts: Program / bulletin number"),
    ("Discounts", "Original label", "Quote/Line", "Important", "Discounts: Original label"),
    ("Fees & taxes", "Fee / tax amount", "Quote", "Important", "Fees & taxes: Amount"),
    ("Fees & taxes", "Fee category", "Quote", "Important", "Fees & taxes: Fee category"),
    ("Trade-in", "Trade value", "Quote", "Critical", "Quotes: Trade value"),
    ("Trade-in", "Trade payoff", "Quote", "Important", "Quotes: Trade payoff"),
    ("Trade-in", "Trade make / model", "Quote", "Optional", "Quotes: Trade make / model"),
    ("Payment", "Cash vs. finance", "Quote", "Important", "Quotes: Cash vs. finance"),
    ("Payment", "Finance program code", "Quote", "Important", "Quotes: Finance program code"),
    ("Payment", "Down payment, APR, term", "Quote", "Optional", "Quotes: Down payment, APR %, Term (months)"),
    ("Printed totals", "Dealer subtotal / total as printed", "Quote", "Important", "Quotes: Dealer subtotal / total (printed)"),
    ("Calculated", "Net Selling Price", "Quote/Line", "Critical", "Quotes: Net Selling Price; Line items: Net Selling Price (line)"),
    ("Calculated", "Out-the-door price", "Quote", "Critical", "Quotes: Out-the-door price"),
    ("Calculated", "Quality state (per critical field)", "Field", "Critical", "Quotes: Quality (critical fields) columns"),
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


def all_data(session: Session, base_url: str, statuses: list[str] | None = None, owner_id: str | None = None) -> bytes:
    """Every document that has been read (all statuses unless `statuses` narrows it), in the client's layout."""
    query = select(Document).where(Document.status != DocStatus.SPLIT)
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
        return _all_data(docs, dealers, base_url)


def _all_data(docs, dealers: dict, base_url: str) -> bytes:
    quotes, units, discounts, fees = [], [], [], []
    for d in docs:
        if d.status in (DocStatus.RECEIVED, DocStatus.PROCESSING) and d.record is None:
            continue  # not read yet
        data = (d.record.data if d.record else None) or {}
        source, pages = _source(d)
        out = quote_sheets(data, source=source, pages=pages, status=str(d.status), error=d.error,
                           link=f"{base_url.rstrip('/')}/documents/{d.id}", doc_id=d.id,
                           dealer_id=dealers.get((data.get("vendor") or {}).get("name") or ""))
        quotes.append(out["quote"])
        units.extend(out["units"])
        discounts.extend(out["discounts"])
        fees.extend(out["fees"])
    return workbook(quotes, units, discounts, fees)
