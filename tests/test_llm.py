"""Azure OpenAI engine against a mocked chat-completions API: schema mapping, grounding, retries.

All names and numbers are synthetic.
"""
import json

import httpx
import pytest

from app.config import get_settings
from app.pipeline.engines.llm import AzureOpenAIEngine, amount_in_text, number_in_text, to_document
from app.pipeline.preprocess import DocumentContext, PageInfo
from app.pipeline.validation import validate
from app.schemas import DocType

TEXT = """Salesperson: Pat Example  PINECREST KUBOTA  100 Example Rd, Springfield 555-010-0100
QUOTE #: 900123 DATE: 03/27/2026
Customer Name: SAMPLE FARMS LLC
1 SVL75-3HW TRACK LOADER BASIC UNIT $80,000.00 $70,000.00 $70,000.00
1 AP-SB72 72 IN BUCKET $3,000.00 $2,500.00 $2,500.00
1 AP-PF48 48 IN PALLET FORKS $1,500.00 $1,200.00 $1,200.00
Multi Unit Discount ($700.00)
SUBTOTAL: $73,000.00  Applicable Sales Tax: $4,380.00  TOTALAMOUNTDUE: $77,380.00"""

REPLY = {
    "document_kind": "quote",
    "dealer": {"name": "Pinecrest Kubota", "address": "100 Example Rd, Springfield", "phone": "555-010-0100", "email": None},
    "customer": {"name": "Sample Farms LLC", "address": None, "phone": None, "email": None},
    "document_number": "900123", "document_date": "2026-03-27", "valid_until": None, "currency": "USD",
    "machines": [{"series": "SVL", "model": "SVL75-3HW", "description": "Track loader basic unit", "quantity": 1,
                  "list_price": 80000.0, "base_price": 70000.0,
                  "options": [{"code": "AP-SB72", "description": "72 in bucket", "price": 2500.0},
                              {"code": "AP-PF48", "description": "48 in pallet forks", "price": 1200.0}]}],
    "subtotal": 73000.0, "discount_total": 700.0, "tax_total": 4380.0, "fees_total": None, "trade_in": None,
    "total": 77380.0, "total_label": "TOTAL AMOUNT DUE", "notes": None, "confidence": 0.93, "problems": [],
}


def ctx(text=TEXT):
    return DocumentContext(path=None, mime_type="application/pdf", filename="q.pdf", pages=[PageInfo(1, text, "text_layer")])


@pytest.fixture()
def aoai(monkeypatch):
    for k, v in {"ADI_AOAI_ENDPOINT": "https://aoai.test", "ADI_AOAI_KEY": "test-key", "ADI_AOAI_DEPLOYMENT": "gpt-4o"}.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def transport(reply: dict, calls: list, fail_first: list | None = None):
    fails = list(fail_first or [])

    def handler(request: httpx.Request) -> httpx.Response:
        if fails:
            step = fails.pop(0)
            if step == "eof":
                raise httpx.ConnectError("EOF occurred in violation of protocol")
            return httpx.Response(step, headers={"retry-after": "1"})
        calls.append(json.loads(request.content))
        assert request.headers["api-key"] == "test-key" and "/deployments/gpt-4o/chat/completions" in request.url.path
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply)}}],
                                         "usage": {"prompt_tokens": 1500, "completion_tokens": 400}})

    return httpx.MockTransport(handler)


def test_maps_reply_grounds_values_and_passes_validation(aoai):
    calls = []
    r = AzureOpenAIEngine(transport(REPLY, calls, fail_first=[429, "eof"])).extract(ctx())
    body = calls[0]
    assert body["response_format"]["json_schema"]["strict"] is True and body["temperature"] == 0
    d = r.document
    assert (d.document_type, d.vendor.name, d.document_number, d.document_date, d.total) == (
        DocType.QUOTATION, "Pinecrest Kubota", "900123", "2026-03-27", 77380.0)
    li = d.line_items[0]
    assert (li.model, li.base_price, li.msrp, len(li.options), li.amount) == ("SVL75-3HW", 70000.0, 80000.0, 2, 73700.0)
    assert not r.issues and r.cost_usd > 0 and r.input_tokens == 1500
    report = validate(d, r.engine_confidence, r.issues)
    assert report.passed, report.messages()


def test_hallucinated_total_is_flagged_and_not_accepted(aoai):
    r = AzureOpenAIEngine(transport(dict(REPLY, total=99999.0), [])).extract(ctx())
    assert r.engine_confidence <= 0.3 and any("not printed" in w for w in r.warnings)
    assert not validate(r.document, r.engine_confidence, r.issues).passed


def test_unconfigured_engine_is_skipped():
    assert not AzureOpenAIEngine().available()


