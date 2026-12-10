"""Background processing on a durable, database-backed job queue, plus the Outlook poller.

Why a table and not an in-memory pool: an in-memory queue loses every pending document when the
container restarts or crashes, and has no retries. Here:

* `enqueue(doc_id)` writes a `jobs` row. Uploads, reprocess, Outlook ingestion and merged-PDF
  splitting all go through it.
* N worker threads claim jobs with a time-limited lease (row lock with SKIP LOCKED on PostgreSQL),
  and a heartbeat extends the lease while a long job (a 300-page packet) runs.
* A crash leaves the lease to expire and another worker picks the job up again.
* A job that fails is retried with exponential backoff up to `ADI_JOB_MAX_ATTEMPTS`, then the
  document is marked failed with the last error, so it shows in the table with a reason.
* On startup, documents left in "received"/"processing" with no live job are re-queued.

Several backend replicas can share the same PostgreSQL database; each claims different jobs.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select

from app.config import get_settings
from app.db import engine as db_engine
from app.db import session_scope

log = logging.getLogger(__name__)
_stop = threading.Event()
_wake = threading.Event()
_claim_lock = threading.Lock()  # SQLite has no SKIP LOCKED: serialise claims within the process
_threads: list[threading.Thread] = []
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
ACTIVE = ("queued", "running")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def enqueue(doc_id: int, delay_seconds: float = 0) -> None:
    """Queue a document for processing. A document already waiting in the queue isn't queued twice."""
    from app.models import Job

    with session_scope() as s:
        waiting = s.scalar(select(Job).where(Job.document_id == doc_id, Job.status == "queued"))
        if waiting is None:
            s.add(Job(document_id=doc_id, max_attempts=get_settings().job_max_attempts,
                      run_after=_now() + timedelta(seconds=delay_seconds)))
    _wake.set()


def claim(worker: str = WORKER_ID):
    """Take the next runnable job (queued and due, or running with an expired lease). Returns (job_id, doc_id, attempt)."""
    from app.models import Job

    lease = timedelta(seconds=get_settings().job_lease_seconds)
    with _claim_lock, session_scope() as s:
        now = _now()
        q = (select(Job).where(or_(Job.status == "queued", Job.status == "running"))
             .where(or_(Job.status == "queued", Job.locked_until < now))
             .where(Job.run_after <= now).order_by(Job.run_after, Job.id).limit(1))
        if db_engine.dialect.name == "postgresql":
            q = q.with_for_update(skip_locked=True)
        job = s.scalar(q)
        if job is None:
            return None
        if job.status == "running":
            log.warning("job %s (document %s): lease held by %s expired; taking it over", job.id, job.document_id, job.locked_by)
        job.status, job.locked_by, job.locked_until = "running", worker, now + lease
        job.attempts += 1
        return job.id, job.document_id, job.attempts


def _heartbeat(job_id: int, done: threading.Event) -> None:
    from app.models import Job

    s = get_settings()
    while not done.wait(max(5.0, s.job_lease_seconds / 3)):
        try:
            with session_scope() as session:
                job = session.get(Job, job_id)
                if job and job.status == "running":
                    job.locked_until = _now() + timedelta(seconds=s.job_lease_seconds)
        except Exception:  # noqa: BLE001
            log.exception("heartbeat failed for job %s", job_id)


def run_job(job_id: int, doc_id: int, attempt: int) -> str:
    """Process one claimed job; returns the job's new status."""
    from app.models import Document, Job
    from app.schemas import DocStatus
    from app.service import process_document

    done = threading.Event()
    threading.Thread(target=_heartbeat, args=(job_id, done), daemon=True).start()
    error = None
    try:
        with session_scope() as session:
            doc = process_document(session, doc_id, enqueue=enqueue)
            if doc.status == DocStatus.FAILED:
                error = doc.error or "processing failed"
                if error.startswith("Unreadable file"):
                    error = None  # a bad input file won't get better by retrying; it's already failed with its reason
            else:
                log.info("document %s -> %s via %s ($%.4f)", doc_id, doc.status, doc.final_engine, doc.total_cost_usd or 0)
    except Exception as exc:  # noqa: BLE001 - database or infrastructure trouble: retry
        log.exception("job %s for document %s crashed", job_id, doc_id)
        error = f"{type(exc).__name__}: {exc}"
    finally:
        done.set()

    with session_scope() as session:
        job = session.get(Job, job_id)
        doc = session.get(Document, doc_id)
        if job is None:
            return "gone"
        job.locked_by = job.locked_until = None
        if error is None:
            job.status, job.last_error = "done", None
        elif attempt < job.max_attempts:
            wait = get_settings().job_retry_base_seconds * (2 ** (attempt - 1))
            job.status, job.last_error, job.run_after = "queued", error, _now() + timedelta(seconds=wait)
            if doc is not None:
                doc.status = DocStatus.RECEIVED
                doc.error = f"{error} (will retry in {wait:.0f}s: attempt {attempt + 1} of {job.max_attempts})"
            _wake.set()
        else:
            job.status, job.last_error = "failed", error
            if doc is not None:
                doc.status = DocStatus.FAILED
                doc.error = f"{error} (gave up after {attempt} attempts)"
        return job.status


def run_once() -> bool:
    """Claim and run one job. Returns False when nothing was due."""
    claimed = claim()
    if claimed is None:
        return False
    run_job(*claimed)
    return True


def _loop() -> None:
    while not _stop.is_set():
        try:
            if run_once():
                continue
        except Exception:  # noqa: BLE001 - e.g. database briefly unreachable
            log.exception("worker loop error")
        _wake.wait(get_settings().job_poll_seconds)
        _wake.clear()


