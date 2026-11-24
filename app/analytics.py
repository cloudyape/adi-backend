"""Business analytics for the dashboard: quote volume and value over time, dealers, series mix,
margins, and how the extraction pipeline is doing. Computed in Python over accepted records; fine
for tens of thousands of quotes."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Document, FinancialRecord
from app.pipeline.kubota import ktc_series
from app.schemas import DocStatus

ACCEPTED = (DocStatus.EXTRACTED, DocStatus.APPROVED)
MARGIN_BINS = [(None, 0), (0, 5), (5, 10), (10, 15), (15, 20), (20, 25), (25, None)]


def _bin_label(lo: float | None, hi: float | None) -> str:
    if lo is None:
        return f"< {hi}%"
    if hi is None:
        return f"{lo}%+"
    return f"{lo}–{hi}%"


def _series_of(record: FinancialRecord) -> str | None:
    for li in record.line_items:
        s = ktc_series(li.model or "") if li.model else None
        if s:
            return s
        if li.series:
            return li.series
    return None


def analytics(session: Session, months: int = 12) -> dict:
    docs = session.scalars(select(Document)).all()
    leaf = [d for d in docs if d.status not in (DocStatus.SPLIT,)]
    records = session.scalars(
        select(FinancialRecord).join(Document).where(Document.status.in_(ACCEPTED))
        .options(selectinload(FinancialRecord.line_items))).all()

    # Pipeline outcome for every quote (merged PDFs count through their quotes)
    status = Counter(str(d.status) for d in leaf)
    pipeline = [
        {"key": "auto", "label": "Auto-accepted", "count": status.get(DocStatus.EXTRACTED, 0)},
        {"key": "approved", "label": "Approved by reviewer", "count": status.get(DocStatus.APPROVED, 0)},
        {"key": "review", "label": "Waiting for review", "count": status.get(DocStatus.NEEDS_REVIEW, 0)},
        {"key": "failed", "label": "Failed", "count": status.get(DocStatus.FAILED, 0)},
        {"key": "duplicate", "label": "Duplicate", "count": status.get(DocStatus.DUPLICATE, 0)},
    ]

    # Monthly volume and value by quote date
    by_month: dict[str, dict] = defaultdict(lambda: {"quotes": 0, "value": 0.0})
    for r in records:
        if r.document_date and len(r.document_date) >= 7:
            m = by_month[r.document_date[:7]]
            m["quotes"] += 1
            m["value"] += r.total or 0
    keys: list[str] = []
    if by_month:  # a continuous run of months ending at the latest quote, so gaps show as zero
        y, m = map(int, max(by_month).split("-"))
        for _ in range(months):
            keys.insert(0, f"{y:04d}-{m:02d}")
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    monthly = [{"month": k, "quotes": by_month[k]["quotes"], "value": round(by_month[k]["value"], 2)} for k in keys]

    # Dealers by quoted value
    dealers: dict[str, dict] = defaultdict(lambda: {"quotes": 0, "value": 0.0, "margins": []})
    for r in records:
        name = (r.vendor_name or "Unknown dealer").strip()
        d = dealers[name]
        d["quotes"] += 1
        d["value"] += r.total or 0
        if r.margin_percent is not None:
            d["margins"].append(r.margin_percent)
    top = sorted(dealers.items(), key=lambda kv: kv[1]["value"], reverse=True)
    dealer_rows = [{"dealer": n, "quotes": v["quotes"], "value": round(v["value"], 2),
                    "avg_margin_percent": round(sum(v["margins"]) / len(v["margins"]), 1) if v["margins"] else None}
                   for n, v in top[:10]]

    # Series mix
    series: dict[str, dict] = defaultdict(lambda: {"quotes": 0, "value": 0.0})
    for r in records:
        s = _series_of(r) or "Other"
        series[s]["quotes"] += 1
        series[s]["value"] += r.total or 0
    series_rows = sorted(({"series": k, **v, "value": round(v["value"], 2)} for k, v in series.items()),
                         key=lambda x: x["value"], reverse=True)

    # Margin distribution
    margins = [r.margin_percent for r in records if r.margin_percent is not None]
    bins = []
    for lo, hi in MARGIN_BINS:
        n = sum(1 for m in margins if (lo is None or m >= lo) and (hi is None or m < hi))
        bins.append({"bin": _bin_label(lo, hi), "count": n})

    # Throughput: documents received per day over the last 30 days, and spend
    today = datetime.now(timezone.utc).date()
    days = [today - timedelta(days=i) for i in range(29, -1, -1)]
    per_day = Counter()
    cost_day: dict = defaultdict(float)
    for d in docs:
        if d.created_at:
            day = d.created_at.date()
            if d.status != DocStatus.SPLIT:
                per_day[day] += 1
            cost_day[day] += d.total_cost_usd or 0
    throughput = [{"day": x.isoformat(), "documents": per_day.get(x, 0), "cost": round(cost_day.get(x, 0), 4)} for x in days]

    # Processing time for finished quotes (received -> last update)
    secs = sorted((d.updated_at - d.created_at).total_seconds() for d in leaf
                  if d.updated_at and d.created_at and d.status in (*ACCEPTED, DocStatus.NEEDS_REVIEW))
    median_secs = secs[len(secs) // 2] if secs else None

    total_value = sum(r.total or 0 for r in records)
    processed = sum(p["count"] for p in pipeline)
    cost = sum(d.total_cost_usd or 0 for d in docs)
    return {
        "kpis": {
            "quotes": len(records),
            "quoted_value": round(total_value, 2),
            "avg_quote_value": round(total_value / len(records), 2) if records else None,
            "avg_margin_percent": round(sum(margins) / len(margins), 1) if margins else None,
            "straight_through_rate": round(status.get(DocStatus.EXTRACTED, 0) / processed, 3) if processed else None,
            "median_processing_seconds": round(median_secs, 1) if median_secs is not None else None,
            "spend_usd": round(cost, 2),
            "cost_per_quote_usd": round(cost / processed, 4) if processed else None,
            "dealers": len(dealers),
        },
        "pipeline": pipeline,
        "monthly": monthly,
        "dealers": dealer_rows,
        "series": series_rows,
        "margin_bins": bins,
        "throughput": throughput,
    }
