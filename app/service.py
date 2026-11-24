"""Persistence-aware pipeline: store a file, process a document, apply human review."""
from __future__ import annotations

import hashlib
import logging
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (Dealer, Document, Email, ExtractionAttempt, FinancialRecord, LineItemRow, PriceEntry, PriceFile,
                        ReviewAction)
from app.pricing import CostLookup, model_key, parse_price_file
from app.pipeline.dealers import KnownDealer, digits, domains_in, letterhead_phones
from app.pipeline.engines.us_quote import NOT_DEALER_SITES
from app.pipeline import complexity as complexity_mod
from app.pipeline.derive import apply_dealer_costs, derive
from app.pipeline.identify import identify
from app.pipeline.orchestrator import Orchestrator
from app.pipeline.pdfpages import extract_pages, page_count, page_texts
from app.pipeline.preprocess import PDF_MIME, analyze
from app.pipeline.split import segment
from app.pipeline.validation import validate
from app.schemas import FINANCIAL_TYPES, DocStatus, DocType, ExtractedDocument

log = logging.getLogger(__name__)

SUPPORTED_MIMES = {"application/pdf", "image/png", "image/jpeg", "image/jpg", "image/tiff", "image/webp", "image/bmp",
                   "image/gif", "text/plain", "text/html",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/vnd.ms-excel.sheet.macroenabled.12",
                   "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


# Not every Python build knows these extensions; unknown types are treated as unreadable binaries.
for _mime, _ext in (("image/webp", ".webp"), ("image/tiff", ".tif"), ("image/jpeg", ".jfif"), ("image/bmp", ".bmp")):
    mimetypes.add_type(_mime, _ext)


def guess_mime(filename: str, declared: str | None = None) -> str:
    if filename.lower().endswith(".xlsm"):
        return "application/vnd.ms-excel.sheet.macroenabled.12"
    if declared and declared != "application/octet-stream":
        return declared.split(";")[0].strip().lower()
    return (mimetypes.guess_type(filename)[0] or "application/octet-stream").lower()


def store_document(
    session: Session, data: bytes, filename: str, mime_type: str, *, email: Email | None = None, source: str = "upload"
) -> tuple[Document, bool]:
    """Save bytes to storage and create a Document row. Returns (document, created). Dedupes by SHA-256."""
    sha = hashlib.sha256(data).hexdigest()
    existing = session.scalar(select(Document).where(Document.sha256 == sha))
    if existing:
        return existing, False
    storage = get_settings().storage_dir
    storage.mkdir(parents=True, exist_ok=True)
    ext = Path(filename).suffix or mimetypes.guess_extension(mime_type) or ""
    path = storage / f"{sha}{ext.lower()}"
    path.write_bytes(data)
    doc = Document(
        email=email, source=source, filename=filename[:500], mime_type=mime_type, sha256=sha,
        storage_path=str(path), size_bytes=len(data), status=DocStatus.RECEIVED,
    )
    session.add(doc)
    session.flush()
    return doc, True


def safe_to_ignore(text: str) -> bool:
    """Only drop a document as "not a quote" when there's real text and nothing quote-like in it. A photo or scan
    whose local OCR came out thin, or anything with dollar amounts or quote / order / invoice wording, is processed."""
    if len(text.strip()) < 120:
        return False
    money = len(re.findall(r"\$\s?\d", text))
    wording = re.search(r"\b(quot(e|ation)|sales\s*order|invoice|bill\s+of\s+sale|purchase\s+order|kubota|"
                        r"total|subtotal|msrp|price)\b", text, re.I)
    return money == 0 and not wording


def report_progress(doc_id: int, stage: str | None, percent: int | None) -> None:
    """Write the stage and percent straight away (own connection, own table), so the UI sees it while the work
    continues. Never touches the documents row, which the worker's transaction keeps locked."""
    from sqlalchemy import delete, insert

    from app.db import engine as db_engine
    from app.models import DocumentProgress

    if db_engine.dialect.name == "sqlite":
        return  # SQLite allows one writer: a second connection would wait on the worker's own transaction
    try:
        with db_engine.begin() as conn:
            conn.execute(delete(DocumentProgress).where(DocumentProgress.document_id == doc_id))
            if stage is not None:
                conn.execute(insert(DocumentProgress).values(document_id=doc_id, stage=stage[:120], percent=percent))
    except Exception:  # noqa: BLE001 - progress is cosmetic; never fail processing over it
        log.debug("progress update failed for %s", doc_id, exc_info=True)


UNREADABLE = "Unreadable file"  # permanent input problems: the worker does not retry these


def unreadable_reason(doc: Document) -> str | None:
    """Empty, missing or corrupt files fail at once with a plain reason instead of a library error after retries."""
    path = Path(doc.storage_path or "")
    if not path.is_file():
        return "the stored file is missing"
    size = path.stat().st_size
    if size == 0:
        return "the file is empty (0 bytes); ask the sender for it again"
    if doc.mime_type == PDF_MIME:
        with path.open("rb") as fh:
            head = fh.read(1024)
        if b"%PDF" not in head:
            return "the file is not a PDF although it is named .pdf"
        try:
            page_count(path)
        except Exception as exc:  # noqa: BLE001 - pdfium reports corrupt files as generic errors
            return f"the PDF is damaged and cannot be opened ({exc})"
    return None


def process_document(session: Session, doc_id: int, orchestrator: Orchestrator | None = None,
                     enqueue: Callable[[int], None] | None = None) -> Document:
    """Extract one document. A merged PDF of several quotes is split first and each quote is processed as a
    child document: through `enqueue` (background worker) when given, else inline."""
    doc = session.get(Document, doc_id)
    if doc is None:
        raise ValueError(f"document {doc_id} not found")
    doc.status, doc.error = DocStatus.PROCESSING, None
    session.commit()
    report_progress(doc.id, "Opening the file", 3)
    problem = unreadable_reason(doc)
    if problem:
        doc.status, doc.error = DocStatus.FAILED, f"{UNREADABLE}: {problem}"
        session.commit()
        return doc

    try:
        if doc.mime_type not in SUPPORTED_MIMES:
            # Unsupported formats still go to the document-AI tier rather than being dropped.
            log.info("unsupported mime %s for %s; routing as difficult", doc.mime_type, doc.filename)
        if doc.parent_id is None and doc.mime_type == PDF_MIME and page_count(Path(doc.storage_path)) >= MIN_PACKET_PAGES:
            children = split_packet(session, doc)
            if children:
                for child_id in children:
                    (enqueue or (lambda i: process_document(session, i, orchestrator)))(child_id)
                return session.get(Document, doc_id)
        if doc.mime_type == "application/vnd.ms-excel" or doc.filename.lower().endswith(".xls"):
            doc.status = DocStatus.NEEDS_REVIEW
            doc.error = "legacy Excel 97-2003 file (.xls): open it and save as .xlsx, then upload again"
            session.commit()
            return doc
        report_progress(doc.id, "Reading the text", 15)
        ctx = analyze(Path(doc.storage_path), doc.mime_type, doc.filename, ocr_cache=doc.page_texts,
                      cache_is_azure=doc.text_source == "azure")
        doc.features = ctx.features()

        subject = doc.email.subject if doc.email else ""
        ident = identify(ctx.text, doc.filename, subject or "")
        doc.doc_type, doc.identification_confidence = ident.doc_type.value, ident.confidence
        if ident.doc_type not in FINANCIAL_TYPES and ident.confidence >= 0.6 and safe_to_ignore(ctx.text):
            doc.status = DocStatus.IGNORED
            doc.complexity_reasons = [f"identified as non-financial ({ident.method}, {ident.confidence})"]
            session.commit()
            return doc

        cx = complexity_mod.classify(ctx)
        doc.complexity, doc.complexity_score, doc.complexity_reasons = cx.level.value, cx.score, cx.reasons

        hint = ident.doc_type if ident.doc_type in FINANCIAL_TYPES else None
        ctx.cache["dealers"] = known_dealers(session)
        ctx.cache["progress"] = lambda stage, pct, _id=doc.id: report_progress(_id, stage, pct)
        outcome = (orchestrator or Orchestrator()).run(ctx, cx.level, hint)

        doc.attempts.clear()
        session.flush()
        for a in outcome.attempts:
            r = a.result
            doc.attempts.append(ExtractionAttempt(
                engine=a.engine, tier=a.tier, model=r.model if r else None, duration_ms=a.duration_ms,
                cost_usd=a.cost, input_tokens=r.input_tokens if r else 0, output_tokens=r.output_tokens if r else 0,
                success=r is not None, skipped=a.skipped, accepted=a is outcome.best and outcome.accepted,
                confidence=a.validation.score if a.validation else None,
                result=r.document.model_dump(mode="json") if r else None,
                validation=a.validation.to_dict() if a.validation else None,
                error=a.error or ("; ".join(r.warnings) if r and r.warnings else None),
            ))
        doc.total_cost_usd = outcome.total_cost

        if outcome.best and outcome.best.result:
            best = outcome.best
            apply_dealer_costs(best.result.document, cost_lookup(session))
            doc.final_engine, doc.confidence = best.engine, best.score
            _upsert_record(session, doc, best.result.document)
            doc.status = DocStatus.EXTRACTED if outcome.accepted else DocStatus.NEEDS_REVIEW
            if not outcome.accepted:
                doc.error = "; ".join(best.validation.messages()[:5]) if best.validation else None
            dup = find_duplicate(session, doc)
            if dup:
                doc.status = DocStatus.DUPLICATE
                doc.error = f"duplicate of {describe(session.get(Document, dup))}" + (f"; {doc.error}" if doc.error else "")
        else:
            doc.status = DocStatus.NEEDS_REVIEW
            doc.error = "all engines failed: " + "; ".join(f"{a.engine}: {a.error}" for a in outcome.attempts if a.error)
    except Exception as exc:  # noqa: BLE001
        log.exception("processing failed for document %s", doc_id)
        session.rollback()
        doc = session.get(Document, doc_id)
        doc.status, doc.error = DocStatus.FAILED, f"{type(exc).__name__}: {exc}"
    session.commit()
    report_progress(doc.id, None, None)
    return doc


# ---------- merged PDFs ("packets" of several quotes) ----------
MIN_PACKET_PAGES = 2


def describe(doc: Document) -> str:
    """How a reviewer finds a document: '#12 (Brad quotes.pdf, pages 4-6)'."""
    where = doc.parent.filename if doc.parent else doc.filename
    pages = ""
    if doc.page_start:
        pages = f", page {doc.page_start}" if doc.page_end == doc.page_start else f", pages {doc.page_start}-{doc.page_end}"
    return f"document #{doc.id} ({where}{pages})"


def _text_fingerprint(texts: list[str]) -> str:
    """Same pages scanned or printed twice give the same fingerprint (OCR noise aside: letters/digits only)."""
    norm = "".join(ch for ch in " ".join(texts).upper().translate(_OCR_FOLD) if ch.isalnum())
    return hashlib.sha256(norm.encode()).hexdigest() if len(norm) >= 40 else ""


def split_packet(session: Session, doc: Document) -> list[int]:
    """Split a merged PDF into one child document per quote. Returns child ids to process ([] = a single quote)."""
    path = Path(doc.storage_path)
    total_pages = page_count(path)
    report_progress(doc.id, f"Reading {total_pages} pages", 5)
    pages = page_texts(path, progress=lambda done, total, _id=doc.id: report_progress(
        _id, f"Reading pages: {done} of {total}", 5 + int(done / max(total, 1) * 55)))
    report_progress(doc.id, "Finding where each quote starts", 62)
    segs = segment([t for t, _ in pages])
    if len(segs) < 2:
        if any(src in ("ocr", "azure") for _, src in pages):
            doc.page_texts = [t if src in ("ocr", "azure") else "" for t, src in pages]
            doc.text_source = "azure" if any(src == "azure" for _, src in pages) else "ocr"
        return []

    keep = {c.page_start: c for c in doc.children if c.status in (DocStatus.APPROVED, DocStatus.REJECTED)}
    for c in list(doc.children):  # reprocessing: rebuild children, but keep reviewed ones
        if c.page_start not in keep:
            doc.children.remove(c)
    session.flush()

    stem = Path(doc.filename).stem
    seen: dict[str, Document] = {}
    to_process: list[int] = []
    for seg in segs:
        texts = [pages[i - 1][0] for i in seg.pages]
        label = f"p{seg.start}" if seg.start == seg.end else f"p{seg.start}-{seg.end}"
        reviewed = keep.get(seg.start)
        if reviewed and reviewed.page_end == seg.end:
            child = reviewed
        else:
            child = Document(
                parent=doc, email_id=doc.email_id, source=doc.source, filename=f"{stem} ({label}).pdf"[:500],
                mime_type=PDF_MIME, sha256=hashlib.sha256(f"{doc.sha256}:{seg.start}-{seg.end}".encode()).hexdigest(),
                page_start=seg.start, page_end=seg.end, status=DocStatus.RECEIVED,
                page_texts=[t if pages[i - 1][1] in ("ocr", "azure") else "" for t, i in zip(texts, seg.pages)],
                text_source="azure" if any(pages[i - 1][1] == "azure" for i in seg.pages) else None,
            )
            storage = get_settings().storage_dir
            storage.mkdir(parents=True, exist_ok=True)
            data = extract_pages(path, seg.start, seg.end)
            child.storage_path = str(storage / f"{child.sha256}.pdf")
            Path(child.storage_path).write_bytes(data)
            child.size_bytes = len(data)
            child.complexity_reasons = [f"split from {doc.filename}: {seg.reason}"]
            session.add(child)
            session.flush()
        fp = _text_fingerprint(texts)
        if fp and fp in seen and child is not reviewed:
            child.status = DocStatus.DUPLICATE
            child.error = f"duplicate of {describe(seen[fp])}: the same pages appear twice in this file"
        elif child is not reviewed:
            to_process.append(child.id)
        if fp:
            seen.setdefault(fp, child)

    doc.status, doc.error = DocStatus.SPLIT, None
    doc.complexity_reasons = [f"merged PDF: {len(segs)} quotes found in {len(pages)} pages"] + [
        f"pages {s.start}-{s.end}: {s.reason}" for s in segs]
    session.commit()
    return to_process


def packet_summary(doc: Document) -> dict:
    counts: dict[str, int] = {}
    for c in doc.children:
        counts[c.status] = counts.get(c.status, 0) + 1
    return {"quotes": len(doc.children), "by_status": counts}


# Characters OCR commonly confuses, folded to one canonical form for duplicate matching.
_OCR_FOLD = str.maketrans({"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "|": "1", "S": "5", "B": "8", "Z": "2", "G": "6"})


def number_key(number: str) -> str:
    """Comparable form of a document number: case-, separator- and OCR-confusion-insensitive."""
    return "".join(ch for ch in number.upper().translate(_OCR_FOLD) if ch.isalnum())


def find_duplicate(session: Session, doc: Document) -> int | None:
    """Another non-rejected document from the same vendor (GSTIN, else name) with the same number."""
    rec = doc.record
    if rec is None or not rec.document_number:
        return None
    session.flush()
    stmt = select(FinancialRecord.document_id, FinancialRecord.document_number, FinancialRecord.total,
                  FinancialRecord.document_date).join(Document).where(
        FinancialRecord.document_id != doc.id,
        FinancialRecord.doc_type == rec.doc_type,
        FinancialRecord.document_number.is_not(None),
        Document.status.not_in([DocStatus.REJECTED, DocStatus.DUPLICATE]),
    )
    if rec.vendor_gstin:
        stmt = stmt.where(FinancialRecord.vendor_gstin == rec.vendor_gstin)
    elif rec.vendor_name:
        stmt = stmt.where(func.lower(FinancialRecord.vendor_name) == rec.vendor_name.lower())
    else:
        return None
    key = number_key(rec.document_number)
    for other_id, other_number, other_total, other_date in session.execute(stmt.order_by(FinancialRecord.document_id)):
        if number_key(other_number) != key:
            continue
        # Some dealer tools reuse one number across different quotes: a real duplicate also matches total or date
        same_total = rec.total is not None and other_total is not None and abs(rec.total - other_total) <= 1
        same_date = rec.document_date is not None and rec.document_date == other_date
        if same_total or same_date or (rec.total is None and rec.document_date is None):
            return other_id
    return None


def _upsert_record(session: Session, doc: Document, data: ExtractedDocument, *, verified_by: str | None = None) -> FinancialRecord:
    rec = doc.record or FinancialRecord(document=doc)
    rec.doc_type = data.document_type.value if data.document_type != DocType.OTHER else (doc.doc_type or "other")
    for f in ("document_number", "document_date", "due_date", "valid_until", "po_number", "subtotal",
              "discount_total", "cgst", "sgst", "igst", "tax_total", "total", "payment_terms",
              "margin_amount", "margin_percent", "trade_in", "notes"):
        setattr(rec, f, getattr(data, f))
    rec.currency = (data.currency or "")[:3] or None
    rec.vendor_name, rec.vendor_gstin = data.vendor.name, (data.vendor.gstin or "")[:15] or None
    rec.buyer_name, rec.buyer_gstin = data.buyer.name, (data.buyer.gstin or "")[:15] or None
    rec.data = data.model_dump(mode="json")
    rec.line_items = [
        LineItemRow(position=i, **li.model_dump(mode="json", exclude={"stock_number", "serial_number"}))  # full line kept in record.data
        for i, li in enumerate(data.line_items)
    ]
    if verified_by:
        rec.verified, rec.verified_by, rec.verified_at = True, verified_by, datetime.now(timezone.utc)
    session.add(rec)
    return rec


def review(session: Session, doc_id: int, action: str, reviewer: str | None, comment: str | None,
           corrected: ExtractedDocument | None = None) -> Document:
    doc = session.get(Document, doc_id)
    if doc is None:
        raise ValueError(f"document {doc_id} not found")
    changes = None
    if corrected is not None:
        before = doc.record.data if doc.record else {}
        _learn_alias(session, (before.get("vendor") or {}).get("name"), corrected.vendor.name)
        after = corrected.model_dump(mode="json")
        changes = {k: {"from": before.get(k), "to": v} for k, v in after.items() if before.get(k) != v}
        derive(corrected)  # reviewer typed one of margin amount / %: fill the other
        apply_dealer_costs(corrected, cost_lookup(session))  # cleared margins are recalculated from dealer cost
        report = validate(corrected, 1.0)
        doc.confidence = report.score
        _upsert_record(session, doc, corrected, verified_by=reviewer or "reviewer")
    if action == "approve":
        if doc.record is None:
            raise ValueError("nothing to approve: no extracted data")
        # Humans may approve documents whose own arithmetic is wrong, but not records missing essentials.
        missing = [i.message for i in validate(ExtractedDocument.model_validate(doc.record.data)).critical
                   if i.code in ("missing", "not_financial")]
        if missing:
            session.rollback()
            raise ValueError("cannot approve: " + "; ".join(missing))
        doc.status = DocStatus.APPROVED
        doc.record.verified, doc.record.verified_by = True, reviewer or "reviewer"
        learn_dealer(session, doc)
        doc.record.verified_at = datetime.now(timezone.utc)
    elif action == "reject":
        doc.status = DocStatus.REJECTED
    elif action == "correct":
        doc.status = DocStatus.NEEDS_REVIEW
    session.add(ReviewAction(document=doc, action=action, reviewer=reviewer, comment=comment, changes=changes))
    session.commit()
    return doc


# ---------- known dealers ----------
def known_dealers(session: Session) -> list[KnownDealer]:
    return [KnownDealer(d.name, list(d.phones or []), list(d.domains or []), list(d.aliases or []))
            for d in session.scalars(select(Dealer))]


def _learn_alias(session: Session, wrong: str | None, right: str | None) -> None:
    """A reviewer changed the dealer from what we read ("MTC") to a known dealer: remember the spelling."""
    if not wrong or not right or wrong.strip() == right.strip():
        return
    dealer = session.scalar(select(Dealer).where(Dealer.name == right.strip()))
    if dealer is not None and wrong.strip() not in (dealer.aliases or []):
        dealer.aliases = sorted({*(dealer.aliases or []), wrong.strip()})


def learn_dealer(session: Session, doc: Document) -> Dealer | None:
    """An approved quote teaches the dealer list: the dealer's name, letterhead phones and web domain."""
    name = (doc.record.data.get("vendor") or {}).get("name") if doc.record else None
    if not name:
        return None
    text = (doc.page_texts or [""])[0] if doc.page_texts else ""
    if not text and doc.storage_path and doc.mime_type == PDF_MIME:
        try:
            text = page_texts(Path(doc.storage_path), ocr=False)[0][0]
        except Exception:  # noqa: BLE001 - learning is best-effort
            text = ""
    full, _short = letterhead_phones(text)
    phone = digits((doc.record.data.get("vendor") or {}).get("phone") or "")
    dealer = session.scalar(select(Dealer).where(Dealer.name == name))
    if dealer is None:
        dealer = Dealer(name=name, phones=[], domains=[], aliases=[], source="learned")
        session.add(dealer)
    dealer.phones = sorted(set(dealer.phones or []) | full | ({phone} if len(phone) == 10 else set()))
    dealer.domains = sorted(set(dealer.domains or []) | {d for d in domains_in(text[:3000]) if not NOT_DEALER_SITES.search(d)})
    return dealer


# ---------- dealer cost price files ----------
def cost_lookup(session: Session) -> CostLookup:
    pf = session.scalar(select(PriceFile).where(PriceFile.active.is_(True)).order_by(PriceFile.uploaded_at.desc(), PriceFile.id.desc()))
    if pf is None:
        return CostLookup({})
    rows = session.execute(select(PriceEntry.model_key, PriceEntry.dealer_cost, PriceEntry.model_number).where(
        PriceEntry.price_file_id == pf.id, PriceEntry.dealer_cost.is_not(None))).all()
    return CostLookup({k: c for k, c, _ in rows}, source=f"{pf.filename} (uploaded {pf.uploaded_at:%Y-%m-%d})",
                      names={k: n for k, _, n in rows})


def import_price_file(session: Session, data: bytes, filename: str, uploaded_by: str | None = None) -> PriceFile:
    parsed = parse_price_file(data, filename)
    if not parsed.entries:
        raise ValueError("no prices found: " + ("; ".join(parsed.warnings) or "empty file"))
    pf = PriceFile(filename=filename[:500], uploaded_by=uploaded_by, row_count=len(parsed.entries), warnings=parsed.warnings)
    pf.entries = [PriceEntry(model_key=model_key(e["model_number"]), model_number=e["model_number"][:128],
                             description=e.get("description"), dealer_cost=e["dealer_cost"], msrp=e.get("msrp"))
                  for e in parsed.entries]
    session.add(pf)
    session.commit()
    return pf


def recompute_margins(session: Session) -> int:
    """Re-derive cost-based margins on unverified records (e.g. after a new price file). Returns records changed."""
    lookup = cost_lookup(session)
    changed = 0
    for rec in session.scalars(select(FinancialRecord).where(FinancialRecord.verified.is_(False))):
        data = ExtractedDocument.model_validate(rec.data)
        if data.margin_source is None and data.margin_amount is not None:
            continue  # margin was printed on the quote: leave it
        for li in data.line_items:  # drop previous cost-based margins
            li.margin_amount = li.margin_percent = None
        data.margin_amount = data.margin_percent = data.margin_source = None
        if apply_dealer_costs(data, lookup) or rec.margin_amount is not None:
            _upsert_record(session, rec.document, data)
            changed += 1
    session.commit()
    return changed
