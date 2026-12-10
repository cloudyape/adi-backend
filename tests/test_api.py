"""End-to-end through the HTTP API: upload -> process -> records -> review, plus Graph ingestion."""
import base64

import pytest
from fastapi.testclient import TestClient

from app import worker
from app.db import session_scope
from app.ingestion.service import ingest_new_messages
from app.models import Document


@pytest.fixture()
def client(monkeypatch):
    from app.service import process_document

    def run_inline(doc_id):  # process synchronously so tests are deterministic
        with session_scope() as s:
            process_document(s, doc_id)

    monkeypatch.setattr(worker, "enqueue", run_inline)
    from app.api.main import app

    with TestClient(app) as c:
        yield c


def upload(client, path, mime):
    r = client.post("/api/documents/upload", files={"files": (path.name, path.read_bytes(), mime)})
    assert r.status_code == 200
    return r.json()["documents"][0]


def test_upload_extract_and_query(client, sample_dir):
    d = upload(client, sample_dir / "invoice_digital.pdf", "application/pdf")
    doc = client.get(f"/api/documents/{d['id']}").json()
    assert doc["status"] == "extracted" and doc["complexity"] == "easy" and doc["final_engine"] == "rules"
    assert doc["total_cost_usd"] == 0 and doc["record"]["data"]["total"] == 64500.0
    assert len(doc["attempts"]) == 1 and doc["attempts"][0]["accepted"]

    # duplicate upload is detected by content hash
    assert upload(client, sample_dir / "invoice_digital.pdf", "application/pdf")["duplicate"]

    recs = client.get("/api/records", params={"vendor": "Ridge Industrial"}).json()["items"]
    assert any(r["document_number"] == "RIS-2025-0142" for r in recs)
    assert client.get(f"/api/documents/{d['id']}/file").status_code == 200


def test_non_financial_is_ignored(client, sample_dir):
    d = upload(client, sample_dir / "letter.pdf", "application/pdf")
    assert client.get(f"/api/documents/{d['id']}").json()["status"] == "ignored"


def test_scanned_without_ocr_or_azure_goes_to_review_then_human_corrects(client, sample_dir):
    d = upload(client, sample_dir / "invoice_scanned.pdf", "application/pdf")
    doc = client.get(f"/api/documents/{d['id']}").json()
    # No OCR binary on the test host and no Azure configured -> every engine is skipped -> human review
    assert doc["status"] == "needs_review"
    assert d["id"] in [x["id"] for x in client.get("/api/review-queue").json()["items"]]

    r = client.post(f"/api/documents/{d['id']}/review", json={"action": "approve", "data": {"document_type": "invoice"}})
    assert r.status_code == 400 and "dealer name missing" in r.json()["detail"]

    corrected = {
        "document_type": "invoice", "document_number": "RIS-2025-0142", "document_date": "2025-08-14",
        "currency": "USD", "vendor": {"name": "Ridge Industrial Supply Inc"},
        "buyer": {"name": "Sample Farms LLC"},
        "line_items": [{"description": "Chairs", "quantity": 10, "unit_price": 6000, "amount": 60000}],
        "subtotal": 60000, "tax_total": 4500, "total": 64500,
    }
    r = client.post(f"/api/documents/{d['id']}/review", json={"action": "approve", "reviewer": "qa@example.com", "data": corrected})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "approved" and body["record"]["verified"] and body["reviews"][0]["changes"]


def test_stats(client, sample_dir):
    upload(client, sample_dir / "quotation_digital.pdf", "application/pdf")
    s = client.get("/api/stats").json()
    assert s["documents_total"] >= 1 and "easy" in s["by_complexity"]
    assert any(e["engine"] == "rules" for e in s["engines"])


def test_analytics(client, sample_dir):
    upload(client, sample_dir / "quotation_digital.pdf", "application/pdf")
    a = client.get("/api/analytics?months=6").json()
    assert a["kpis"]["quotes"] >= 1 and a["kpis"]["quoted_value"] > 0
    assert len(a["monthly"]) == 6 and sum(m["quotes"] for m in a["monthly"]) >= 1
    assert len(a["throughput"]) == 30 and sum(d["documents"] for d in a["throughput"]) >= 1
    assert {p["key"] for p in a["pipeline"]} == {"auto", "approved", "review", "failed", "duplicate"}
    assert a["dealers"] and a["series"] and len(a["margin_bins"]) == 7


