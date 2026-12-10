"""REST API for the dashboard and downstream systems (ERP / accounting)."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import Integer, and_, cast, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app import compare, settings_store, tuning, worker
from app.auth import ADMIN, WORKER, User, authenticate, current_user
from app.config import get_settings
from app.db import get_session, init_db
from app.ingestion.graph import GraphNotConfigured
from app.models import Document, ExtractionAttempt, FinancialRecord, ReviewAction
from app.pipeline.preprocess import _tesseract_available
from app.schemas import DocStatus, ExtractedDocument
from app.models import Dealer, PriceEntry, PriceFile
from app.models import SettingsTest
from app.service import (delete_document, guess_mime, import_price_file, mark_for_reprocess, packet_summary,
                         recompute_margins, rejected_rows, rejected_xlsx, reprocess_selection, review, store_document,
                         trial_candidates)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    worker.start()
    worker.start_poller()
    yield
    worker.stop()


log = logging.getLogger(__name__)

app = FastAPI(title="Dealer Quote Parsing", version="0.1.0", lifespan=lifespan, dependencies=[Depends(authenticate)])
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])


# ---------- serializers ----------
BUSY = ("received", "processing")


def packet_progress(session: Session, parent_ids: list[int]) -> dict[int, dict]:
    """For merged PDFs: how many of their quotes are finished, for the progress bar."""
    if not parent_ids:
        return {}
    rows = session.execute(select(Document.parent_id, Document.status, func.count()).where(
        Document.parent_id.in_(parent_ids)).group_by(Document.parent_id, Document.status)).all()
    out: dict[int, dict] = {}
    for pid, status, n in rows:
        p = out.setdefault(pid, {"total": 0, "done": 0})
        p["total"] += n
        p["done"] += 0 if status in BUSY else n
    return out


def progress_of(session: Session, ids: list[int]) -> dict[int, tuple[str | None, int | None]]:
    from app.models import DocumentProgress

    if not ids:
        return {}
    return {p.document_id: (p.stage, p.percent)
            for p in session.scalars(select(DocumentProgress).where(DocumentProgress.document_id.in_(ids)))}


def doc_summary(d: Document, packet: dict | None = None, prog: tuple | None = None) -> dict:
    rec = d.record
    stage, percent = prog if prog and d.status in BUSY else (None, None)
    return {
        "stage": stage, "progress": percent,
        "packet_progress": packet,
        "id": d.id, "filename": d.filename, "mime_type": d.mime_type, "source": d.source, "status": d.status,
        "doc_type": d.doc_type, "complexity": d.complexity, "complexity_score": d.complexity_score,
        "final_engine": d.final_engine, "confidence": d.confidence, "total_cost_usd": d.total_cost_usd,
        "error": d.error, "created_at": d.created_at, "updated_at": d.updated_at,
        "email_subject": d.email.subject if d.email else None, "email_sender": d.email.sender if d.email else None,
        "vendor_name": rec.vendor_name if rec else None, "document_number": rec.document_number if rec else None,
        "document_date": rec.document_date if rec else None, "total": rec.total if rec else None,
        "down_payment": rec.down_payment if rec else None,
        "currency": rec.currency if rec else None,
        "parent_id": d.parent_id, "page_start": d.page_start, "page_end": d.page_end,
        "settings_version": d.settings_version,
        "owner_email": d.owner_email, "owner_name": d.owner_name, "owner_role": d.owner_role,
    }


def doc_detail(d: Document) -> dict:
    from sqlalchemy.orm import object_session

    packet = ({"total": len(d.children), "done": sum(1 for c in d.children if c.status not in BUSY)}
              if d.children else None)
    session = object_session(d)
    prog = progress_of(session, [d.id] + [c.id for c in d.children if c.status in BUSY]) if session else {}
    return doc_summary(d, packet, prog.get(d.id)) | {
        "identification_confidence": d.identification_confidence,
        "complexity_reasons": d.complexity_reasons, "features": d.features, "size_bytes": d.size_bytes,
        "email": {"subject": d.email.subject, "sender": d.email.sender, "received_at": d.email.received_at,
                  "body_preview": d.email.body_preview} if d.email else None,
        "record": {"id": d.record.id, "data": d.record.data, "verified": d.record.verified,
                   "verified_by": d.record.verified_by, "verified_at": d.record.verified_at} if d.record else None,
        "attempts": [{
            "id": a.id, "engine": a.engine, "tier": a.tier, "model": a.model, "duration_ms": a.duration_ms,
            "cost_usd": a.cost_usd, "input_tokens": a.input_tokens, "output_tokens": a.output_tokens,
            "success": a.success, "accepted": a.accepted, "skipped": a.skipped, "confidence": a.confidence,
            "validation": a.validation, "error": a.error, "result": a.result,
        } for a in d.attempts],
        "reviews": [{"action": r.action, "reviewer": r.reviewer, "comment": r.comment, "reason": r.reason,
                     "changes": r.changes, "created_at": r.created_at} for r in d.reviews],
        "previous_settings_version": d.previous_settings_version, "previous_status": d.previous_status,
        "changes_since_reprocess": compare.changes(d.previous_data, d.record.data if d.record else None),
        "parent": {"id": d.parent.id, "filename": d.parent.filename} if d.parent else None,
        "children": [doc_summary(c, None, prog.get(c.id)) for c in d.children],
        "packet": packet_summary(d) if d.children else None,
        "client": _client_view(d),
    }


def _client_view(d: Document) -> dict | None:
    """The client's Field List view (groups, quality, discounts, fees, checks); never breaks the page."""
    from sqlalchemy.orm import object_session

    from app.client_export import client_view

    try:
        session = object_session(d)
        name = ((d.record.data or {}).get("vendor") or {}).get("name") if d.record else None
        dealer = session.scalar(select(Dealer).where(Dealer.name == name)) if session and name else None
        return client_view(d, dealer.number if dealer else None)
    except Exception:  # noqa: BLE001
        log.exception("client view failed for document %s", d.id)
        return None


