"""The CE team's quote table ("KTC CE Quotes"): one row per quoted machine, in their column order.

Base Price is the equipment price before quote-level discounts: machine + priced options, so
Base Price - Discount = Subtotal.

Discounts are reported as a positive amount that was subtracted. Margin By = base price - Pricebook dealer
net for the model, Margin By % = margin / base price; "MODEL NOT FOUND" when the model isn't in the active
price file. Two identical units on one quote are reported per unit (totals divided by the quantity).
"""
from __future__ import annotations

import io
import re
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Dealer, Document
from app.pipeline.kubota import is_machine, ktc_series
from app.schemas import DocStatus

COLUMNS = ["Quote Date", "Series", "Model", "Options", "Base Price", "Discount", "Subtotal", "Sales Tax / Fee",
           "Total Price", "Margin by $", "Margin by %", "CEBDM", "Dealer Name", "Customer Name", "Customer State",
           "Sales Region", "Attachment URL", "Comments/Notes", "Machine Price", "Options Total", "Stock Number", "Serial Number", "Financing / Offers",
           "Status", "Document ID"]


def _equipment_price(li: dict) -> float | None:
    """Machine + priced options, before quote-level discounts (the team's Base Price)."""
    if li.get("base_price") is not None:
        return li["base_price"] + sum(o.get("price") or 0 for o in li.get("options") or [])
    return li.get("unit_price")


def offers_text(offers: list[dict] | None) -> str | None:
    """'4.99% APR 84 months; 60 payments of $2,109.26; Rebate $2,500' - the quote's financing and incentive offers."""
    def num(v):
        try:
            return None if v in (None, "") else float(v)
        except (TypeError, ValueError):
            return None

    parts = []
    for raw in offers or []:
        o = {**raw, **{k: num(raw.get(k)) for k in ("percent", "amount", "term_months", "monthly_payment")}}
        bits = []
        if o.get("percent") is not None:
            bits.append(f"{o['percent']:g}%{' APR' if o.get('kind') in ('finance_rate', 'payment_plan') else ''}")
        if o.get("term_months"):
            bits.append(f"{o['term_months']:g} months")
        if o.get("monthly_payment"):
            bits.append(f"${o['monthly_payment']:,.2f}/month")
        if o.get("amount"):
            bits.append(f"{'financed ' if o.get('kind') == 'payment_plan' else ''}${o['amount']:,.2f}")
        label = "Rebate" if o.get("kind") == "rebate" else "Cash discount" if o.get("kind") == "cash_discount" else ""
        has_figure = any(o.get(k) for k in ("percent", "amount", "monthly_payment"))
        # without a rate or a money figure the structured fields say little ("1 months"): show it as printed
        text = (" ".join(x for x in [label, *bits] if x) if has_figure else "") or (o.get("description") or "").strip() \
            or " ".join(x for x in [label, *bits] if x)
        if text:
            parts.append(text)
    return "; ".join(parts) or None


def _r(v):
    return None if v is None else round(float(v), 2)


def rows(session: Session, base_url: str, statuses: list[str] | None = None, cost_lookup=None) -> list[dict]:
    statuses = statuses or [DocStatus.EXTRACTED, DocStatus.APPROVED, DocStatus.NEEDS_REVIEW]
    dealers = {d.name: d for d in session.scalars(select(Dealer))}
    docs = session.scalars(select(Document).where(Document.status.in_(statuses))
                           .options(selectinload(Document.record)).order_by(Document.id)).all()
    out = []
    for doc in docs:
        if not doc.record:
            continue
        dealer = dealers.get(((doc.record.data or {}).get("vendor") or {}).get("name") or "")
        out.extend(doc_rows(doc.record.data or {}, doc.id, doc.status, doc.error, dealer, base_url, cost_lookup))
    return out