def recover() -> int:
    """Re-queue documents a crash left behind: still received/processing but with no live job."""
    from app.models import Document, Job
    from app.schemas import DocStatus

    with session_scope() as s:
        live = select(Job.document_id).where(Job.status.in_(ACTIVE))
        stuck = s.scalars(select(Document.id).where(Document.status.in_([DocStatus.RECEIVED, DocStatus.PROCESSING]))
                          .where(Document.id.not_in(live))).all()
    for doc_id in stuck:
        enqueue(doc_id)
    if stuck:
        log.warning("re-queued %s documents left unfinished by a previous run", len(stuck))
    return len(stuck)


def queue_stats() -> dict:
    from sqlalchemy import func

    from app.models import Job

    with session_scope() as s:
        rows = s.execute(select(Job.status, func.count()).group_by(Job.status)).all()
    return {"workers": len([t for t in _threads if t.is_alive()]), "jobs": {k: v for k, v in rows}}


def start() -> None:
    n = get_settings().worker_threads
    if n <= 0:
        return
    _stop.clear()
    try:
        recover()
    except Exception:  # noqa: BLE001
        log.exception("could not re-queue unfinished documents")
    for i in range(n):
        t = threading.Thread(target=_loop, name=f"adi-worker-{i}", daemon=True)
        t.start()
        _threads.append(t)
    log.info("%s workers started (%s)", n, WORKER_ID)


# ---------------- Outlook ----------------
class NothingToFetch(RuntimeError):
    pass


def run_ingestion_once() -> dict:
    """"Fetch from Outlook": the SharePoint inbox folder (filled by a Power Automate flow) and / or Outlook through
    Microsoft Graph, whichever is configured. Every new document is queued for processing."""
    from app.ingestion.folder import inbox_dir, scan_inbox

    s = get_settings()
    stats = {"messages": 0, "documents": 0, "skipped_existing": 0, "files": 0, "duplicates": 0, "waiting": 0,
             "unsupported": 0, "document_ids": [], "sources": []}
    graph_ready = all([s.graph_tenant_id, s.graph_client_id, s.graph_client_secret, s.graph_mailbox])
    if inbox_dir() is None and not graph_ready:
        raise NothingToFetch("Nothing to fetch from: set ADI_INBOX_DIR (SharePoint folder) or the ADI_GRAPH_* settings")
    if inbox_dir() is not None:
        with session_scope() as session:
            folder = scan_inbox(session)
        stats["sources"].append("sharepoint")
        for k in ("files", "duplicates", "waiting", "unsupported", "documents"):
            stats[k] += folder[k]
        stats["document_ids"] += folder["document_ids"]
        stats["in_progress"] = _inbox_in_progress()
        for doc_id in folder["document_ids"]:  # queued now: a Graph failure below must not strand them
            enqueue(doc_id)
    if graph_ready:
        from app.ingestion.service import ingest_new_messages

        try:
            with session_scope() as session:
                mail = ingest_new_messages(session)
        except Exception as exc:  # noqa: BLE001
            if not stats["sources"]:
                raise
            log.warning("Outlook (Graph) fetch failed, the inbox folder was still read: %s", exc)
            stats["graph_error"] = str(exc)[:300]
        else:
            stats["sources"].append("graph")
            for k in ("messages", "skipped_existing", "documents"):
                stats[k] += mail[k]
            stats["document_ids"] += mail["document_ids"]
            for doc_id in mail["document_ids"]:
                enqueue(doc_id)
    return stats


def _inbox_in_progress() -> int:
    """Quotes from the inbox folder still waiting or being read (the poller may have picked them up already)."""
    from sqlalchemy import func, select

    from app.models import Document
    from app.schemas import DocStatus

    with session_scope() as session:
        return session.scalar(select(func.count(Document.id)).where(
            Document.source == "sharepoint", Document.status.in_([DocStatus.RECEIVED, DocStatus.PROCESSING]))) or 0


def _poll_loop() -> None:
    interval = get_settings().graph_poll_seconds
    while not _stop.is_set():
        try:
            from app.ingestion.service import ingest_new_messages

            with session_scope() as session:
                stats = ingest_new_messages(session)
            for doc_id in stats["document_ids"]:
                enqueue(doc_id)
            if stats["messages"]:
                log.info("ingested %s messages, %s documents", stats["messages"], stats["documents"])
        except Exception:  # noqa: BLE001
            log.exception("Outlook ingestion run failed")
        _stop.wait(interval)


def _inbox_loop() -> None:
    from app.ingestion.folder import scan_inbox

    interval = get_settings().inbox_poll_seconds
    while not _stop.is_set():
        try:
            with session_scope() as session:
                stats = scan_inbox(session)
            for doc_id in stats["document_ids"]:
                enqueue(doc_id)
            if stats["files"]:
                log.info("inbox folder: %s file(s), %s new document(s)", stats["files"], stats["documents"])
        except Exception:  # noqa: BLE001 - a missing / unsynced folder must not stop the app
            log.exception("inbox folder scan failed")
        _stop.wait(interval)


def start_poller() -> None:
    s = get_settings()
    if s.inbox_dir and s.inbox_poll_seconds > 0:
        threading.Thread(target=_inbox_loop, name="adi-inbox-poller", daemon=True).start()
        log.info("inbox folder poller started on %s every %ss", s.inbox_dir, s.inbox_poll_seconds)
    if not s.graph_poll_enabled:
        return
    if not all([s.graph_tenant_id, s.graph_client_id, s.graph_client_secret, s.graph_mailbox]):
        log.warning("ADI_GRAPH_POLL_ENABLED is true but Outlook isn't configured (ADI_GRAPH_* missing); poller not started")
        return
    threading.Thread(target=_poll_loop, name="adi-graph-poller", daemon=True).start()
    log.info("Outlook poller started")


def stop() -> None:
    _stop.set()
    _wake.set()
