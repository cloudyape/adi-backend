"""Durable job queue: retries with backoff, crash recovery via expired leases, give-up marks the document failed."""
from datetime import timedelta

from app import worker
from app.db import session_scope
from app.models import Document, Job
from app.schemas import DocStatus
from app.service import store_document
from tests.samples import invoice_pdf


def new_doc(tag: bytes) -> int:
    with session_scope() as s:
        doc, _ = store_document(s, invoice_pdf() + tag, "queued.pdf", "application/pdf")
        s.flush()
        return doc.id


def job_for(doc_id):
    with session_scope() as s:
        return s.query(Job).filter(Job.document_id == doc_id).order_by(Job.id.desc()).first()


def test_enqueue_claim_and_finish():
    doc_id = new_doc(b"\n%q1")
    worker.enqueue(doc_id)
    worker.enqueue(doc_id)  # already waiting: not queued twice
    with session_scope() as s:
        assert s.query(Job).filter(Job.document_id == doc_id).count() == 1
    while worker.run_once():
        pass
    assert job_for(doc_id).status == "done"
    with session_scope() as s:
        assert s.get(Document, doc_id).status in (DocStatus.EXTRACTED, DocStatus.DUPLICATE)  # same invoice as other tests


def test_crash_is_retried_then_gives_up(monkeypatch):
    import app.service as service

    doc_id = new_doc(b"\n%q2")
    monkeypatch.setattr(service, "process_document", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("db went away")))
    monkeypatch.setattr(worker, "_now", lambda: worker.datetime.now(worker.timezone.utc) + timedelta(hours=1))
    worker.enqueue(doc_id)
    statuses = []
    for _ in range(5):
        claimed = worker.claim()
        if claimed is None:
            break
        statuses.append(worker.run_job(*claimed))
        # jump past the backoff
        with session_scope() as s:
            j = s.get(Job, claimed[0])
            j.run_after = worker._now() - timedelta(seconds=1)
    assert statuses == ["queued", "queued", "failed"]
    with session_scope() as s:
        doc = s.get(Document, doc_id)
        assert doc.status == DocStatus.FAILED and "db went away" in doc.error and "gave up after 3" in doc.error


def test_expired_lease_is_taken_over_and_unfinished_documents_recovered():
    doc_id = new_doc(b"\n%q3")
    worker.enqueue(doc_id)
    first = worker.claim(worker="crashed-host:1")
    assert first and first[1] == doc_id
    assert worker.claim() is None or worker.claim()[1] != doc_id  # lease still held
    with session_scope() as s:
        s.get(Job, first[0]).locked_until = worker._now() - timedelta(seconds=1)  # the crashed worker never came back
    again = worker.claim()
    assert again[0] == first[0] and again[2] == 2
    worker.run_job(*again)
    assert job_for(doc_id).status == "done"

    stuck = new_doc(b"\n%q4")  # stored but never queued, e.g. the process died right after upload
    assert worker.recover() >= 1 and job_for(stuck).status == "queued"


def test_over_long_values_are_clipped_not_fatal():
    from app.models import LineItemRow

    row = LineItemRow(position=0, hsn_sac="X" * 40, unit="Y" * 80)
    from app.models import _clip_strings
    _clip_strings(None, None, row)
    assert len(row.hsn_sac) == 16 and len(row.unit) == 32


def test_pdf_helpers_are_safe_from_many_threads(sample_dir):
    """PDFium isn't thread-safe; the app serialises it, so 8 workers reading PDFs at once never corrupt a load."""
    from concurrent.futures import ThreadPoolExecutor

    from app.pipeline.pdfpages import extract_pages, page_count

    path = sample_dir / "invoice_digital.pdf"
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda _: (page_count(path), len(extract_pages(path, 1, 1))), range(64)))
    assert all(n == 1 and size > 0 for n, size in results)


def test_empty_or_fake_pdf_fails_once_with_a_plain_reason():
    with session_scope() as s:
        doc, _ = store_document(s, b"", "empty.pdf", "application/pdf")
        s.flush()
        empty_id = doc.id
        doc, _ = store_document(s, b"<html>not a pdf</html>", "fake.pdf", "application/pdf")
        s.flush()
        fake_id = doc.id
    for doc_id in (empty_id, fake_id):
        worker.enqueue(doc_id)
    while worker.run_once():
        pass
    with session_scope() as s:
        assert "empty" in s.get(Document, empty_id).error and "not a PDF" in s.get(Document, fake_id).error
        assert s.get(Document, empty_id).status == DocStatus.FAILED
        assert all(j.attempts == 1 for j in s.query(Job).filter(Job.document_id.in_([empty_id, fake_id])))