def doc_rows(data: dict, doc_id, status, error, dealer, base_url: str, cost_lookup=None) -> list[dict]:
    """One quote's rows in the CE team's KTC CE Quotes columns: one row per quoted machine."""
    out = []
    lines = [li for li in data.get("line_items") or [] if li.get("model") or li.get("base_price")]
    # One row per quoted machine: lines with a machine model (a known series). Other priced lines are
    # attachments or packages that belong to the machine, so they stay out of the per-machine split.
    machines = [li for li in lines if is_machine(li.get("model"))]
    # "KX080 HYD THUMB KIT" / "SVL75" beside "KX080-5R3" / "SVL75-3HFWRCC": an attachment line, not a machine
    machines = [m for m in machines if not any(
        o is not m and len(o.get("model") or "") > len(m.get("model") or "") and
        (o.get("model") or "").upper().replace("-", "").startswith((m.get("model") or "").upper().replace("-", "")[:5])
        for o in machines)]
    items = machines or lines[:1] or [{}]
    flat = data.get("line_items") or []
    if not machines and len(flat) >= 2 and not any(li.get("model") or li.get("options") for li in flat):
        # no model code anywhere (a handwritten or non-equipment quote): list every line under Options so
        # the sheet still shows what was quoted
        priced = [li for li in flat if li.get("description")]
        if priced:
            items = [{"options": [{"name": li["description"], "price": next(
                (li.get(k) for k in ("amount", "base_price", "unit_price") if li.get(k) is not None), None)}
                for li in priced]}]
            lines = []
    extras = [li for li in lines if not any(li is m for m in items)]
    if extras and len(items) == 1 and items[0]:
        # attachment lines priced on their own: part of the one machine's equipment price and options
        main = dict(items[0])
        main["options"] = list(main.get("options") or []) + [
            {"name": li.get("description") or li.get("model"), "price": _equipment_price(li)} for li in extras]
        items = [main]
    qty = items[0].get("quantity") or 1 if len(items) == 1 else 1
    per = lambda v: None if v is None else v / qty  # noqa: E731
    tax_fee = None
    if data.get("tax_total") is not None or data.get("other_charges") is not None:
        tax_fee = (data.get("tax_total") or 0) + (data.get("other_charges") or 0)
    dealer_name = (data.get("vendor") or {}).get("name")
    # Several different machines on one quote: the sheet gives each machine its share of the quote's
    # discount, subtotal, tax and total, in proportion to its equipment price.
    eq = [(_equipment_price(li) or 0) * (li.get("quantity") or 1) for li in items]
    whole = sum(eq)
    for li, share_base in zip(items, eq):
        share = share_base / whole if len(items) > 1 and whole else 1.0
        part = (lambda v, s=share: None if v is None else v * s)
        model = li.get("model")
        margin, pct = li.get("margin_amount"), li.get("margin_percent")
        if cost_lookup is not None and model and margin is None and cost_lookup.cost(model) is None:
            margin = "MODEL NOT FOUND"
        notes = [n for n in (data.get("notes"), error if status == DocStatus.NEEDS_REVIEW else None) if n]
        if qty > 1:
            notes.insert(0, f"{qty:g} identical units quoted; totals divided by quantity {qty:g}.")
        if data.get("trade_in"):
            notes.append(f"Trade-in allowance {data['trade_in']:,.2f}.")
        if data.get("down_payment"):
            notes.append(f"Down payment {data['down_payment']:,.2f}.")
        out.append({
            "Quote Date": date.fromisoformat(data["document_date"]) if data.get("document_date") else None,
            "Series": ktc_series(model), "Model": model,
            "Options": ", ".join(o.get("name") for o in li.get("options") or [] if o.get("name")) or None,
            "Base Price": _r(_equipment_price(li)),
            "Discount": _r(part(per(data.get("discount_total")))),
            "Subtotal": _r(part(per(data.get("subtotal")))),
            "Sales Tax / Fee": _r(part(per(tax_fee))),
            "Total Price": _r(part(per(data.get("total")))),
            "Margin by $": margin if isinstance(margin, str) else _r(margin),
            "Margin by %": None if pct is None else round(pct / 100, 4),
            "CEBDM": dealer.cebdm if dealer else None, "Dealer Name": dealer_name,
            "Customer Name": (data.get("buyer") or {}).get("name"),
            "Customer State": (data.get("buyer") or {}).get("state"),
            "Sales Region": dealer.region if dealer else None,
            "Attachment URL": f"{base_url.rstrip('/')}/api/documents/{doc_id}/file",
            "Comments/Notes": " ".join(notes)[:1000] or None,
            "Machine Price": _r(li.get("base_price")),
            "Options Total": _r(sum(o.get("price") or 0 for o in li.get("options") or [])) if li.get("options") else None,
            "Stock Number": li.get("stock_number"), "Serial Number": li.get("serial_number"),
            "Financing / Offers": offers_text(data.get("offers")),
            "Status": status, "Document ID": doc_id,
        })
    return out


