"""The SharePoint inbox folder: a Power Automate flow saves Outlook attachments there, the sync app brings them here."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import worker
from app.db import SessionLocal, session_scope
from app.ingestion import folder as inbox
from app.models import Document
from tests.samples import dealer_quote_pdf


@pytest.fixture()
def client(monkeypatch):
    from app.service import process_document

    def run_inline(doc_id):
        with session_scope() as s:
            process_document(s, doc_id)

    monkeypatch.setattr(worker, "enqueue", run_inline)
    from app.api.main import app

    with TestClient(app) as c:
        yield c


def _old(p, seconds=60):
    t = time.time() - seconds
    os.utime(p, (t, t))


def test_scan_reads_settled_files_moves_them_and_keeps_the_email(client, tmp_path):
    quote = tmp_path / "20261204-093015_Quote_SVL75.pdf"
    quote.write_bytes(dealer_quote_pdf() + b"\n%inbox-1")
    (tmp_path / (quote.name + ".json")).write_text(json.dumps(
        {"from": "sales@dealer.example", "subject": "Quote for SVL75", "received": "2026-12-04T09:30:15Z"}))
    _old(quote)
    syncing = tmp_path / "20261204-093100_new.pdf"
    syncing.write_bytes(dealer_quote_pdf() + b"\n%inbox-2")  # just written: still syncing
    logo = tmp_path / "notes.zip"
    logo.write_bytes(b"PK")
    _old(logo)
    (tmp_path / "~$lockfile.pdf").write_bytes(b"x")

    with SessionLocal() as s:
        stats = inbox.scan_inbox(s, tmp_path, settle=10)
        assert (stats["files"], stats["documents"], stats["waiting"], stats["unsupported"]) == (2, 1, 1, 1)
        doc = s.get(Document, stats["document_ids"][0])
        assert doc.source == "sharepoint" and doc.email.sender == "sales@dealer.example"
        assert doc.email.subject == "Quote for SVL75"
    assert (tmp_path / "processed" / quote.name).exists() and (tmp_path / "processed" / (quote.name + ".json")).exists()
    assert (tmp_path / "unsupported" / "notes.zip").exists() and syncing.exists()

    # the same quote saved again later is recognised, not read twice
    again = tmp_path / "20261204-101500_Quote_SVL75.pdf"
    again.write_bytes((tmp_path / "processed" / quote.name).read_bytes())
    _old(again)
    with SessionLocal() as s:
        stats = inbox.scan_inbox(s, tmp_path, settle=10)
    assert stats["duplicates"] == 1 and stats["documents"] == 0


def test_fetch_button_reads_the_inbox_folder(client, tmp_path, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    monkeypatch.setattr(get_settings(), "inbox_settle_seconds", 0)
    f = tmp_path / "q.pdf"
    f.write_bytes(dealer_quote_pdf() + b"\n%inbox-3")
    r = client.post("/api/ingest/run")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sources"] == ["sharepoint"] and body["documents"] == 1 and "in_progress" in body
    assert client.get("/api/config").json()["inbox_configured"] is True


def test_fetch_without_any_source_says_so(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "inbox_dir", None)
    for k in ("graph_tenant_id", "graph_client_id", "graph_client_secret", "graph_mailbox"):
        monkeypatch.setattr(get_settings(), k, None)
    r = client.post("/api/ingest/run")
    assert r.status_code == 400 and "ADI_INBOX_DIR" in r.json()["detail"]


def test_a_failing_graph_does_not_block_the_inbox_folder(client, tmp_path, monkeypatch):
    from app.config import get_settings
    from app.ingestion import service as mail

    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    monkeypatch.setattr(get_settings(), "inbox_settle_seconds", 0)
    for k in ("graph_tenant_id", "graph_client_id", "graph_client_secret", "graph_mailbox"):
        monkeypatch.setattr(get_settings(), k, "x")

    def broken(session):
        raise RuntimeError("404 Not Found")

    monkeypatch.setattr(mail, "ingest_new_messages", broken)
    (tmp_path / "q.pdf").write_bytes(dealer_quote_pdf() + b"\n%inbox-4")
    r = client.post("/api/ingest/run")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sources"] == ["sharepoint"] and body["documents"] == 1 and "404" in body["graph_error"]
    with SessionLocal() as s:
        assert s.get(Document, body["document_ids"][0]).status != "received"


def test_an_emailed_quote_gets_a_reply_file_with_values_and_a_link(client, tmp_path, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    monkeypatch.setattr(get_settings(), "inbox_settle_seconds", 0)
    monkeypatch.setattr(get_settings(), "public_url", "http://quotes.example:8080/")
    meta = {"from": "rep@kubota.example", "subject": "DQP Quote SVL75", "messageId": "AAMkAD-1"}
    for n in (1, 2):  # two attachments of one email: one reply, sent when both are read
        f = tmp_path / f"q{n}.pdf"
        f.write_bytes(dealer_quote_pdf() + f"\n%reply-{n}".encode())
        (tmp_path / (f.name + ".json")).write_text(json.dumps(meta))
    r = client.post("/api/ingest/run")
    assert r.status_code == 200, r.text
    ids = r.json()["document_ids"]
    replies = list((tmp_path / "outbox").glob("*.json"))
    assert len(replies) == 1
    reply = json.loads(replies[0].read_text())
    assert reply["to"] == "rep@kubota.example" and reply["subject"] == "RE: DQP Quote SVL75"
    assert reply["messageId"] == "AAMkAD-1" and len(reply["documents"]) == 2
    assert {d["link"] for d in reply["documents"]} == {f"http://quotes.example:8080/documents/{i}" for i in ids}
    assert "Open this quote" in reply["body"] and reply["documents"][0]["total"] is not None

    # reprocessing later does not reply again
    client.post(f"/api/documents/{ids[0]}/reprocess")
    replies[0].unlink()
    from app.ingestion.reply import maybe_write_reply
    with SessionLocal() as s:
        assert maybe_write_reply(s, s.get(Document, ids[0])) is None


def test_no_reply_without_a_sender(client, tmp_path, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "inbox_dir", str(tmp_path))
    monkeypatch.setattr(get_settings(), "inbox_settle_seconds", 0)
    (tmp_path / "plain.pdf").write_bytes(dealer_quote_pdf() + b"\n%reply-3")
    assert client.post("/api/ingest/run").status_code == 200
    assert not (tmp_path / "outbox").exists()
