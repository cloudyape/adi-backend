"""Azure OpenAI extraction: an LLM reads the quote's OCR text (and page images for scans) and fills the schema.

Rules and Azure's invoice model only know the layouts and labels they were built for. Dealers word
things differently ("Total Cash Price", "Unit Customer Discount Price", "Deal #", "Bill of Sale"), so
this engine handles the long tail. It is not trusted blindly:

* Structured outputs (strict JSON schema) - the reply always parses into the schema.
* Grounding - the total, base price and quote number must appear in the source text. Values the
  model can't point to in the text lower the score and add a review reason, so a hallucinated
  number never auto-accepts.
* Independent validation still decides acceptance (arithmetic, completeness), as for every engine.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time

import httpx

from app.config import get_settings
from app.pipeline.engines.base import EngineResult, EngineUnavailable
from app.pipeline.normalize import parse_date
from app.pipeline.preprocess import DocumentContext, image_to_png_bytes
from app.schemas import DocType, ExtractedDocument, LineItem, OptionItem, Party

log = logging.getLogger(__name__)

KINDS = ["quote", "sales_order", "invoice", "bill_of_sale", "purchase_order", "finance", "credit_application",
         "warranty", "terms", "other"]
KIND_TO_TYPE = {"quote": DocType.QUOTATION, "sales_order": DocType.QUOTATION, "bill_of_sale": DocType.INVOICE,
                "invoice": DocType.INVOICE, "purchase_order": DocType.PURCHASE_ORDER}


def _n(kind: str) -> dict:
    return {"type": [kind, "null"]}


def _obj(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


PARTY = _obj({"name": _n("string"), "address": _n("string"), "phone": _n("string"), "email": _n("string")})
OPTION = _obj({"code": _n("string"), "description": {"type": "string"}, "price": _n("number")})
MACHINE = _obj({
    "series": _n("string"), "model": _n("string"), "description": _n("string"), "quantity": _n("number"),
    "list_price": _n("number"), "base_price": _n("number"),
    "options": {"type": "array", "items": OPTION},
})
SCHEMA = _obj({
    "document_kind": {"type": "string", "enum": KINDS},
    "dealer": PARTY,
    "customer": PARTY,
    "document_number": _n("string"),
    "document_date": _n("string"),
    "valid_until": _n("string"),
    "currency": _n("string"),
    "machines": {"type": "array", "items": MACHINE},
    "subtotal": _n("number"),
    "discount_total": _n("number"),
    "tax_total": _n("number"),
    "fees_total": _n("number"),
    "trade_in": _n("number"),
    "total": _n("number"),
    "total_label": _n("string"),
    "notes": _n("string"),
    "other_documents": {"type": "boolean"},
    "confidence": {"type": "number"},
    "problems": {"type": "array", "items": {"type": "string"}},
})

SYSTEM = """You extract data from US farm and construction equipment dealer documents (mostly Kubota dealers).
The text comes from OCR and can be noisy: words glued together (TOTALAMOUNTDUE), digits misread, columns
interleaved. Page images may be attached for scans and handwriting; when text and image disagree, trust the image.

Return JSON matching the schema. Rules:
- dealer = the selling dealership from the letterhead (not Kubota, not the customer, not a finance company).
- document_number = the document's own number exactly as printed (Quote #, Quote Number, Order #, Deal #,
  Invoice #, Reference Number), including prefixes such as Q-0525-DELAND-041998. Not a customer, stock or serial number.
- document_date = the quote/order date as YYYY-MM-DD (US dates are month/day/year). Not the expiry date.
- machines = the main units being sold (tractor, excavator, track loader, mower...). model = the model code
  (e.g. KX040-4R3A, SVL75-3HW, L3902DT). series = the family if printed. base_price = what the customer pays for
  the unit before options: when a line shows list/MSRP and a discounted price, list_price = list, base_price = discounted.
- options = attachments/implements/options with their own line and price (customer price, not list). Include
  zero-priced lines with price 0. Do not repeat the machine itself as an option.