ITEM_CODE = re.compile(r"^\s*((?:AP-|DSB-)?[A-Z]{0,4}\d{3,}[A-Z0-9-]*)\s+(.*)$", re.I)
LINE_COLUMNS = ["Document ID", "File", "Dealer Name", "Quote No.", "Quote Date", "Line", "Item Code",
                "Description", "Stock No.", "Serial No.", "Qty", "Price", "Status"]


def quote_lines(session: Session, statuses: list[str] | None = None) -> list[dict]:
    """Every line of every quote's item table, flat and in order: each machine, then its options and attachments
    (including $0 lines)."""
    statuses = statuses or [DocStatus.EXTRACTED, DocStatus.APPROVED, DocStatus.NEEDS_REVIEW]
    docs = session.scalars(select(Document).where(Document.status.in_(statuses))
                           .options(selectinload(Document.record)).order_by(Document.id)).all()
    out = []
    for doc in docs:
        if not doc.record:
            continue
        data = doc.record.data or {}
        n = 0
        common = {"Document ID": doc.id, "File": doc.filename, "Dealer Name": (data.get("vendor") or {}).get("name"),
                  "Quote No.": data.get("document_number"),
                  "Quote Date": date.fromisoformat(data["document_date"]) if data.get("document_date") else None,
                  "Status": doc.status}
        for li in data.get("line_items") or []:
            n += 1
            price = li.get("base_price") if li.get("base_price") is not None else li.get("unit_price")
            out.append({**common, "Line": n,
                        "Item Code": li.get("model"), "Description": li.get("description"),
                        "Stock No.": li.get("stock_number"), "Serial No.": li.get("serial_number"),
                        "Qty": li.get("quantity"), "Price": _r(price)})
            for o in li.get("options") or []:
                n += 1
                m = ITEM_CODE.match(o.get("name") or "")
                out.append({**common, "Line": n, "Item Code": m.group(1) if m else None,
                            "Description": m.group(2) if m else o.get("name"), "Stock No.": o.get("stock_number"),
                            "Serial No.": o.get("serial_number"), "Qty": 1, "Price": _r(o.get("price"))})
    return out


def to_xlsx(table: list[dict], lines: list[dict] | None = None) -> bytes:
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "KTC CE Quotes"
    ws.append(COLUMNS)
    for c in ws[1]:
        c.font = Font(bold=True)
    for row in table:
        ws.append([row.get(c) for c in COLUMNS])
        link = ws.cell(ws.max_row, COLUMNS.index("Attachment URL") + 1)
        if link.value:
            link.hyperlink, link.value = link.value, "Link"
    for col, fmt in (("Quote Date", "yyyy-mm-dd"), ("Margin by %", "0.0%")):
        for cell in ws[openpyxl.utils.get_column_letter(COLUMNS.index(col) + 1)][1:]:
            cell.number_format = fmt
    for col in ("Base Price", "Discount", "Subtotal", "Sales Tax / Fee", "Total Price", "Margin by $"):
        for cell in ws[openpyxl.utils.get_column_letter(COLUMNS.index(col) + 1)][1:]:
            cell.number_format = "#,##0.00"
    ws.freeze_panes = "A2"
    if lines is not None:
        lw = wb.create_sheet("Quote lines")
        lw.append(LINE_COLUMNS)
        for c in lw[1]:
            c.font = Font(bold=True)
        for row in lines:
            lw.append([row.get(c) for c in LINE_COLUMNS])
        for cell in lw[openpyxl.utils.get_column_letter(LINE_COLUMNS.index("Price") + 1)][1:]:
            cell.number_format = "#,##0.00"
        for cell in lw[openpyxl.utils.get_column_letter(LINE_COLUMNS.index("Quote Date") + 1)][1:]:
            cell.number_format = "yyyy-mm-dd"
        lw.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


