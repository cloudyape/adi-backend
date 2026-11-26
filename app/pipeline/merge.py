"""Combine extractions: keep the primary's values, fill its gaps from secondaries.

Used so that (a) Azure's invoice model gets validity dates, fees and dealer-quote fields that only our
rules find, and (b) the fallback reuses whatever earlier tiers got right.
"""
from __future__ import annotations

from app.schemas import DocType, ExtractedDocument, LineItem, Party

SCALARS = [
    "document_number", "document_date", "due_date", "valid_until", "po_number", "currency", "subtotal",
    "discount_total", "tax_total", "shipping", "round_off", "total",
    "payment_terms", "margin_amount", "margin_percent", "other_charges", "trade_in", "down_payment", "notes",
]


def _merge_party(primary: Party, other: Party) -> Party:
    data = primary.model_dump()
    for k, v in other.model_dump().items():
        if data.get(k) in (None, "") and v not in (None, ""):
            data[k] = v
    return Party(**data)


def merge(primary: ExtractedDocument, *others: ExtractedDocument | None) -> ExtractedDocument:
    out = primary.model_copy(deep=True)
    for other in filter(None, others):
        if out.document_type == DocType.OTHER and other.document_type != DocType.OTHER:
            out.document_type = other.document_type
        for f in SCALARS:
            if getattr(out, f) in (None, "") and getattr(other, f) not in (None, ""):
                setattr(out, f, getattr(other, f))
        for k, v in other.custom_fields.items():
            if out.custom_fields.get(k) in (None, "") and v not in (None, ""):
                out.custom_fields[k] = v
        out.vendor = _merge_party(out.vendor, other.vendor)
        out.buyer = _merge_party(out.buyer, other.buyer)
        if not out.line_items and other.line_items:
            out.line_items = [li.model_copy(deep=True) for li in other.line_items]
        elif len(out.line_items) == len(other.line_items):
            for li, oli in zip(out.line_items, other.line_items):
                for k in LineItem.model_fields:
                    v = getattr(oli, k)
                    if k == "options":
                        if not li.options and v:
                            li.options = [o.model_copy() for o in v]
                    elif getattr(li, k) is None and v is not None:
                        setattr(li, k, v)
    return out
