"""Worker and admin roles: workers see and send only their own quotes; admins review everything."""
import pytest
from fastapi.testclient import TestClient

from app import worker
from app.db import session_scope

WORKER_A = {"X-Dev-Role": "worker", "X-Dev-User": "a@worker.example"}
WORKER_B = {"X-Dev-Role": "worker", "X-Dev-User": "b@worker.example"}
ADMIN = {"X-Dev-Role": "admin", "X-Dev-User": "boss@example.com"}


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


def _upload(client, headers, tag):
    from tests.samples import dealer_quote_pdf

    r = client.post("/api/documents/upload", headers=headers,
                    files={"files": (f"{tag}.pdf", dealer_quote_pdf() + f"\n%{tag}".encode(), "application/pdf")})
    assert r.status_code == 200
    return r.json()["documents"][0]["id"]


def test_worker_sees_only_own_quotes_and_no_admin_pages(client):
    mine = _upload(client, WORKER_A, "roles-a")
    theirs = _upload(client, WORKER_B, "roles-b")
    ids = [d["id"] for d in client.get("/api/documents", headers=WORKER_A).json()["items"]]
    assert mine in ids and theirs not in ids
    assert client.get(f"/api/documents/{theirs}", headers=WORKER_A).status_code == 404
    assert client.get(f"/api/documents/{theirs}/file", headers=WORKER_A).status_code == 404
    for path in ("/api/review-queue", "/api/stats", "/api/analytics", "/api/records", "/api/rejected", "/api/dealers"):
        assert client.get(path, headers=WORKER_A).status_code == 403, path
    assert client.post(f"/api/documents/{mine}/reprocess", headers=WORKER_A).status_code == 200
    assert client.post(f"/api/documents/{theirs}/reprocess", headers=WORKER_A).status_code == 404
    assert client.delete(f"/api/documents/{mine}", headers=WORKER_A).status_code == 403
    assert client.get("/api/me", headers=WORKER_A).json()["role"] == "worker"
    admin_ids = [d["id"] for d in client.get("/api/documents?limit=500", headers=ADMIN).json()["items"]]
    assert {mine, theirs} <= set(admin_ids)


def test_send_for_review_then_corrections_then_approval(client):
    doc_id = _upload(client, WORKER_A, "roles-flow")
    url = f"/api/documents/{doc_id}/review"
    assert client.post(url, headers=WORKER_A, json={"action": "approve"}).status_code == 403
    data = client.get(f"/api/documents/{doc_id}", headers=WORKER_A).json()["record"]["data"]
    data["notes"] = "edited by worker"
    body = client.post(url, headers=WORKER_A, json={"action": "submit", "data": data}).json()
    assert body["status"] == "under_review" and body["record"]["data"]["notes"] == "edited by worker"
    assert not body["record"]["verified"]
    assert client.post(url, headers=WORKER_A, json={"action": "submit"}).status_code == 400  # already in review
    assert doc_id in [d["id"] for d in client.get("/api/review-queue", headers=ADMIN).json()["items"]]

    assert client.post(url, headers=ADMIN, json={"action": "request_changes"}).status_code == 400  # needs a note
    body = client.post(url, headers=ADMIN, json={"action": "request_changes", "comment": "Customer name is wrong"}).json()
    assert body["status"] == "corrections_requested" and body["reviews"][-1]["comment"] == "Customer name is wrong"
    assert client.post(url, headers=WORKER_A, json={"action": "submit"}).json()["status"] == "under_review"
    body = client.post(url, headers=ADMIN, json={"action": "approve"}).json()
    assert body["status"] == "approved"
    assert client.get(f"/api/documents/{doc_id}", headers=WORKER_A).json()["status"] == "approved"


def test_worker_cannot_send_someone_elses_quote(client):
    doc_id = _upload(client, WORKER_B, "roles-other")
    r = client.post(f"/api/documents/{doc_id}/review", headers=WORKER_A, json={"action": "submit"})
    assert r.status_code == 404


def test_b2c_token_roles(monkeypatch):
    from fastapi import HTTPException

    from app import auth
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "auth_roles_claim", "extension_groups")
    u = auth.user_from_claims({"oid": "1", "emails": ["d@x.example"], "extension_groups": ["Worker"], "name": "D"})
    assert (u.role, u.email, u.id) == ("worker", "d@x.example", "1")
    assert auth.user_from_claims({"sub": "2", "extension_Groups": "admin,other"}).role == "admin"
    with pytest.raises(HTTPException):
        auth.user_from_claims({"sub": "3", "extension_groups": ["Guest"]})
    assert auth.worker_may("GET", "/api/documents/12") and not auth.worker_may("DELETE", "/api/documents/12")


