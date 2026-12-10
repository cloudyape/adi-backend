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

from app import tuning
from app.pipeline import custom
from app.config import get_settings
from app.pipeline.engines.base import EngineResult, EngineUnavailable
from app.pipeline.normalize import parse_date
from app.pipeline.preprocess import DocumentContext, image_to_png_bytes
from app.schemas import DocType, ExtractedDocument, LineItem, OptionItem, Party

log = logging.getLogger(__name__)

KINDS = ["quote", "sales_order", "invoice", "bill_of_sale", "sale_contract", "purchase_order", "finance",
         "credit_application", "warranty", "terms", "other"]
KIND_TO_TYPE = {"quote": DocType.QUOTATION, "sales_order": DocType.QUOTATION, "bill_of_sale": DocType.INVOICE,
                "sale_contract": DocType.INVOICE, "invoice": DocType.INVOICE, "purchase_order": DocType.PURCHASE_ORDER}


def _n(kind: str) -> dict:
    return {"type": [kind, "null"]}


def _obj(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


PARTY = _obj({"name": _n("string"), "address": _n("string"), "state": _n("string"), "phone": _n("string"),
              "email": _n("string"), "website": _n("string")})
DEDUCTION_KINDS = ["discount", "rebate", "cash_discount", "promo", "trade_in", "down_payment", "payoff", "other"]
DEDUCTION = _obj({"label": {"type": "string"}, "amount": {"type": "number"},
                  "kind": {"type": "string", "enum": DEDUCTION_KINDS}})
PRICE_CUTS = {"discount", "rebate", "cash_discount", "promo"}
OPTION = _obj({"code": _n("string"), "description": {"type": "string"}, "price": _n("number"),
              "stock_number": _n("string"), "serial_number": _n("string")})
MACHINE = _obj({
    "series": _n("string"), "model": _n("string"), "description": _n("string"), "quantity": _n("number"),
    "stock_number": _n("string"), "serial_number": _n("string"),
    "list_price": _n("number"), "base_price": _n("number"),
    "options": {"type": "array", "items": OPTION},
})
OFFER_KINDS = ["rebate", "cash_discount", "finance_rate", "payment_plan", "promo", "other"]
OFFER = _obj({"kind": {"type": "string", "enum": OFFER_KINDS}, "description": {"type": "string"},
              "percent": _n("number"), "amount": _n("number"), "term_months": _n("number"), "monthly_payment": _n("number")})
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
    "deductions": {"type": "array", "items": DEDUCTION},
    "tax_total": _n("number"),
    "fees_total": _n("number"),
    "trade_in": _n("number"),
    "down_payment": _n("number"),
    "salesperson": _n("string"),
    "trade_payoff": _n("number"),
    "amount_financed": _n("number"),
    "finance_apr": _n("number"),
    "finance_term_months": _n("number"),
    "monthly_payment": _n("number"),
    "offers": {"type": "array", "items": OFFER},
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
- dealer.address = the dealer's full street address from the letterhead or footer (street, city, state, ZIP) on one
  line; dealer.phone, dealer.email and dealer.website = the dealer's phone number, email and website (www..., .com)
  as printed, from the letterhead, footer or salesperson block. A salesperson's direct phone/email counts when no
  dealership one is printed. dealer.state = the two-letter state of that address. null when not printed.
- The party under "Bill To", "Billed To", "Sold To", "Invoice To", "Customer" or "Purchaser" is ALWAYS the customer,
  even when it is a dealership. dealer = the company that issued the document (letterhead/logo, "Remit To",
  "Make checks payable to"). E.g. a freight carrier's invoice billed to J & B Tractor: dealer = the carrier,
  customer = J & B Tractor, document_kind "other". The known-dealer list never moves a Bill To party into dealer.
- document_number = the document's own number exactly as printed (Quote #, Quote Number, Order #, Deal #,
  Invoice #, Reference Number), including prefixes such as Q-0525-DELAND-041998. Not a customer, stock or serial number.
- document_date = the quote/order date as YYYY-MM-DD (US dates are month/day/year): the date next to the quote
  number or labelled Date / Quote Date / Order Date. Not the expiry or valid-until date, not a print timestamp
  ("Printed", time of day), not a signature or delivery date, not a finance payment date.
- machines = the main units being sold (tractor, excavator, track loader, mower...). model = the model code
  (e.g. KX040-4R3A, SVL75-3HW, L3902DT). series = the family if printed. base_price = what the customer pays for
  the unit before options: when a line shows list/MSRP and a discounted price, list_price = list, base_price = discounted.
- stock_number = the dealer's stock / unit number for that machine (Stock #, Stock Number, Dealer Stock #, Unit #);
  serial_number = the machine's serial number (Serial #, Serial No., S/N, SN, PIN, VIN). Both exactly as printed, null when not printed.
- options = attachments/implements/options with their own line and price (customer price, not list). Include
  zero-priced lines ($0.00, "N/C", "included") with price 0: they are part of the quote. Do not repeat the machine
  itself as an option, and never put a discount, rebate, trade-in, tax or fee in options. An option printed with
  its own Stock # or Serial # (an attachment row in the stock / serial columns) keeps them in its stock_number /
  serial_number, read the same way as the machine's; its Model / Part # column (K7910A) is its code, and words in
  the serial column ("Hyd thumb") are its description.
- quantity = number of identical units on the line (default 1); base_price and option prices are per unit.
- Never return an empty machines list when the document lists priced items. When the items have no model codes
  (a handwritten list, parts, services, anything that is not a machine), return EACH priced line as its own
  machine: model null, description = the item as written, base_price = its price, no options. A freight or
  delivery bill lists the machine it hauls as its own machine (model, description, base_price null) and each
  charge as another machine (model null, "Freight Charges", base_price = the charge); never put the charge on the
  hauled machine.
- Capture EVERY line of the item table, top to bottom: the machine, then every attachment, implement, kit, bucket,
  fork, coupler, thumb, telematics, warranty, protection plan and $0 / "Included" line as options of the machine
  above them. A line whose code starts like the machine's model (e.g. "K7910A KX040 HYD THUMB KIT") is an
  option of that machine, not a second machine. A second machine is only a different whole unit with its own
  model (e.g. a second excavator or loader). Wrapped description text and serial numbers are not separate lines.
- deductions = EVERY reduction printed on the quote, each with a POSITIVE amount (they are subtracted, never added):
  discount / multi-unit / dealer discount -> "discount"; rebate, Kubota or manufacturer program -> "rebate";
  cash discount, cash rebate, cash incentive (a price reduction for paying cash) -> "cash_discount";
  promo or program codes (DSB-..., Q2 promo) -> "promo"; trade-in allowance -> "trade_in";
  cash down, down payment, deposit -> "down_payment" (a payment, not a price cut); loan payoff -> "payoff".
  Amounts printed as (1,000.00), -1,000.00 or $-1,000 are reductions. "Total Cash Price" is a TOTAL, not a deduction.
- customer.state = the two-letter state of the customer's address. customer.address = the customer's full
  address on one line; when both a Billing Address (Bill To) and a Shipping Address (Ship To) are printed, use
  the one printed first; customer.phone, customer.email and customer.website as printed for the customer (Cell,
  Home, Work phone; E-mail). Never copy the dealer's contact details into the customer, or the other way round.
- Features or attachments listed under a machine WITHOUT their own price, printed or handwritten (e.g. "Open station",
  "18\" bucket", "Hyd thumb", "Quick coupler", "4 way angle blade"), are options with price 0, one per item, in the
  order written. Keep the machine description to the machine itself. But a notes block above or beside the item
  table that describes the deal ("Price includes" / standard specs of the machine, "Standard Warranty", "Optional
  additional warranty", "Finance Options", "Discounts include", "Finance Price") is never options: options come
  only from the item table and from items written under the machine as add-ons.
- offers = every financing or incentive offer printed: rebates and incentives ("10% rebate", "$2,500 Kubota rebate"
  -> kind rebate, percent or amount), cash discounts, promotional / APR rates ("4.99% APR 84 Mths", "0% for 60 months"
  -> finance_rate with percent and term_months), payment plans and estimates ("60 payments of 2,109.26", a
  36/48/60-month payment table -> payment_plan, one per term, with term_months, monthly_payment and the rate if
  printed). description = the offer as printed. A rebate that is also subtracted on the quote stays in deductions too.
  Any line labelled Offer, Special, Promotion, Financing or EMI is an offer too, even when it reads oddly or is
  handwritten: keep it with description as printed and the kind that fits best ("other" when unsure).
  An optional extra the customer could add but that is not in the price ("Optional additional warranty - 3 years
  ($2,000)") is neither an offer nor an option: leave it out of both and mention it in notes.
- Reductions come in many notations: (1,000.00), -1,000.00, $-1,000, 1000.00- (trailing minus), <1000>, or a line
  with quantity -1 and a negative amount in a Disc/Rebate column. All of them are deductions.
- When the price columns are list/MSRP then customer/"our"/discounted price, the discount is ALREADY inside the
  customer price: base_price and option prices are the customer prices; still list the printed savings in
  deductions/discount_total, but never subtract it a second time from the subtotal or total you report.
- Cash vs finance: when the quote shows both a cash and a finance price/column/scenario, use the CASH figures.
  Insurance, finance doc fees and payment estimates that only appear in a separate finance block are not part of the
  total. But when insurance (e.g. "Kubota Property Insurance") is a line in the invoice/price summary and is added
  into the printed purchase price or amount due, it IS part of it: include it in fees_total.
- Lines printed "Included", "Inc.", "N/C" or "$ -" are options with price 0.
- Two printed totals for different tax treatments (standard rate vs "new construction tax cap"): use the tax-cap total.
- total includes sales tax AND fees (doc, title, UCC, setup, assembly, freight, tire/battery fees, doc stamp);
  fees_total = all those fees. Insurance or service contracts that are added into the printed total (e.g. in an
  invoice summary) count as fees too; insurance or payments shown only in a separate finance illustration do not.
- When no grand total is printed at all, set total = null (it is calculated from subtotal + tax + fees). subtotal
  must then be the printed pre-tax price, e.g. the Net Selling Price when only list price, discount and net selling
  price are shown.
- When the only printed total is after a trade-in, down payment or payoff, set total = null unless a pre-trade total
  (e.g. "Total Cash Price", "Total Price") is printed, and record the trade/down payment in deductions.
- A retail installment contract, bill of sale or purchase agreement in which a dealer sells equipment to a customer
  (often on Kubota Credit Corporation forms) IS a sale: document_kind "sale_contract". dealer = the Seller, customer =
  the Buyer, the machine and options from "Description of Property", total = Total Cash Price (cash price of the
  property plus taxes and fees, before down payment and financing); the payment schedule and amount financed go in
  offers (payment_plan), the cash down payment in deductions. Kubota Credit Corporation is never the dealer.
- OCR may print thousands with a dot ("$ 110.000.00" = 110,000.00): read amounts in context and from the image.
- Pages that are Kubota-to-dealer invoices, dealer cost/margin worksheets, target-fund requests or finance portal
  screens are not customer quotes: document_kind "other".
- total = the final amount the customer pays including tax and fees, before trade-in payoff or financing
  (Total Amount Due, Grand Total, Total Cash Price, Balance Due, Total Delivered Price). total_label = its label as printed.
- subtotal = pre-tax equipment price after discounts (machine + options - discounts) and BEFORE any trade-in,
  down payment or payoff (e.g. Selling Price Net, not "Purchase before fees" after the trade). tax_total = sales tax,
  fees_total = every amount added between that price and the printed total: doc/title/UCC/setup/assembly/freight/
  processing fees, doc stamp, tire/battery fees, and insurance or service plans added into the total, discount_total = the sum of the discount, rebate,
  cash_discount and promo deductions (positive), trade_in = trade allowance (positive): only when printed.
- down_payment = cash the customer pays up front (Down Payment, Cash Down, Deposit, Customer Cash), positive, only
  when an amount is printed; also list it in deductions (kind down_payment). It never lowers subtotal or total.
- salesperson = the dealership employee who prepared or sold the quote (a person's name, not the dealership).
- trade_payoff = loan / lien payoff owed on the trade-in (positive), separate from trade_in (the trade value).
- amount_financed, finance_apr (percent), finance_term_months and monthly_payment = the financing shown, only when
  printed (0 for a 0% offer).
- Never invent values. Use null when a value is missing or unreadable. Numbers are plain numbers (99623.0).
- document_kind: quote, sales_order, invoice, bill_of_sale, sale_contract, purchase_order, finance (a finance
  calculator or credit document with no equipment sale on it),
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


def _same_quote_on_every_page(number: str | None, ctx: DocumentContext) -> bool:
    """Every page prints the quote's own number (finance table, signature page, spec sheet of quote 128625):
    the pages are one quote, whatever the model said about other documents."""
    key = re.sub(r"[^A-Za-z0-9]", "", number or "").upper()
    if len(key) < 4 or len(ctx.pages) < 2:
        return False
    return all(key in re.sub(r"[^A-Za-z0-9]", "", p.text or "").upper() for p in ctx.pages)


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
PARTY_LABEL = re.compile(r"^\s*(?:dealer(?:ship)?|vendor|seller|customer|buyer|purchaser|bill(?:ed)?\s+to|sold\s+to|"
                         r"ship\s+to)(?:\s+name)?\s*(?::|-|\n)\s*", re.I)


def _clean(s: str | None) -> str | None:
    s = (s or "").strip()
    return s or None


def _name(s: str | None) -> str | None:
    """A party name without the label printed above it ("Dealer\nHalwai LLC" -> "Halwai LLC"), on one line."""
    s = PARTY_LABEL.sub("", (s or "").strip(), count=1)
    return _clean(re.sub(r"\s*\n\s*", " ", s))


def _party(p: dict) -> Party:
    state = _clean(p.get("state"))
    return Party(name=_name(p.get("name")), address=_clean(p.get("address")), phone=_clean(p.get("phone")),
                 email=_clean(p.get("email")), website=_clean(p.get("website")),
                 state=state.upper() if state and len(state) == 2 else None)


def _offers(raw: list | None) -> list[dict]:
    out = []
    for o in raw or []:
        desc = _clean(o.get("description"))
        if not desc and o.get("percent") is None and o.get("amount") is None and o.get("monthly_payment") is None:
            continue
        out.append({"kind": o.get("kind") or "other", "description": desc,
                    **{k: o.get(k) for k in ("percent", "amount", "term_months", "monthly_payment") if o.get(k) is not None}})
    return out


NO_ID = re.compile(r"^(?:nsn|n/?a|none|no\s+serial|tbd|-+)$", re.I)


def _ident(v: object) -> str | None:
    """A stock or serial number: "N" (the New/Used column) and "NSN" (no serial number) are not one."""
    v = _clean(v)
    return v if v and re.search(r"\d", v) and not NO_ID.match(v) else None


def to_document(data: dict) -> ExtractedDocument:
    kind = data.get("document_kind") or "other"
    lines = []
    for m in data.get("machines") or []:
        opts = [OptionItem(name=" ".join(x for x in (_clean(o.get("code")), _clean(o.get("description"))) if x) or "option",
                           price=o.get("price"), stock_number=_ident(o.get("stock_number")),
                           serial_number=_ident(o.get("serial_number"))) for o in m.get("options") or []]
        base = m.get("base_price")
        qty = m.get("quantity") or 1
        unit = None if base is None else round(base + sum(o.price or 0 for o in opts), 2)
        lines.append(LineItem(
            description=_clean(m.get("description")) or _clean(m.get("model")), series=_clean(m.get("series")),
            model=_clean(m.get("model")), stock_number=_ident(m.get("stock_number")),
            serial_number=_ident(m.get("serial_number")), options=opts, base_price=base, msrp=m.get("list_price"), quantity=qty,
            unit_price=unit, amount=None if unit is None else round(unit * qty, 2),
            custom_fields=custom.coerce_all(m.get("custom_fields"), "line")))
    d = data.get("dealer") or {}
    c = data.get("customer") or {}
    deductions = [{"label": _clean(x.get("label")) or x.get("kind"), "amount": abs(float(x.get("amount") or 0)),
                   "kind": x.get("kind")} for x in data.get("deductions") or [] if x.get("amount")]
    cuts = round(sum(x["amount"] for x in deductions if x["kind"] in PRICE_CUTS), 2) or None
    trade = round(sum(x["amount"] for x in deductions if x["kind"] == "trade_in"), 2) or None
    down = round(sum(x["amount"] for x in deductions if x["kind"] == "down_payment"), 2) or None
    discount = data.get("discount_total")
    discount = abs(discount) if discount else cuts
    doc = ExtractedDocument(
        document_type=KIND_TO_TYPE.get(kind, DocType.OTHER),
        document_number=_clean(data.get("document_number")),
        document_date=parse_date(data.get("document_date"), dayfirst=False),
        valid_until=parse_date(data.get("valid_until"), dayfirst=False),
        currency=_clean(data.get("currency")) or "USD",
        vendor=_party(d),
        buyer=_party(c),
        line_items=lines, deductions=deductions,
        subtotal=data.get("subtotal"), discount_total=discount, tax_total=data.get("tax_total"),
        other_charges=data.get("fees_total"), trade_in=abs(data["trade_in"]) if data.get("trade_in") else trade,
        down_payment=abs(data["down_payment"]) if data.get("down_payment") else down,
        total=data.get("total"), offers=_offers(data.get("offers")),
        notes=_clean(data.get("notes")),
        custom_fields=custom.coerce_all(data.get("custom_fields"), "quote"),
        document_kind=kind,
        salesperson=_clean(data.get("salesperson")),
        trade_payoff=abs(data["trade_payoff"]) if data.get("trade_payoff") else None,
        amount_financed=data.get("amount_financed"), finance_apr=data.get("finance_apr"),
        finance_term_months=data.get("finance_term_months"), monthly_payment=data.get("monthly_payment"),
    )
    from app.pipeline.field_rules import EXTENSION_ATTR

    for f in tuning.extended_fields():  # fields the AI reads only because someone wrote a rule for them
        attr, v = EXTENSION_ATTR[f.key], data.get(f.key)
        if v is None:
            continue
        setattr(doc, attr, parse_date(v, dayfirst=False) if f.ai == "date" else _clean(v) if f.ai == "string" else v)
    return doc


def build_schema() -> dict:
    """The answer format: the fixed schema plus custom fields and fields switched on by a rule in the settings."""
    extra = {f.key: _n("string" if f.ai == "date" else f.ai) for f in tuning.extended_fields()}
    quote_custom = {c["key"]: _n(custom.JSON_TYPE[c["type"]]) for c in tuning.custom_fields("quote")}
    line_custom = {c["key"]: _n(custom.JSON_TYPE[c["type"]]) for c in tuning.custom_fields("line")}
    if not (extra or quote_custom or line_custom):
        return SCHEMA
    props = dict(SCHEMA["properties"]) | extra
    if quote_custom:
        props["custom_fields"] = _obj(quote_custom)
    if line_custom:
        props["machines"] = {"type": "array", "items": _obj(MACHINE["properties"] | {"custom_fields": _obj(line_custom)})}
    return _obj(props)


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
        # Any scanned or photographed page: OCR loses handwriting, column alignment and struck-out lines,
        # so the model always sees the page itself (up to ADI_AOAI_MAX_IMAGES pages).
        return f["text_layer_pages"] < f["page_count"]

    def extract(self, ctx: DocumentContext, doc_type_hint: DocType | None = None) -> EngineResult:
        s = get_settings()
        client = AzureOpenAIClient(self.transport)
        text = self._source_text(ctx)
        text_part = text[: s.aoai_max_text_chars] or "(no text could be read; use the images)"
        known = [d.name for d in ctx.cache.get("dealers") or []][:300]
        dealers_hint = ("\n\nKnown dealers. Always return the issuing dealer's name from the letterhead (a dealer printed under Bill To is the customer). Only when it is "
                        "clearly one of these dealers (same company, possibly misspelled or abbreviated), use the name "
                        "exactly as listed here. A dealer that is not on this list is still returned, as printed:\n"
                        + "\n".join(f"- {n}" for n in known)) if known else ""
        content: list[dict] = [{"type": "text", "text": f"File: {ctx.filename}{dealers_hint}\n\nOCR text:\n{text_part}"}]
        images = 0
        if self._needs_images(ctx, text):
            for img in ctx.page_images(s.aoai_max_images):
                b64 = base64.b64encode(image_to_png_bytes(img, max_side=1600)).decode()
                content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "high"}})
                images += 1
        reply = client.complete([{"role": "system", "content": tuning.prompt()}, {"role": "user", "content": content}],
                                build_schema(), s.aoai_max_output_tokens)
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
        if data.get("other_documents") and not _same_quote_on_every_page(doc.document_number, ctx):
            er.issues.append(("document", "several_documents",
                              "these pages seem to hold more than one document: check how the PDF was split", "error"))
        if data.get("document_kind") in ("finance", "credit_application", "warranty", "terms", "other"):
            er.issues.append(("document_type", "not_a_quote", f"looks like a {data['document_kind'].replace('_', ' ')}, not a quote", "critical"))
        er.extra = {"document_kind": data.get("document_kind"), "images_sent": images, "total_label": data.get("total_label")}
        return er