def _load_for(session: Session, doc_id: int, user: User) -> Document:
    """The quote, if this user may see it: admins see all, a worker only their own (others look like 404)."""
    d = _load(session, doc_id)
    if not user.is_admin and d.owner_id != user.id:
        raise HTTPException(404, "document not found")
    return d


def _workers_quote(d: Document, user: User) -> bool:
    """A quote a worker uploaded: an admin may approve, reject or ask for corrections, but not edit it."""
    return d.owner_role == WORKER and d.owner_id != user.id


def _load(session: Session, doc_id: int) -> Document:
    d = session.scalar(select(Document).where(Document.id == doc_id).options(
        selectinload(Document.attempts), selectinload(Document.record), selectinload(Document.reviews),
        selectinload(Document.email), selectinload(Document.parent),
        selectinload(Document.children).selectinload(Document.record)))
    if d is None:
        raise HTTPException(404, "document not found")
    return d


# ---------- endpoints ----------
@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.get("/api/me")
def me(user: User = Depends(current_user)) -> dict:
    return {"id": user.id, "email": user.email, "name": user.name, "role": user.role,
            "auth_mode": get_settings().auth_mode}


@app.get("/api/queue")
def queue() -> dict:
    """Worker threads alive and jobs by status (queued / running / done / failed)."""
    return worker.queue_stats()


@app.get("/api/config")
def config(session: Session = Depends(get_session)) -> dict:
    s = get_settings()
    return {
        "engines": {
            "rules": True,
            "ocr": _tesseract_available(),
            "azure_di": bool(s.azure_di_endpoint and s.azure_di_key),
        },
        "azure": {
            "read_enabled": s.azure_di_read_enabled, "highres_fallback": s.azure_di_highres_fallback,
            "cost_per_page": {"read": s.azure_di_read_cost_per_page, "invoice": s.azure_di_invoice_cost_per_page,
                              "highres_addon": s.azure_di_highres_cost_per_page},
        },
        "graph_configured": bool(s.graph_tenant_id and s.graph_client_id and s.graph_client_secret and s.graph_mailbox),
        "inbox_configured": bool(s.inbox_dir),
        "inbox_poll_seconds": s.inbox_poll_seconds if s.inbox_dir else None,
        "graph_poll_enabled": s.graph_poll_enabled,
        "accept_confidence": _active_number(session, "accept_confidence"),
        "max_cost_per_document_usd": _active_number(session, "max_cost_per_document_usd"),
    }