class FakeGraph:
    mailbox = "accounts@example.com"

    def __init__(self, pdf: bytes, html: str):
        self.pdf, self.html = pdf, html

    def messages_since(self, since, limit):
        yield {"id": "m1", "subject": "Invoice RIS-0142", "from": {"emailAddress": {"address": "billing@vendor.example"}},
               "receivedDateTime": "2025-09-10T10:00:00Z", "hasAttachments": True, "bodyPreview": "Please find attached",
               "body": {"contentType": "html", "content": "<p>Please find attached</p>"}}
        yield {"id": "m2", "subject": "Invoice QP-7781", "from": {"emailAddress": {"address": "print@quick.in"}},
               "receivedDateTime": "2025-09-11T10:00:00Z", "hasAttachments": False, "bodyPreview": "",
               "body": {"contentType": "html", "content": self.html}}
        yield {"id": "m3", "subject": "Lunch?", "from": {"emailAddress": {"address": "a@b.c"}},
               "receivedDateTime": "2025-09-12T10:00:00Z", "hasAttachments": False, "bodyPreview": "",
               "body": {"contentType": "text", "content": "Lunch at 1?"}}

    def attachments(self, message_id):
        yield {"@odata.type": "#microsoft.graph.fileAttachment", "name": "logo.png", "contentType": "image/png",
               "isInline": True, "content": b"\x89PNG tiny"}
        yield {"@odata.type": "#microsoft.graph.fileAttachment", "name": "INV-0142.pdf", "contentType": "application/pdf",
               "isInline": False, "contentBytes": base64.b64encode(self.pdf).decode(), "content": self.pdf}


def test_graph_ingestion(client, sample_dir):
    from tests.samples import INVOICE_EMAIL_HTML, invoice_pdf

    # Slightly different bytes than earlier tests so the hash dedupe doesn't hide it
    pdf = invoice_pdf() + b"\n%ingest"
    with session_scope() as s:
        stats = ingest_new_messages(s, FakeGraph(pdf, INVOICE_EMAIL_HTML.replace("QP-7781", "QP-7782")))
    assert stats["messages"] == 3 and stats["documents"] == 2  # inline logo + lunch email skipped
    with session_scope() as s:
        stats2 = ingest_new_messages(s, FakeGraph(pdf, INVOICE_EMAIL_HTML))
        assert stats2["skipped_existing"] == 3 and stats2["documents"] == 0
        sources = {d.source for d in s.query(Document).filter(Document.id.in_(stats["document_ids"]))}
    assert sources == {"email", "email_body"}


def test_duplicate_invoice_is_flagged(client, sample_dir):
    from tests.samples import invoice_pdf

    first = upload(client, sample_dir / "invoice_digital.pdf", "application/pdf")  # may already exist from earlier test
    r = client.post("/api/documents/upload", files={"files": ("copy-of-invoice.pdf", invoice_pdf() + b"\n%copy", "application/pdf")})
    dup = client.get(f"/api/documents/{r.json()['documents'][0]['id']}").json()
    assert dup["status"] == "duplicate" and f"duplicate of document #{first['id']}" in dup["error"]


def test_dealer_quote_end_to_end_and_review_derives_margin(client):
    from tests.samples import dealer_quote_pdf

    r = client.post("/api/documents/upload", files={"files": ("dealer_quote.pdf", dealer_quote_pdf(), "application/pdf")})
    doc_id = r.json()["documents"][0]["id"]
    doc = client.get(f"/api/documents/{doc_id}").json()
    assert doc["status"] == "extracted" and doc["final_engine"] == "rules"
    data = doc["record"]["data"]
    li = data["line_items"][0]
    assert (li["series"], li["model"], li["base_price"], li["margin_percent"]) == ("5E Series", "5050E 4WD", 85000, 5)
    assert len(li["options"]) == 2 and data["notes"].startswith("Delivery")

    rec = next(x for x in client.get("/api/records", params={"doc_type": "quotation"}).json()["items"] if x["document_id"] == doc_id)
    assert rec["margin_amount"] == 5175

    # Reviewer changes the margin to 6% and clears the amount: the amount is recalculated
    data["line_items"][0].update(margin_percent=6, margin_amount=None)
    data.update(margin_percent=None, margin_amount=None)
    body = client.post(f"/api/documents/{doc_id}/review", json={"action": "correct", "data": data}).json()
    new = body["record"]["data"]
    assert new["line_items"][0]["margin_amount"] == 6210 and new["margin_amount"] == 6210 and new["margin_percent"] == 6


