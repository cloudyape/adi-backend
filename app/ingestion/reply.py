"""The reply to a quote sent by email: once every quote in the email has been read, a reply file is written to the
inbox folder's "outbox" subfolder. A second Power Automate flow ("When a file is created" on that folder, free)
emails it back to the sender: the extracted values and a link to the quote in the app.

The file is JSON: {"to", "subject", "body" (HTML), "messageId", "documents": [...]}.
"""
from __future__ import annotations

import html
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Document, Email
from app.schemas import DocStatus

log = logging.getLogger(__name__)
OUTBOX = "outbox"
INBOX_MAILBOX = "sharepoint-inbox"
NOT_DONE = (DocStatus.RECEIVED, DocStatus.PROCESSING)
STATUS_TEXT = {
    DocStatus.EXTRACTED: "Read and checked", DocStatus.NEEDS_REVIEW: "Read, please check",
    DocStatus.DUPLICATE: "Already received earlier", DocStatus.FAILED: "Could not be read",
    DocStatus.IGNORED: "Not a quote", DocStatus.APPROVED: "Approved", DocStatus.REJECTED: "Rejected",
}


def _money(v) -> str:
    return "" if v is None else f"${v:,.2f}"


def _quotes(email: Email) -> list[Document]:
    """The email's quotes: a merged PDF counts as its child quotes."""
    out = []
    for d in sorted(email.documents, key=lambda d: d.id):
        if d.status == DocStatus.SPLIT or d.children:
            out.extend(sorted(d.children, key=lambda c: c.id))
        elif d.parent_id is None:
            out.append(d)
    return out


def _summary(doc: Document) -> dict:
    data = (doc.record.data if doc.record else None) or {}
    items = [li for li in data.get("line_items") or [] if li.get("model") or li.get("description")]
    return {
        "id": doc.id, "file": doc.filename, "status": str(doc.status),
        "status_text": STATUS_TEXT.get(doc.status, str(doc.status)),
        "dealer": (data.get("vendor") or {}).get("name"), "customer": (data.get("buyer") or {}).get("name"),
        "state": (data.get("buyer") or {}).get("state"), "quote_number": data.get("document_number"),
        "quote_date": data.get("document_date"),
        "models": ", ".join(dict.fromkeys(li.get("model") or li.get("description") for li in items))[:200] or None,
        "subtotal": data.get("subtotal"), "discount": data.get("discount_total"), "total": data.get("total"),
        "note": doc.error if doc.status in (DocStatus.NEEDS_REVIEW, DocStatus.FAILED) else None,
        "link": f"{get_settings().public_url.rstrip('/')}/documents/{doc.id}",
    }


ROWS = [("Dealer", "dealer"), ("Customer", "customer"), ("State", "state"), ("Quote no.", "quote_number"),
        ("Quote date", "quote_date"), ("Model", "models"), ("Subtotal", "subtotal"), ("Discount", "discount"),
        ("Total", "total")]


def _body(quotes: list[dict]) -> str:
    e = html.escape
    parts = [f"<p>We read {len(quotes)} quote{'s' if len(quotes) != 1 else ''} from your email.</p>"]
    for q in quotes:
        rows = "".join(
            f"<tr><td style='padding:2px 12px 2px 0;color:#666'>{label}</td>"
            f"<td><b>{e(_money(q[k]) if k in ('subtotal', 'discount', 'total') else str(q[k] or '-'))}</b></td></tr>"
            for label, k in ROWS)
        note = f"<p style='color:#a15c00'>{e(q['note'][:300])}</p>" if q["note"] else ""
        parts.append(
            f"<h3 style='margin:16px 0 4px'>{e(q['file'])}: {e(q['status_text'])}</h3>"
            f"<table style='font-family:Segoe UI,Arial,sans-serif;font-size:14px'>{rows}</table>{note}"
            f"<p><a href='{e(q['link'])}'>Open this quote in Dealer Quote Reader</a></p>")
    return "<div style='font-family:Segoe UI,Arial,sans-serif;font-size:14px'>" + "".join(parts) + "</div>"


def maybe_write_reply(session: Session, doc: Document, folder: Path | None = None) -> Path | None:
    """Write the reply file for this document's email once all its quotes are done. At most once per email."""
    email = doc.email or (doc.parent.email if doc.parent else None)
    folder = folder or (Path(get_settings().inbox_dir) if get_settings().inbox_dir else None)
    if (email is None or folder is None or not get_settings().inbox_reply or email.mailbox != INBOX_MAILBOX
            or email.replied_at is not None or not email.sender):
        return None
    quotes = _quotes(email)
    if not quotes or any(q.status in NOT_DONE for q in quotes):
        return None  # another quote of this email is still being read: the last one replies
    summaries = [_summary(q) for q in quotes]
    subject = email.subject or "your quote"
    payload = {
        "to": email.sender, "subject": f"RE: {subject}"[:250],
        "messageId": email.graph_message_id.removeprefix("outlook:") if email.graph_message_id.startswith("outlook:") else None,
        "body": _body(summaries), "documents": summaries,
    }
    out = folder / OUTBOX
    try:
        out.mkdir(exist_ok=True)
        path = out / f"reply-{email.id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=1, default=str), encoding="utf-8")
        tmp.replace(path)  # appears complete, so the sync app never uploads half a file
    except OSError as exc:
        log.warning("could not write the reply for email %s: %s", email.id, exc)
        return None
    email.replied_at = datetime.now(UTC)
    session.commit()
    log.info("reply for email %s written to %s", email.id, path.name)
    return path
