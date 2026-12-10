"""Quotes dropped into a folder: the SharePoint "ADI Inbox" that a Power Automate flow fills from Outlook and the
OneDrive sync app keeps on this machine (mounted into the container as ADI_INBOX_DIR).

Every file that has finished syncing becomes a Document, exactly like an upload, and is then moved to the folder's
"processed" subfolder (the move syncs back to SharePoint, so the team sees what was handled). The flow may write a
sidecar "<file>.json" with the email's sender, subject and received time: it becomes the document's Email.
"""
from __future__ import annotations

import json
import logging
import shutil
import time
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Email
from app.service import SUPPORTED_MIMES, guess_mime, store_document

log = logging.getLogger(__name__)
PROCESSED = "processed"
UNSUPPORTED = "unsupported"
IGNORED_NAMES = ("~$", ".~", "desktop.ini", "thumbs.db")  # Office lock files, sync and Windows housekeeping
IGNORED_SUFFIXES = (".tmp", ".part", ".crdownload", ".partial")


class InboxNotConfigured(RuntimeError):
    pass


def inbox_dir() -> Path | None:
    d = get_settings().inbox_dir
    return Path(d) if d else None


def _is_candidate(p: Path) -> bool:
    name = p.name.lower()
    return (p.is_file() and not name.startswith(".") and not name.startswith(IGNORED_NAMES)
            and not name.endswith(IGNORED_SUFFIXES) and not name.endswith(".json"))


def _settled(p: Path, settle: float) -> bool:
    """Finished syncing: not modified for `settle` seconds (OneDrive writes large files in pieces)."""
    try:
        return time.time() - p.stat().st_mtime >= settle
    except OSError:
        return False


def _sidecar(p: Path) -> dict:
    side = p.with_name(p.name + ".json")
    if not side.exists():
        return {}
    try:
        data = json.loads(side.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        log.warning("unreadable sidecar %s", side.name)
        return {}


def _email_for(session: Session, p: Path, meta: dict) -> Email | None:
    if not meta:
        return None
    # the Outlook message id (from the flow) ties every attachment of one email to one Email, and one reply
    mid = meta.get("messageId") or meta.get("message_id") or meta.get("id")
    key = (f"outlook:{mid}" if mid else f"folder:{p.name}")[:512]
    email = session.scalar(select(Email).where(Email.graph_message_id == key))
    if email:
        return email
    received = None
    if meta.get("received"):
        try:
            received = datetime.fromisoformat(str(meta["received"]).replace("Z", "+00:00"))
        except ValueError:
            received = None
    sender = meta.get("from")
    if isinstance(sender, dict):  # the flow may write the whole "from" object
        sender = (sender.get("emailAddress") or {}).get("address") or sender.get("address")
    email = Email(graph_message_id=key, mailbox="sharepoint-inbox", subject=(meta.get("subject") or None),
                  sender=(str(sender)[:320] if sender else None), received_at=received)
    session.add(email)
    session.flush()
    return email


def _move(p: Path, folder: Path) -> None:
    """Move a file (and its sidecar) into a subfolder, never overwriting one already there."""
    folder.mkdir(exist_ok=True)
    for src in (p, p.with_name(p.name + ".json")):
        if not src.exists():
            continue
        dest = folder / src.name
        n = 1
        while dest.exists():
            dest = folder / f"{src.stem} ({n}){src.suffix}"
            n += 1
        try:
            shutil.move(str(src), str(dest))
        except OSError as exc:  # a file still locked by the sync app: it is deduplicated next time anyway
            log.warning("could not move %s to %s: %s", src.name, folder.name, exc)


def scan_inbox(session: Session, folder: Path | None = None, settle: float | None = None) -> dict:
    """Turn every settled file in the inbox folder into a Document. Returns counts and the new document ids."""
    folder = folder or inbox_dir()
    if folder is None:
        raise InboxNotConfigured("No inbox folder: set ADI_INBOX_DIR to the synced SharePoint folder")
    if not folder.is_dir():
        raise InboxNotConfigured(f"Inbox folder {folder} not found: is the SharePoint folder synced and mounted?")
    settle = get_settings().inbox_settle_seconds if settle is None else settle
    stats = {"files": 0, "documents": 0, "duplicates": 0, "unsupported": 0, "waiting": 0, "document_ids": []}
    for p in sorted(folder.iterdir(), key=lambda x: x.name):
        if not _is_candidate(p):
            continue
        if not _settled(p, settle):
            stats["waiting"] += 1  # still syncing: next run
            continue
        stats["files"] += 1
        mime = guess_mime(p.name)
        if mime not in SUPPORTED_MIMES:
            stats["unsupported"] += 1
            _move(p, folder / UNSUPPORTED)
            continue
        try:
            data = p.read_bytes()
        except OSError as exc:
            log.warning("could not read %s: %s", p.name, exc)
            stats["files"] -= 1
            stats["waiting"] += 1
            continue
        email = _email_for(session, p, _sidecar(p))
        doc, created = store_document(session, data, p.name, mime, email=email, source="sharepoint")
        session.commit()
        if created:
            stats["documents"] += 1
            stats["document_ids"].append(doc.id)
        else:
            stats["duplicates"] += 1
        _move(p, folder / PROCESSED)
    return stats