def _active_number(session: Session, key: str) -> float:
    with tuning.use(settings_store.active_data(session)[0]):
        return tuning.number(key)


@app.get("/api/stats")
def stats(session: Session = Depends(get_session)) -> dict:
    by = lambda col: {k or "unknown": v for k, v in session.execute(select(col, func.count()).group_by(col)).all()}  # noqa: E731
    engine_rows = session.execute(
        select(ExtractionAttempt.engine, ExtractionAttempt.tier, func.count(), func.sum(ExtractionAttempt.cost_usd),
               func.sum(cast(ExtractionAttempt.accepted, Integer)))
        .where(ExtractionAttempt.skipped.is_(False))
        .group_by(ExtractionAttempt.engine, ExtractionAttempt.tier)
    ).all()
    total_cost = session.scalar(select(func.coalesce(func.sum(Document.total_cost_usd), 0.0)))
    processed = session.scalar(select(func.count()).where(Document.complexity.is_not(None)))
    cost_by_complexity = {k or "unknown": round(v or 0, 4) for k, v in session.execute(
        select(Document.complexity, func.sum(Document.total_cost_usd)).group_by(Document.complexity)).all()}
    auto = session.scalar(select(func.count()).where(Document.status == DocStatus.EXTRACTED))
    return {
        "documents_total": session.scalar(select(func.count()).select_from(Document)),
        "by_status": by(Document.status), "by_complexity": by(Document.complexity), "by_doc_type": by(Document.doc_type),
        "by_final_engine": by(Document.final_engine),
        "engines": [{"engine": e, "tier": t, "runs": n, "cost_usd": round(c or 0, 4), "accepted": int(a or 0)}
                    for e, t, n, c, a in sorted(engine_rows, key=lambda r: r[1])],
        "total_cost_usd": round(total_cost or 0, 4),
        "avg_cost_per_document_usd": round((total_cost or 0) / processed, 5) if processed else 0,
        "cost_by_complexity": cost_by_complexity,
        "straight_through_rate": round(auto / processed, 3) if processed else None,
    }


@app.get("/api/analytics")
def get_analytics(months: int = Query(12, ge=1, le=60), session: Session = Depends(get_session)) -> dict:
    from app.analytics import analytics

    return analytics(session, months)


@app.get("/api/documents")
def list_documents(
    status: str | None = None, complexity: str | None = None, doc_type: str | None = None, q: str | None = None,
    parent_id: int | None = None,
    limit: int = Query(50, le=500), offset: int = 0, session: Session = Depends(get_session),
    user: User = Depends(current_user), queue: bool = False,
) -> dict:
    stmt = select(Document).outerjoin(FinancialRecord).options(
        selectinload(Document.record), selectinload(Document.email), selectinload(Document.parent))
    if not user.is_admin:
        stmt = stmt.where(Document.owner_id == user.id)
    if queue:
        # The admins' queue: every quote a worker has sent stays here until an admin approves or rejects it
        # (also while it is back with the worker for corrections, or being reprocessed), plus the admins' own
        # uploads that need a look.
        sent = select(ReviewAction.id).where(ReviewAction.document_id == Document.id, ReviewAction.action == "submit").exists()
        stmt = stmt.where(or_(
            and_(sent, Document.status.not_in([DocStatus.APPROVED, DocStatus.REJECTED])),
            and_(Document.status.in_([DocStatus.NEEDS_REVIEW, DocStatus.FAILED, DocStatus.DUPLICATE]),
                 or_(Document.owner_role.is_(None), Document.owner_role == ADMIN))))
    if parent_id is not None:
        stmt = stmt.where(Document.parent_id == parent_id)
    if status:
        stmt = stmt.where(Document.status.in_(status.split(",")))
    if complexity:
        stmt = stmt.where(Document.complexity == complexity)
    if doc_type:
        stmt = stmt.where(Document.doc_type == doc_type)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Document.filename.ilike(like), FinancialRecord.vendor_name.ilike(like),
                              FinancialRecord.document_number.ilike(like)))
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    order = (Document.page_start, Document.id) if parent_id is not None else (Document.created_at.desc(), Document.id.desc())
    rows = session.scalars(stmt.order_by(*order).limit(limit).offset(offset)).all()
    packets = packet_progress(session, [d.id for d in rows if d.status == "split"])
    progress = progress_of(session, [d.id for d in rows if d.status in BUSY])
    return {"total": total, "items": [doc_summary(d, packets.get(d.id), progress.get(d.id)) for d in rows]}