def test_grounding_helpers_tolerate_ocr_formatting():
    assert amount_in_text(77380.0, "TOTALAMOUNTDUE: $77,380.00") and amount_in_text(77380.0, "Total 77 380")
    assert amount_in_text(70000.0, "$70,000.00") and not amount_in_text(70000.5, "$70,000.00")
    assert number_in_text("Q-0101-TOWN-000123", "QUOTE NUMBER Q-0101-TOWN-000123")
    assert number_in_text("900123", "QUOTE #: 900123") and not number_in_text("777777", "QUOTE #: 900123")


def test_non_quote_pages_map_to_other():
    d = to_document(dict(REPLY, document_kind="warranty", machines=[], total=None))
    assert d.document_type == DocType.OTHER and not d.line_items


def test_stock_serial_offers_and_sale_contract_are_mapped():
    doc = to_document({
        "document_kind": "sale_contract", "dealer": {"name": "Sample Tractor Co"}, "customer": {"name": "Field Services LLC"},
        "machines": [{"model": "SVL97-2", "stock_number": "T100", "serial_number": "KBCZ000X1", "base_price": 90000,
                      "options": [{"code": None, "description": "Open station", "price": 0}]}],
        "offers": [{"kind": "finance_rate", "description": "4.99% APR 84 months", "percent": 4.99, "term_months": 84,
                    "amount": None, "monthly_payment": None},
                   {"kind": "rebate", "description": "", "percent": None, "amount": None, "term_months": None, "monthly_payment": None}],
        "deductions": [], "subtotal": 90000, "total": None,
    })
    assert doc.document_type == DocType.INVOICE
    li = doc.line_items[0]
    assert (li.stock_number, li.serial_number) == ("T100", "KBCZ000X1") and li.options[0].price == 0
    assert doc.offers == [{"kind": "finance_rate", "description": "4.99% APR 84 months", "percent": 4.99, "term_months": 84}]


def test_missing_grand_total_is_calculated_and_totals_rows_are_flagged():
    from app.pipeline.derive import derive
    from app.schemas import ExtractedDocument, LineItem, Party

    doc = ExtractedDocument(document_type=DocType.QUOTATION, currency="USD", vendor=Party(name="Sample Tractor Co"),
                            document_date="2026-01-05", line_items=[LineItem(model="KX030-4R1", quantity=1, unit_price=46500, amount=46500)],
                            subtotal=46750, tax_total=3720, other_charges=77.64)
    assert "no grand total printed" in " ".join(derive(doc)) and doc.total == 50547.64
    assert not [i for i in validate(doc).issues if i.field == "total"]

    bad = ExtractedDocument(document_type=DocType.QUOTATION, currency="USD", vendor=Party(name="Sample Tractor Co"), total=53200,
                            line_items=[LineItem(description="Sales Price Total", quantity=1, unit_price=53200, amount=53200)])
    assert any(i.code == "total_as_item" for i in validate(bad).issues)


def test_offers_are_written_plainly_for_the_export():
    from app.export import offers_text

    assert offers_text([{"kind": "finance_rate", "percent": 4.99, "term_months": 84},
                        {"kind": "payment_plan", "term_months": 60, "monthly_payment": 2109.26, "amount": 119105.2},
                        {"kind": "rebate", "percent": 10}]) == "4.99% APR 84 months; 60 months $2,109.26/month financed $119,105.20; Rebate 10%"
    assert offers_text([]) is None


def test_party_labels_are_stripped_from_names():
    from app.pipeline.engines.llm import _name
    assert _name("Dealer\nHalwai LLC") == "Halwai LLC"
    assert _name("Sold To: Sample Farms LLC") == "Sample Farms LLC"
    assert _name("Customer Equipment LLC") == "Customer Equipment LLC"


def test_webp_photos_go_to_azure_as_png(tmp_path):
    from PIL import Image
    from app.pipeline.preprocess import analyze
    p = tmp_path / "quote.webp"
    Image.new("RGB", (40, 30), "white").save(p, format="WEBP")
    ctx = analyze(p, "image/webp", "quote.webp")
    assert ctx.azure_bytes.startswith(b"\x89PNG")


def test_photo_extensions_are_recognised_without_a_declared_type():
    from app.service import guess_mime
    assert guess_mime("quote.webp") == "image/webp"
    assert guess_mime("quote.WEBP", "application/octet-stream") == "image/webp"


def test_an_offer_without_figures_is_shown_as_printed():
    from app.export import offers_text
    assert offers_text([{"kind": "payment_plan", "description": "36 hours emi for 30 days", "term_months": 1}]) == "36 hours emi for 30 days"
