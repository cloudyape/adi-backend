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