@app.get("/api/review-queue")
def review_queue(session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    return list_documents(limit=200, session=session, user=user, queue=True)


@app.get("/api/documents/{doc_id}")
def get_document(doc_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)) -> dict:
    return doc_detail(_load_for(session, doc_id, user))


@app.get("/api/documents/{doc_id}/file")
def get_document_file(doc_id: int, session: Session = Depends(get_session),
                      user: User = Depends(current_user)) -> FileResponse:
    d = _load_for(session, doc_id, user)
    path = Path(d.storage_path)
    if not path.exists():
        raise HTTPException(410, "file no longer in storage")
    return FileResponse(path, media_type=d.mime_type, filename=d.filename, content_disposition_type="inline")


@app.post("/api/documents/upload")
async def upload(files: list[UploadFile] = File(...), session: Session = Depends(get_session),
                 user: User = Depends(current_user)) -> dict:
    out = []
    for f in files:
        data = await f.read()
        doc, created = store_document(session, data, f.filename or "upload", guess_mime(f.filename or "", f.content_type))
        if created:
            doc.owner_id, doc.owner_email, doc.owner_name, doc.owner_role = user.id, user.email, user.name, user.role
        session.commit()
        if created:
            worker.enqueue(doc.id)
        visible = user.is_admin or doc.owner_id == user.id  # someone else's copy of the same file stays hidden
        out.append({"id": doc.id if visible else None, "filename": doc.filename if visible else f.filename,
                    "duplicate": not created})
    return {"documents": out}


@app.post("/api/documents/{doc_id}/reprocess")
def reprocess(doc_id: int, force: bool = False, session: Session = Depends(get_session),
              user: User = Depends(current_user)) -> dict:
    """Extract the quote again with the active settings version. An approved quote needs force=true.
    A worker may reprocess their own quote unless it is approved, rejected or waiting for an admin's decision."""
    d = _load_for(session, doc_id, user)
    if not user.is_admin and d.status in (DocStatus.APPROVED, DocStatus.REJECTED, DocStatus.UNDER_REVIEW):
        raise HTTPException(409, f"this quote is {d.status.replace('_', ' ')}; it can't be reprocessed now")
    if d.status == DocStatus.APPROVED and not force:
        raise HTTPException(409, "this quote is approved; reprocessing replaces the approved data")
    session.add(ReviewAction(document=d, action="reprocess", reviewer=user.label))
    mark_for_reprocess(d)
    session.commit()
    worker.enqueue(doc_id)
    return {"queued": doc_id, "settings_version": settings_store.active_data(session)[1]}


class BulkReprocessIn(BaseModel):
    document_ids: list[int] | None = None
    status: str | None = None  # e.g. "rejected"
    reason: str | None = None  # with status=rejected: only quotes rejected for this reason
    dry_run: bool = False  # only count them and estimate the cost