def test_b2c_mode_needs_a_token(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "auth_mode", "b2c")
    assert client.get("/api/documents").status_code == 401
    assert client.get("/api/documents", headers=ADMIN).status_code == 401  # dev headers mean nothing here
    assert client.get("/api/health").status_code == 200


def test_admin_cannot_edit_a_workers_quote_and_it_stays_in_the_queue_until_decided(client):
    doc_id = _upload(client, WORKER_A, "roles-sticky")
    url = f"/api/documents/{doc_id}/review"
    queue = lambda: [d["id"] for d in client.get("/api/review-queue", headers=ADMIN).json()["items"]]  # noqa: E731
    assert doc_id not in queue()  # not sent yet
    client.post(url, headers=WORKER_A, json={"action": "submit"})
    data = client.get(f"/api/documents/{doc_id}", headers=ADMIN).json()["record"]["data"]
    assert client.post(url, headers=ADMIN, json={"action": "correct", "data": data}).status_code == 403
    assert client.post(f"/api/documents/{doc_id}/reprocess", headers=WORKER_A).status_code == 409  # waiting for admin

    client.post(url, headers=ADMIN, json={"action": "request_changes", "comment": "Fix the date"})
    assert doc_id in queue()  # back with the worker, still the admins' to decide
    assert client.post(f"/api/documents/{doc_id}/reprocess", headers=WORKER_A).status_code == 200
    assert doc_id in queue()  # reprocessed, still waiting for a decision
    client.post(url, headers=WORKER_A, json={"action": "submit"})
    client.post(url, headers=ADMIN, json={"action": "reject", "reason": "Other", "comment": "not ours"})
    assert doc_id not in queue()
    assert client.post(f"/api/documents/{doc_id}/reprocess", headers=WORKER_A).status_code == 409  # rejected
    history = [r["action"] for r in client.get(f"/api/documents/{doc_id}", headers=WORKER_A).json()["reviews"]]
    assert history == ["submit", "request_changes", "reprocess", "submit", "reject"]


def test_admin_still_edits_own_uploads(client):
    doc_id = _upload(client, ADMIN, "roles-admin-own")
    data = client.get(f"/api/documents/{doc_id}", headers=ADMIN).json()["record"]["data"]
    data["notes"] = "admin note"
    r = client.post(f"/api/documents/{doc_id}/review", headers=ADMIN, json={"action": "correct", "data": data})
    assert r.status_code == 200 and r.json()["record"]["data"]["notes"] == "admin note"


def test_admin_approves_a_corrected_worker_quote_even_if_the_page_sends_its_form(client):
    doc_id = _upload(client, WORKER_A, "roles-approve-fixed")
    url = f"/api/documents/{doc_id}/review"
    client.post(url, headers=WORKER_A, json={"action": "submit"})
    client.post(url, headers=ADMIN, json={"action": "request_changes", "comment": "Fix the notes"})
    data = client.get(f"/api/documents/{doc_id}", headers=WORKER_A).json()["record"]["data"]
    data["notes"] = "fixed by worker"
    client.post(url, headers=WORKER_A, json={"action": "submit", "data": data})
    tampered = dict(data, notes="changed by admin")
    r = client.post(url, headers=ADMIN, json={"action": "approve", "data": tampered})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert r.json()["record"]["data"]["notes"] == "fixed by worker"  # the worker's data, untouched


def test_old_dealer_role_name_still_signs_in_as_worker(client):
    assert client.get("/api/me", headers={"X-Dev-Role": "dealer"}).json()["role"] == "worker"


def test_worker_downloads_the_excel_with_only_their_own_quotes(client):
    import io

    import openpyxl

    _upload(client, WORKER_A, "xl-a")
    _upload(client, WORKER_B, "xl-b")

    def files(headers):
        r = client.get("/api/export/all-data.xlsx", headers=headers)
        assert r.status_code == 200
        ws = openpyxl.load_workbook(io.BytesIO(r.content))["Quotes"]
        col = [c.value for c in ws[2]].index("Source file")
        return {row[col] for row in ws.iter_rows(min_row=3, values_only=True)}

    assert "xl-a.pdf" in files(WORKER_A) and "xl-b.pdf" not in files(WORKER_A)
    assert {"xl-a.pdf", "xl-b.pdf"} <= files(ADMIN)
    assert client.get("/api/export/quotes.xlsx", headers=WORKER_A).status_code == 403  # the KTC sheet stays admin-only
