"""Rejection reasons, the rejected-quotes list and Excel, delete, bulk reprocess, and versioned settings."""
import io
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import worker
from app.db import session_scope
from tests import samples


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


def new_quote(client) -> int:
    """A fresh document each time (unique bytes, so the upload isn't deduplicated)."""
    html = samples.INVOICE_EMAIL_HTML + f"<!-- {uuid.uuid4()} -->"
    r = client.post("/api/documents/upload", files={"files": ("invoice.html", html.encode(), "text/html")})
    return r.json()["documents"][0]["id"]


def reject(client, doc_id, reason="Wrong total", comment=None):
    return client.post(f"/api/documents/{doc_id}/review",
                       json={"action": "reject", "reviewer": "tester", "reason": reason, "comment": comment})


def test_reject_needs_a_reason_and_shows_in_the_rejected_list_and_excel(client):
    doc_id = new_quote(client)
    assert client.post(f"/api/documents/{doc_id}/review", json={"action": "reject"}).status_code == 400
    assert reject(client, doc_id, "Other").status_code == 400  # "Other" needs a description
    r = reject(client, doc_id, "Wrong total", "total read from the finance block")
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert r.json()["reviews"][-1]["reason"] == "Wrong total"

    listing = client.get("/api/rejected", params={"reason": "Wrong total"}).json()
    row = next(x for x in listing["items"] if x["id"] == doc_id)
    assert row["note"] == "total read from the finance block" and row["rejected_by"] == "tester"
    assert any(c["reason"] == "Wrong total" and c["count"] >= 1 for c in listing["reasons"])
    assert all(x["id"] != doc_id for x in client.get("/api/rejected", params={"reason": "Not a quote"}).json()["items"])

    xlsx = client.get("/api/rejected.xlsx", params={"reason": "Wrong total"})
    assert xlsx.status_code == 200
    ws = load_workbook(io.BytesIO(xlsx.content)).active
    header = [c.value for c in ws[1]]
    assert header[:3] == ["Rejected on", "Reason", "Note"]
    assert any(row[header.index("Link")].endswith(f"/documents/{doc_id}") for row in ws.iter_rows(min_row=2, values_only=True))


def test_bulk_reprocess_of_rejected_quotes_keeps_the_before_view(client):
    doc_id = new_quote(client)
    reject(client, doc_id, "Wrong dealer")
    est = client.post("/api/reprocess", json={"status": "rejected", "reason": "Wrong dealer", "dry_run": True}).json()
    assert est["count"] >= 1 and "estimated_cost_usd" in est
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "rejected"  # a dry run changes nothing

    out = client.post("/api/reprocess", json={"document_ids": [doc_id]}).json()
    assert out["queued"] == [doc_id]
    doc = client.get(f"/api/documents/{doc_id}").json()
    assert doc["status"] != "rejected" and doc["previous_status"] == "rejected"
    assert doc["settings_version"] == out["settings_version"] and doc["changes_since_reprocess"] == []


def test_approved_quotes_are_protected_from_reprocessing(client):
    doc_id = new_quote(client)
    assert client.post(f"/api/documents/{doc_id}/review", json={"action": "approve", "reviewer": "t"}).status_code == 200
    assert client.post(f"/api/documents/{doc_id}/reprocess").status_code == 409
    skipped = client.post("/api/reprocess", json={"document_ids": [doc_id], "dry_run": True}).json()
    assert skipped["count"] == 0 and skipped["skipped"][0]["id"] == doc_id
    assert client.post(f"/api/documents/{doc_id}/reprocess", params={"force": True}).status_code == 200


def test_delete_removes_the_quote_and_its_record(client):
    doc_id = new_quote(client)  # same number as the other test quotes, so it's a duplicate until approved
    assert client.post(f"/api/documents/{doc_id}/review", json={"action": "approve", "reviewer": "t"}).status_code == 200
    assert any(r["document_id"] == doc_id for r in client.get("/api/records").json()["items"])
    assert client.delete(f"/api/documents/{doc_id}").json()["deleted"] == [doc_id]
    assert client.get(f"/api/documents/{doc_id}").status_code == 404
    assert all(r["document_id"] != doc_id for r in client.get("/api/records").json()["items"])
    assert client.delete(f"/api/documents/{doc_id}").status_code == 404


def test_settings_versions_save_compare_activate_and_revert(client):
    first = client.get("/api/settings").json()
    active = first["active"]
    data = active["data"]
    assert data["texts"]["llm_prompt"] and "fee" in data["patterns"]

    bad = {**data, "patterns": {**data["patterns"], "fee": ["(unclosed"]}}
    assert client.post("/api/settings/versions", json={"data": bad}).status_code == 422

    changed = {**data, "patterns": {**data["patterns"], "fee": [*data["patterns"]["fee"], "hauling"]},
               "thresholds": {**data["thresholds"], "accept_confidence": 0.9}}
    draft = client.post("/api/settings/versions", json={"data": changed, "note": "hauling is a fee", "created_by": "t",
                                                        "based_on": active["version"]}).json()
    assert draft["status"] == "draft" and not draft["active"]
    assert client.get("/api/settings").json()["active"]["version"] == active["version"]  # drafts aren't used yet

    diff = client.get("/api/settings/compare", params={"a": active["version"], "b": draft["version"]}).json()["changes"]
    fee = next(c for c in diff if c["key"] == "fee")
    assert fee["added"] == ["hauling"] and fee["removed"] == []
    assert any(c["key"] == "accept_confidence" and c["after"] == 0.9 for c in diff)

    now = client.post(f"/api/settings/versions/{draft['version']}/activate", json={"by": "t"}).json()
    assert now["version"] == draft["version"] and now["active"]
    doc_id = new_quote(client)
    assert client.get(f"/api/documents/{doc_id}").json()["settings_version"] == draft["version"]

    back = client.post(f"/api/settings/versions/{active['version']}/activate", json={"by": "t"}).json()
    assert back["version"] > draft["version"] and back["note"] == f"Revert to v{active['version']}"
    assert back["data"] == active["data"] and back["active"]
    versions = client.get("/api/settings").json()["versions"]
    assert [v["active"] for v in versions].count(True) == 1


def test_trial_run_of_a_version_changes_nothing(client):
    doc_id = new_quote(client)
    reject(client, doc_id, "Wrong customer")
    version = client.get("/api/settings").json()["active"]["version"]
    t = client.post(f"/api/settings/versions/{version}/tests", json={"document_ids": [doc_id]}).json()
    for _ in range(100):
        t = client.get(f"/api/settings/tests/{t['id']}").json()
        if t["status"] in ("done", "failed"):
            break
        time.sleep(0.1)
    assert t["status"] == "done" and t["done"] == 1
    assert t["results"][0]["document_id"] == doc_id and t["results"][0]["rejection_reason"] == "Wrong customer"
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "rejected"
    assert client.post(f"/api/settings/versions/{version}/tests", json={"reason": "No such reason"}).status_code == 400