@app.post("/api/reprocess")
def reprocess_many(body: BulkReprocessIn, session: Session = Depends(get_session)) -> dict:
    """Reprocess several quotes with the active settings. Approved quotes are skipped. The cost estimate is what
    the same quotes cost the last time they were processed."""
    docs, skipped = reprocess_selection(session, body.document_ids, body.status, body.reason)
    out = {"count": len(docs), "skipped": skipped, "settings_version": settings_store.active_data(session)[1],
           "estimated_cost_usd": round(sum(d.total_cost_usd or 0 for d in docs), 4)}
    if body.dry_run:
        return out
    for d in docs:
        mark_for_reprocess(d)
    session.commit()
    for d in docs:
        worker.enqueue(d.id)
    return out | {"queued": [d.id for d in docs]}


@app.delete("/api/documents/{doc_id}")
def remove_document(doc_id: int, session: Session = Depends(get_session)) -> dict:
    """Delete a quote and its extracted data for good (a merged PDF takes its quotes with it)."""
    try:
        return {"deleted": delete_document(session, doc_id)}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/rejected")
def list_rejected(reason: str | None = None, q: str | None = None, date_from: str | None = None,
                  date_to: str | None = None, session: Session = Depends(get_session)) -> dict:
    rows = rejected_rows(session, reason, q, date_from, date_to)
    counts: dict[str, int] = {}
    for r in rejected_rows(session):
        counts[r["reason"]] = counts.get(r["reason"], 0) + 1
    return {"total": len(rows), "items": rows,
            "reasons": sorted(({"reason": k, "count": v} for k, v in counts.items()), key=lambda x: -x["count"])}


@app.get("/api/rejected.xlsx")
def export_rejected(request: Request, reason: str | None = None, q: str | None = None, date_from: str | None = None,
                    date_to: str | None = None, session: Session = Depends(get_session)) -> Response:
    # Links go to the dashboard: take its address from the page the download started on (behind nginx or the Vite
    # proxy, base_url is the backend's internal address)
    from urllib.parse import urlsplit

    ref = urlsplit(request.headers.get("referer") or "")
    base = f"{ref.scheme}://{ref.netloc}" if ref.scheme and ref.netloc else str(request.base_url)
    data = rejected_xlsx(rejected_rows(session, reason, q, date_from, date_to), base)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="Rejected quotes.xlsx"'})


ADMIN_ACTIONS = {"approve", "reject", "correct", "request_changes"}
WORKER_ACTIONS = {"submit"}  # send for review


class ReviewIn(BaseModel):
    action: str  # admin: approve | reject | correct | request_changes; worker: submit
    reviewer: str | None = None
    comment: str | None = None
    reason: str | None = None  # required to reject
    data: ExtractedDocument | None = None


@app.post("/api/documents/{doc_id}/review")
def submit_review(doc_id: int, body: ReviewIn, session: Session = Depends(get_session),
                  user: User = Depends(current_user)) -> dict:
    allowed = ADMIN_ACTIONS if user.is_admin else WORKER_ACTIONS
    if body.action not in allowed:
        raise HTTPException(403 if body.action in ADMIN_ACTIONS | WORKER_ACTIONS else 422,
                            "action must be one of: " + ", ".join(sorted(allowed)))
    doc = _load_for(session, doc_id, user)
    if user.is_admin and _workers_quote(doc, user):
        if body.action == "correct":
            raise HTTPException(403, "only the worker can change their quote: ask for corrections instead")
        body.data = None  # approve / reject / ask for corrections decide on the worker's data as it is
    try:
        review(session, doc_id, body.action, user.label if get_settings().auth_mode != "local" or not body.reviewer
               else body.reviewer, body.comment, body.data, body.reason)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    session.expire_all()
    return doc_detail(_load(session, doc_id))