- total = the final amount the customer pays including tax and fees, before trade-in payoff or financing
  (Total Amount Due, Grand Total, Total Cash Price, Balance Due, Total Delivered Price). total_label = its label as printed.
- subtotal, tax_total, fees_total (doc/title/setup/freight/processing fees), discount_total (multi-unit or other
  discounts as a positive number), trade_in (trade allowance as a positive number): only when printed.
- Never invent values. Use null when a value is missing or unreadable. Numbers are plain numbers (99623.0).
- document_kind: quote, sales_order, invoice, bill_of_sale, purchase_order, finance (finance calculator/contract),
  credit_application, warranty, terms (terms & conditions), other.
- other_documents = true when these pages hold more than one separate document: another quote/invoice/order for a
  different customer, machine or date, or an unrelated form (finance contract, credit application, freight invoice).
  Extract only the FIRST document then. Terms & conditions, spec sheets, trade-in sheets, finance calculators and
  page 2+ of the same quote are part of the document, not other documents.
- confidence = your honest 0-1 confidence that dealer, number, date, model, base price, options and total are all correct.
- problems = short notes on anything uncertain (handwriting, two candidate totals, totals that do not add up)."""


class _Limiter:
    """Shared token-bucket-ish pacing for Azure OpenAI requests across worker threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self, per_minute: int) -> None:
        if per_minute <= 0:
            return
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next)
            self._next = at + 60.0 / per_minute
        if at > now:
            time.sleep(at - now)

    def back_off(self, seconds: float) -> None:
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


LIMITER = _Limiter()
RETRY_STATUS = {408, 429, 500, 502, 503, 504}


class AzureOpenAIClient:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        s = get_settings()
        if not (s.aoai_endpoint and s.aoai_key and s.aoai_deployment):
            raise EngineUnavailable("set ADI_AOAI_ENDPOINT, ADI_AOAI_KEY and ADI_AOAI_DEPLOYMENT")
        # Accept the endpoint as the portal shows it: https://x.openai.azure.com/, https://x.services.ai.azure.com/,
        # or Foundry's https://x.services.ai.azure.com/openai/v1
        base = re.sub(r"/openai(?:/v1)?/?$", "", s.aoai_endpoint.strip().rstrip("/"))
        self.url = f"{base}/openai/deployments/{s.aoai_deployment.strip()}/chat/completions"
        self.params = {"api-version": s.aoai_api_version}
        self.headers = {"api-key": s.aoai_key}
        self.retries = s.aoai_max_retries
        self.per_minute = s.aoai_requests_per_minute
        self._transport = transport

    def complete(self, messages: list[dict], schema: dict, max_tokens: int) -> dict:
        body = {
            "messages": messages, "temperature": 0, "max_tokens": max_tokens,
            "response_format": {"type": "json_schema", "json_schema": {"name": "dealer_document", "strict": True, "schema": schema}},
        }
        delay = 2.0
        with httpx.Client(timeout=httpx.Timeout(180, connect=20), transport=self._transport) as http:
            for attempt in range(self.retries + 1):
                LIMITER.wait(self.per_minute if self._transport is None else 0)
                try:
                    resp = http.post(self.url, params=self.params, headers=self.headers, json=body)
                except httpx.TransportError as exc:
                    if attempt == self.retries:
                        raise RuntimeError(f"Azure OpenAI connection failed after {attempt + 1} tries: {exc}") from exc
                    wait = delay
                else:
                    if resp.status_code not in RETRY_STATUS:
                        if resp.status_code >= 400:
                            raise RuntimeError(f"Azure OpenAI HTTP {resp.status_code}: {resp.text[:300]}")
                        return resp.json()
                    if attempt == self.retries:
                        raise RuntimeError(f"Azure OpenAI HTTP {resp.status_code} after {attempt + 1} tries")
                    try:
                        wait = max(float(resp.headers.get("retry-after", delay)), 1.0)
                    except ValueError:
                        wait = delay
                    if resp.status_code == 429:
                        LIMITER.back_off(wait)
                log.warning("Azure OpenAI retry %s in %.0fs", attempt + 1, wait)
                if self._transport is None:
                    time.sleep(wait)
                delay = min(delay * 2, 60)
        raise AssertionError("unreachable")


