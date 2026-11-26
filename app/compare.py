"""Field-by-field differences between two extractions of the same quote (before and after a reprocess or a trial)."""
from __future__ import annotations

HEADER = [
    ("document_number", "Quote number"), ("document_date", "Quote date"), ("valid_until", "Valid until"),
    ("vendor.name", "Dealer"), ("buyer.name", "Customer"), ("buyer.state", "Customer state"),
    ("subtotal", "Subtotal"), ("discount_total", "Discount"), ("tax_total", "Sales tax"), ("other_charges", "Fees"),
    ("trade_in", "Trade-in"), ("down_payment", "Down payment"), ("total", "Total"), ("margin_amount", "Margin By"), ("margin_percent", "Margin By %"),
    ("notes", "Notes"),
]
LINE = [("model", "model"), ("series", "series"), ("description", "description"), ("quantity", "quantity"),
        ("base_price", "base price"), ("unit_price", "unit price"), ("amount", "amount")]


def _get(d: dict | None, path: str):
    for part in path.split("."):
        d = (d or {}).get(part) if isinstance(d, dict) else None
    return d


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < 0.005
    norm = lambda v: v.strip() if isinstance(v, str) else v  # noqa: E731
    return (norm(a) or None) == (norm(b) or None)


def _options(li: dict | None) -> str | None:
    opts = (li or {}).get("options") or []
    return "; ".join(f"{o.get('name')} ({o['price']:,.2f})" if o.get("price") is not None else str(o.get("name"))
                     for o in opts) or None


def changes(before: dict | None, after: dict | None) -> list[dict]:
    """[{field, label, before, after}] for every value that differs. Empty when either side is missing."""
    if not before or not after:
        return []
    out = [{"field": f, "label": label, "before": _get(before, f), "after": _get(after, f)}
           for f, label in HEADER if not _same(_get(before, f), _get(after, f))]
    cb, ca = before.get("custom_fields") or {}, after.get("custom_fields") or {}
    out += [{"field": f"custom_fields.{k}", "label": k.replace("_", " ").capitalize(), "before": cb.get(k), "after": ca.get(k)}
            for k in sorted({*cb, *ca}) if not _same(cb.get(k), ca.get(k))]
    lb, la = before.get("line_items") or [], after.get("line_items") or []
    if len(lb) != len(la):
        out.append({"field": "line_items", "label": "Number of lines", "before": len(lb), "after": len(la)})
    for i in range(max(len(lb), len(la))):
        b, a = (lb[i] if i < len(lb) else None), (la[i] if i < len(la) else None)
        for f, label in LINE:
            vb, va = (b or {}).get(f), (a or {}).get(f)
            if not _same(vb, va):
                out.append({"field": f"line_items[{i}].{f}", "label": f"Line {i + 1} {label}", "before": vb, "after": va})
        for k in sorted({*((b or {}).get("custom_fields") or {}), *((a or {}).get("custom_fields") or {})}):
            vb, va = ((b or {}).get("custom_fields") or {}).get(k), ((a or {}).get("custom_fields") or {}).get(k)
            if not _same(vb, va):
                out.append({"field": f"line_items[{i}].custom_fields.{k}", "label": f"Line {i + 1} {k.replace('_', ' ')}",
                            "before": vb, "after": va})
        if not _same(_options(b), _options(a)):
            out.append({"field": f"line_items[{i}].options", "label": f"Line {i + 1} options", "before": _options(b),
                        "after": _options(a)})
    return out