@app.get("/api/records")
def list_records(
    vendor: str | None = None, doc_type: str | None = None,
    date_from: str | None = None, date_to: str | None = None, verified_only: bool = False,
    limit: int = Query(100, le=1000), offset: int = 0, session: Session = Depends(get_session),
) -> dict:
    """Standardized data for downstream systems."""
    stmt = select(FinancialRecord).join(Document).options(selectinload(FinancialRecord.line_items))
    stmt = stmt.where(Document.status.in_([DocStatus.EXTRACTED, DocStatus.APPROVED]))
    if vendor:
        stmt = stmt.where(FinancialRecord.vendor_name.ilike(f"%{vendor}%"))
    if doc_type:
        stmt = stmt.where(FinancialRecord.doc_type == doc_type)
    if date_from:
        stmt = stmt.where(FinancialRecord.document_date >= date_from)
    if date_to:
        stmt = stmt.where(FinancialRecord.document_date <= date_to)
    if verified_only:
        stmt = stmt.where(FinancialRecord.verified.is_(True))
    rows = session.scalars(stmt.order_by(FinancialRecord.document_date.desc()).limit(limit).offset(offset)).all()
    return {"items": [{"id": r.id, "document_id": r.document_id, "verified": r.verified, **r.data} for r in rows]}


@app.post("/api/ingest/run")
def ingest_now() -> dict:
    """"Fetch from Outlook": read the SharePoint inbox folder and / or Outlook (Graph) now."""
    from app.ingestion.folder import InboxNotConfigured

    try:
        return worker.run_ingestion_once()
    except (GraphNotConfigured, InboxNotConfigured, worker.NothingToFetch) as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - e.g. Outlook sign-in rejected: a clear message, not a 500
        log.exception("Fetch from Outlook failed")
        raise HTTPException(502, f"Fetch failed: {exc}") from exc


# ---------- dealer cost price files ----------
def _pf(pf: PriceFile) -> dict:
    return {"id": pf.id, "filename": pf.filename, "uploaded_at": pf.uploaded_at, "uploaded_by": pf.uploaded_by,
            "active": pf.active, "row_count": pf.row_count, "warnings": pf.warnings or []}


class DealerIn(BaseModel):
    name: str
    phones: list[str] = []
    domains: list[str] = []
    aliases: list[str] = []
    region: str | None = None
    cebdm: str | None = None
    number: str | None = None


def _dealer_out(d: Dealer) -> dict:
    return {"id": d.id, "name": d.name, "phones": d.phones, "domains": d.domains, "aliases": d.aliases,
            "region": d.region, "cebdm": d.cebdm, "number": d.number, "source": d.source}


@app.get("/api/dealers")
def list_dealers(session: Session = Depends(get_session)) -> dict:
    """Known dealers. Extraction maps letterhead phones / web domains / misspellings to these names."""
    return {"items": [_dealer_out(d) for d in session.scalars(select(Dealer).order_by(Dealer.name))]}


@app.put("/api/dealers")
def upsert_dealer(body: DealerIn, session: Session = Depends(get_session)) -> dict:
    """Create or update a dealer by name. Phones may be written any way: only digits are kept."""
    import re as _re

    d = session.scalar(select(Dealer).where(Dealer.name == body.name.strip()))
    if d is None:
        d = Dealer(name=body.name.strip(), phones=[], domains=[], aliases=[], source="manual")
        session.add(d)
    d.phones = sorted({_re.sub(r"\D", "", p) for p in body.phones if len(_re.sub(r"\D", "", p)) in (7, 10)})
    d.domains = sorted({x.strip().lower().removeprefix("www.") for x in body.domains if x.strip()})
    d.aliases = sorted({a.strip() for a in body.aliases if a.strip()})
    d.region, d.cebdm = (body.region or "").strip() or None, (body.cebdm or "").strip() or None
    d.number = (body.number or "").strip() or None
    session.commit()
    return _dealer_out(d)


@app.delete("/api/dealers/{dealer_id}")
def delete_dealer(dealer_id: int, session: Session = Depends(get_session)) -> dict:
    d = session.get(Dealer, dealer_id)
    if d is None:
        raise HTTPException(404, "dealer not found")
    session.delete(d)
    session.commit()
    return {"deleted": dealer_id}