# ---------- grounding ----------
def _digits(s: str) -> str:
    return re.sub(r"[^0-9]", "", s)


def amount_in_text(value: float | None, text: str) -> bool:
    """Is this amount printed in the text? Matches 99623, 99,623, 99,623.00, $99 623.00 (OCR spacing)."""
    if value is None:
        return True
    cents = f"{abs(value):.2f}"
    whole, frac = cents.split(".")
    squashed = re.sub(r"[\s,$]", "", text)
    candidates = {whole + "." + frac, whole + frac} if frac != "00" else {whole + ".00", whole + "00", whole}
    if any(c in squashed for c in candidates if len(c) >= 3):
        return True
    return frac == "00" and len(whole) >= 3 and re.search(rf"(?<!\d){whole}(?!\d)", squashed) is not None


def number_in_text(number: str | None, text: str) -> bool:
    if not number:
        return True
    key = re.sub(r"[^A-Z0-9]", "", number.upper())
    hay = re.sub(r"[^A-Z0-9]", "", text.upper())
    if key in hay:
        return True
    digits = _digits(number)
    return len(digits) >= 4 and digits in _digits(text)


# ---------- mapping ----------
def _clean(s: str | None) -> str | None:
    s = (s or "").strip()
    return s or None


def to_document(data: dict) -> ExtractedDocument:
    kind = data.get("document_kind") or "other"
    lines = []
    for m in data.get("machines") or []:
        opts = [OptionItem(name=" ".join(x for x in (_clean(o.get("code")), _clean(o.get("description"))) if x) or "option",
                           price=o.get("price")) for o in m.get("options") or []]
        base = m.get("base_price")
        qty = m.get("quantity") or 1
        unit = None if base is None else round(base + sum(o.price or 0 for o in opts), 2)
        lines.append(LineItem(
            description=_clean(m.get("description")) or _clean(m.get("model")), series=_clean(m.get("series")),
            model=_clean(m.get("model")), options=opts, base_price=base, msrp=m.get("list_price"), quantity=qty,
            unit_price=unit, amount=None if unit is None else round(unit * qty, 2)))
    d = data.get("dealer") or {}
    c = data.get("customer") or {}
    return ExtractedDocument(
        document_type=KIND_TO_TYPE.get(kind, DocType.OTHER),
        document_number=_clean(data.get("document_number")),
        document_date=parse_date(data.get("document_date"), dayfirst=False),
        valid_until=parse_date(data.get("valid_until"), dayfirst=False),
        currency=_clean(data.get("currency")) or "USD",
        vendor=Party(name=_clean(d.get("name")), address=_clean(d.get("address")), phone=_clean(d.get("phone")), email=_clean(d.get("email"))),
        buyer=Party(name=_clean(c.get("name")), address=_clean(c.get("address")), phone=_clean(c.get("phone")), email=_clean(c.get("email"))),
        line_items=lines,
        subtotal=data.get("subtotal"), discount_total=data.get("discount_total"), tax_total=data.get("tax_total"),
        other_charges=data.get("fees_total"), trade_in=data.get("trade_in"), total=data.get("total"),
        notes=_clean(data.get("notes")),
    )


def grounding_problems(doc: ExtractedDocument, text: str) -> list[str]:
    out = []
    if not amount_in_text(doc.total, text):
        out.append(f"total {doc.total:,.2f} is not printed in the document text")
    for li in doc.line_items:
        if not amount_in_text(li.base_price, text):
            out.append(f"base price {li.base_price:,.2f} for {li.model or 'the machine'} is not printed in the document text")
    if not number_in_text(doc.document_number, text):
        out.append(f"quote number '{doc.document_number}' is not printed in the document text")
    return out