def test_ktc_export_has_the_team_columns(client):
    import io

    import openpyxl
    from tests.samples import dealer_quote_pdf

    client.post("/api/documents/upload", files={"files": ("export_quote.pdf", dealer_quote_pdf() + b"\n%export", "application/pdf")})
    r = client.get("/api/export/quotes.xlsx")
    assert r.status_code == 200
    ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
    header = [c.value for c in ws[1]]
    assert header[:18] == ["Quote Date", "Series", "Model", "Options", "Base Price", "Discount", "Subtotal",
                           "Sales Tax / Fee", "Total Price", "Margin by $", "Margin by %", "CEBDM", "Dealer Name",
                           "Customer Name", "Customer State", "Sales Region", "Attachment URL", "Comments/Notes"]
    assert ws.max_row >= 2 and ws.cell(2, 17).hyperlink is not None
    lines = openpyxl.load_workbook(io.BytesIO(r.content))["Quote lines"]
    assert lines.max_row - 1 >= 3  # the sample quote's machine line and its two other lines, one row each


def test_ktc_export_lists_lines_without_a_model_under_options(client):
    from app import export
    from tests.samples import dealer_quote_pdf

    doc_id = client.post("/api/documents/upload", files={"files": ("plain.pdf", dealer_quote_pdf() + b"\n%plain", "application/pdf")}).json()["documents"][0]["id"]
    data = client.get(f"/api/documents/{doc_id}").json()["record"]["data"]
    data["line_items"] = [{"description": "Tel", "amount": 49}, {"description": "Gobhi", "amount": 12}, {"description": "Aalu", "amount": 15}]
    client.post(f"/api/documents/{doc_id}/review", json={"action": "correct", "data": data})
    with session_scope() as s:
        row = next(r for r in export.rows(s, "http://x") if r["Document ID"] == doc_id)
    assert row["Options"] == "Tel, Gobhi, Aalu" and row["Options Total"] == 76 and row["Model"] is None


def test_all_data_export_has_every_field(client):
    import io

    import openpyxl
    from tests.samples import dealer_quote_pdf

    client.post("/api/documents/upload", files={"files": ("all_data.pdf", dealer_quote_pdf() + b"\n%alldata", "application/pdf")})
    r = client.get("/api/export/all-data.xlsx")
    assert r.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["Quotes", "Line items", "Discounts", "Fees & taxes", "Field guide", "NSP rules"]
    groups = [c.value for c in wb["Quotes"][1]]
    head = [c.value for c in wb["Quotes"][2]]
    assert groups[0] == "Validation & pricing" and "Document" in groups and "Other fields" in groups
    for col in ("Source file", "Document type", "Quote / document date", "Dealer name", "Dealer ID", "Customer state",
                "Trade payoff", "Cash vs. finance", "Net Selling Price", "Out-the-door price", "Competitor mentioned",
                "Trusted (all critical confirmed)", "Salesperson", "Link"):
        assert col in head, col
    rows = [[c.value for c in row] for row in wb["Quotes"].iter_rows(min_row=3)]
    mine = next(r for r in rows if r[head.index("Source file")] == "all_data.pdf")
    assert mine[head.index("Net Selling Price")] is not None and mine[head.index("Out-the-door price")] is not None
    items = [c.value for c in wb["Line items"][1]]
    assert "Line type" in items and "Selling price" in items and wb["Line items"].max_row >= 2


def test_all_data_download_as_csv_and_by_period(client):
    import csv
    import io
    from datetime import date

    from app.client_export import months_ago, period_range
    from tests.samples import dealer_quote_pdf

    client.post("/api/documents/upload", files={"files": ("period.pdf", dealer_quote_pdf() + b"\n%period", "application/pdf")})
    r = client.get("/api/export/all-data?format=csv&period=1m")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    head = rows[0]
    assert head[0] == "Source File" and len(head) == len(set(head))  # unique names
    assert not {"Doc ID", "Line Number", "Quote Row", "Pages", "Currency"} & set(head)
    for col in ("Dealer Name", "Customer State", "Net Selling Price", "Out The Door Price", "Equipment", "Model", "Line Amount"):
        assert col in head, col
    assert len(rows) > 1 and all(row[0] for row in rows[1:])  # every line carries its source file
    assert client.get("/api/export/all-data?format=xlsx&period=6m").status_code == 200
    today = date.today().isoformat()
    assert client.get(f"/api/export/all-data?period=custom&from={today}&to={today}").status_code == 200
    assert client.get("/api/export/all-data?period=custom&from=2020-01-01&to=2999-01-01").status_code == 400  # future
    assert client.get("/api/export/all-data?format=pdf").status_code == 400
    old = client.get("/api/export/all-data?format=csv&period=custom&from=2020-01-01&to=2020-01-31")
    assert len(list(csv.reader(io.StringIO(old.content.decode("utf-8-sig"))))) == 1  # nothing received then
    assert months_ago(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert period_range("3m", None, None, today=date(2026, 12, 11)) == (date(2026, 9, 11), date(2026, 12, 11))