@app.get("/api/export/all-data")
@app.get("/api/export/all-data.xlsx")
def export_all_data(request: Request, status: list[str] = Query(default=[]), format: str = "xlsx",
                    period: str | None = None, date_from: str | None = Query(None, alias="from"),
                    date_to: str | None = Query(None, alias="to"), session: Session = Depends(get_session),
                    user: User = Depends(current_user)) -> Response:
    """Every field in the document page's layout, as xlsx (Quotes, Line items, Discounts, Fees & taxes, Field guide,
    NSP rules) or csv (the Quotes sheet). period: 1m, 3m, 6m (by date received, up to today), custom (from / to,
    not later than today) or all."""
    from urllib.parse import urlsplit

    from app import client_export

    if format not in ("xlsx", "csv"):
        raise HTTPException(400, "format must be xlsx or csv")
    try:
        start, end = client_export.period_range(period, date_from, date_to)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    ref = urlsplit(request.headers.get("referer") or "")
    base = f"{ref.scheme}://{ref.netloc}" if ref.scheme and ref.netloc else str(request.base_url)
    owner = None if user.is_admin else user.id  # a worker gets only the quotes they uploaded
    body = client_export.all_data(session, base, status or None, owner_id=owner, received_from=start,
                                  received_to=end, fmt=format)
    name = "All quote data" + (f" {start} to {end}" if start else "")
    media = "text/csv; charset=utf-8" if format == "csv" else \
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}.{format}"'})