class AzureOpenAIEngine:
    """Tier 4: LLM extraction over the best text we have (Azure OCR if it ran, else local), plus images for scans."""

    name = "azure_openai"
    tier = 4

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.transport = transport

    def available(self) -> bool:
        s = get_settings()
        return bool(s.aoai_endpoint and s.aoai_key and s.aoai_deployment)

    def _source_text(self, ctx: DocumentContext) -> str:
        azure = ctx.cache.get("azure_text")
        return azure if azure and len(azure.strip()) > len(ctx.text.strip()) * 0.5 else ctx.text

    def _needs_images(self, ctx: DocumentContext, text: str) -> bool:
        s = get_settings()
        if not s.aoai_send_images or not (ctx.is_pdf or ctx.is_image):
            return False
        if ctx.is_image or not text.strip():
            return True
        f = ctx.features()
        scanned = f["text_layer_pages"] < f["page_count"]
        weak = (f["mean_ocr_confidence"] or 100) < 80 or f["garbled_ratio"] > 0.15
        return scanned and (weak or not ctx.cache.get("azure_text"))

    def extract(self, ctx: DocumentContext, doc_type_hint: DocType | None = None) -> EngineResult:
        s = get_settings()
        client = AzureOpenAIClient(self.transport)
        text = self._source_text(ctx)
        text_part = text[: s.aoai_max_text_chars] or "(no text could be read; use the images)"
        content: list[dict] = [{"type": "text", "text": f"File: {ctx.filename}\n\nOCR text:\n{text_part}"}]
        images = 0
        if self._needs_images(ctx, text):
            for img in ctx.page_images(s.aoai_max_images):
                b64 = base64.b64encode(image_to_png_bytes(img, max_side=1600)).decode()
                content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "high"}})
                images += 1
        reply = client.complete([{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}],
                                SCHEMA, s.aoai_max_output_tokens)
        choice = (reply.get("choices") or [{}])[0]
        if choice.get("finish_reason") == "length":
            raise RuntimeError("Azure OpenAI reply was cut off (raise ADI_AOAI_MAX_OUTPUT_TOKENS)")
        msg = choice.get("message") or {}
        if msg.get("refusal"):
            raise RuntimeError(f"Azure OpenAI refused: {msg['refusal']}")
        data = json.loads(msg.get("content") or "{}")
        doc = to_document(data)

        usage = reply.get("usage") or {}
        tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        cost = tin / 1e6 * s.aoai_input_cost_per_mtok + tout / 1e6 * s.aoai_output_cost_per_mtok
        problems = list(data.get("problems") or [])
        # With images the model may legitimately read what OCR missed, so grounding is only enforced on text.
        ungrounded = [] if images else grounding_problems(doc, text)
        confidence = float(data.get("confidence") or 0.5)
        if ungrounded:
            confidence = min(confidence, 0.3)
        er = EngineResult(document=doc, engine_confidence=max(0.0, min(confidence, 1.0)), cost_usd=round(cost, 6),
                          input_tokens=tin, output_tokens=tout, model=s.aoai_deployment,
                          warnings=[f"model: {p}" for p in problems] + [f"not grounded: {p}" for p in ungrounded])
        er.issues = [("total" if "total" in p else "line_items" if "base price" in p else "document_number",
                      "not_grounded", p, "error") for p in ungrounded]
        if data.get("other_documents"):
            er.issues.append(("document", "several_documents",
                              "these pages seem to hold more than one document: check how the PDF was split", "error"))
        if data.get("document_kind") in ("finance", "credit_application", "warranty", "terms", "other"):
            er.issues.append(("document_type", "not_a_quote", f"looks like a {data['document_kind'].replace('_', ' ')}, not a quote", "critical"))
        er.extra = {"document_kind": data.get("document_kind"), "images_sent": images, "total_label": data.get("total_label")}
        return er