@app.get("/api/export/quotes.xlsx")
def export_quotes(request: Request, status: list[str] = Query(default=[]), session: Session = Depends(get_session)) -> Response:
    """The CE team's KTC CE Quotes table (one row per quoted machine) plus a "Quote lines" sheet with every line
    of every quote. Extracted, approved and in-review documents by default."""
    from app import export
    from app.service import cost_lookup

    table = export.rows(session, str(request.base_url), status or None, cost_lookup(session))
    lines = export.quote_lines(session, status or None)
    return Response(export.to_xlsx(table, lines), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="KTC CE Quotes.xlsx"'})


@app.get("/api/price-files")
def list_price_files(session: Session = Depends(get_session)) -> dict:
    files = session.scalars(select(PriceFile).order_by(PriceFile.uploaded_at.desc(), PriceFile.id.desc())).all()
    return {"items": [_pf(f) for f in files]}


@app.post("/api/price-files")
async def upload_price_file(file: UploadFile = File(...), uploaded_by: str | None = None,
                            session: Session = Depends(get_session)) -> dict:
    try:
        pf = import_price_file(session, await file.read(), file.filename or "prices", uploaded_by)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _pf(pf) | {"records_recalculated": recompute_margins(session)}


@app.get("/api/price-files/{pf_id}/entries")
def price_entries(pf_id: int, q: str | None = None, limit: int = Query(200, le=2000),
                  session: Session = Depends(get_session)) -> dict:
    stmt = select(PriceEntry).where(PriceEntry.price_file_id == pf_id)
    if q:
        stmt = stmt.where(or_(PriceEntry.model_number.ilike(f"%{q}%"), PriceEntry.description.ilike(f"%{q}%")))
    rows = session.scalars(stmt.order_by(PriceEntry.model_number).limit(limit)).all()
    return {"items": [{"model_number": e.model_number, "description": e.description, "dealer_cost": e.dealer_cost,
                       "msrp": e.msrp} for e in rows]}


class PriceFilePatch(BaseModel):
    active: bool


@app.patch("/api/price-files/{pf_id}")
def set_price_file_active(pf_id: int, body: PriceFilePatch, session: Session = Depends(get_session)) -> dict:
    pf = session.get(PriceFile, pf_id)
    if pf is None:
        raise HTTPException(404, "price file not found")
    pf.active = body.active
    session.commit()
    return _pf(pf) | {"records_recalculated": recompute_margins(session)}


# ---------- editable extraction settings, with versions ----------
def _version_or_404(session: Session, version: int):
    try:
        return settings_store.get(session, version)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/settings")
def get_extraction_settings(session: Session = Depends(get_session)) -> dict:
    """The active version (with its values), every version, the field labels, and the built-in defaults."""
    from app.models import SettingsVersion

    active = settings_store.ensure_seeded(session)
    versions = session.scalars(select(SettingsVersion).order_by(SettingsVersion.version.desc())).all()
    return {"active": settings_store.out(active, with_data=True), "versions": [settings_store.out(v) for v in versions],
            "schema": tuning.schema(), "defaults": tuning.defaults()}


@app.get("/api/settings/versions/{version}")
def get_settings_version(version: int, session: Session = Depends(get_session)) -> dict:
    return settings_store.out(_version_or_404(session, version), with_data=True)


class SettingsIn(BaseModel):
    data: dict
    note: str | None = None
    created_by: str | None = None
    based_on: int | None = None
    activate: bool = False


@app.post("/api/settings/versions")
def save_settings_version(body: SettingsIn, session: Session = Depends(get_session)) -> dict:
    """Save edited settings as a new version (a draft unless activate=true)."""
    try:
        v = settings_store.save(session, body.data, body.note, body.created_by, body.based_on, body.activate)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return settings_store.out(v, with_data=True)


class ActivateIn(BaseModel):
    by: str | None = None


@app.post("/api/settings/versions/{version}/activate")
def activate_settings_version(version: int, body: ActivateIn, session: Session = Depends(get_session)) -> dict:
    """Use this version from now on. Going back to an older version saves it again as a new version (a revert)."""
    _version_or_404(session, version)
    return settings_store.out(settings_store.activate(session, version, body.by), with_data=True)


@app.post("/api/settings/reset")
def reset_settings(body: ActivateIn, session: Session = Depends(get_session)) -> dict:
    """A new draft version holding the built-in defaults."""
    return settings_store.out(settings_store.reset_to_defaults(session, body.by), with_data=True)


@app.get("/api/settings/compare")
def compare_settings(a: int, b: int, session: Session = Depends(get_session)) -> dict:
    va, vb = _version_or_404(session, a), _version_or_404(session, b)
    return {"a": a, "b": b, "changes": settings_store.diff(va.data, vb.data)}


class TrialIn(BaseModel):
    reason: str | None = None  # take recently rejected quotes with this reason...
    limit: int = 10
    document_ids: list[int] | None = None  # ...or exactly these quotes
    created_by: str | None = None


def _test_out(t: SettingsTest) -> dict:
    results = t.results or []
    done = [r for r in results if not r.get("error")]
    return {"id": t.id, "version": t.version, "status": t.status, "created_by": t.created_by, "created_at": t.created_at,
            "finished_at": t.finished_at, "error": t.error, "total": len(t.document_ids or []), "done": len(results),
            "passed": sum(1 for r in done if r.get("passed")), "failed": sum(1 for r in done if not r.get("passed")),
            "errors": len(results) - len(done), "cost_usd": round(sum(r.get("cost_usd") or 0 for r in results), 4),
            "results": results}


@app.post("/api/settings/versions/{version}/tests")
def start_settings_test(version: int, body: TrialIn, session: Session = Depends(get_session)) -> dict:
    """Try a version on sample quotes (recently rejected ones by default) without changing them."""
    import threading

    from app.service import run_settings_test

    _version_or_404(session, version)
    ids = body.document_ids or trial_candidates(session, body.reason, max(1, min(body.limit, 50)))
    if not ids:
        raise HTTPException(400, "no rejected quotes to test on" + (f" with the reason '{body.reason}'" if body.reason else ""))
    t = SettingsTest(version=version, document_ids=ids, results=[], created_by=body.created_by)
    session.add(t)
    session.commit()
    threading.Thread(target=run_settings_test, args=(t.id,), daemon=True, name=f"settings-test-{t.id}").start()
    return _test_out(t)


@app.get("/api/settings/tests/{test_id}")
def get_settings_test(test_id: int, session: Session = Depends(get_session)) -> dict:
    t = session.get(SettingsTest, test_id)
    if t is None:
        raise HTTPException(404, "test not found")
    return _test_out(t)


@app.get("/api/settings/versions/{version}/tests")
def list_settings_tests(version: int, session: Session = Depends(get_session)) -> dict:
    rows = session.scalars(select(SettingsTest).where(SettingsTest.version == version).order_by(SettingsTest.id.desc())).all()
    return {"items": [_test_out(t) for t in rows]}
