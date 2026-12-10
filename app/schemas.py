"""The standardized financial-document schema every engine must produce."""
from __future__ import annotations

from enum import StrEnum

from typing import Any

from pydantic import BaseModel, Field


class DocType(StrEnum):
    INVOICE = "invoice"
    QUOTATION = "quotation"
    PROFORMA = "proforma_invoice"
    CREDIT_NOTE = "credit_note"
    PURCHASE_ORDER = "purchase_order"
    OTHER = "other"


FINANCIAL_TYPES = {DocType.INVOICE, DocType.QUOTATION, DocType.PROFORMA, DocType.CREDIT_NOTE, DocType.PURCHASE_ORDER}


class Complexity(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    DIFFICULT = "difficult"


class DocStatus(StrEnum):
    RECEIVED = "received"
    IGNORED = "ignored"  # identified as non-financial
    PROCESSING = "processing"
    EXTRACTED = "extracted"  # auto-accepted after validation
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    FAILED = "failed"
    DUPLICATE = "duplicate"  # same quote as an earlier document (shown with a reason, kept for review)
    SPLIT = "split"  # a merged PDF: its quotes are child documents
    UNDER_REVIEW = "under_review"  # a dealer sent the quote to the admins
    CORRECTIONS_REQUESTED = "corrections_requested"  # an admin sent it back to the dealer to fix


class Party(BaseModel):
    name: str | None = None
    address: str | None = None
    email: str | None = None
    phone: str | None = None
    state: str | None = Field(None, description="Two-letter US state of the address")
    website: str | None = None


class OptionItem(BaseModel):
    """An add-on / optional equipment on a quoted unit."""

    name: str
    price: float | None = Field(None, description="Option price, if printed")
    stock_number: str | None = Field(None, description="Dealer stock number printed on the option's own line")
    serial_number: str | None = Field(None, description="Serial number printed on the option's own line")


class LineItem(BaseModel):
    description: str | None = None
    series: str | None = Field(None, description="Product line / family, e.g. '5E Series'")
    model: str | None = Field(None, description="Specific model or variant, e.g. '5050E 4WD'")
    stock_number: str | None = Field(None, description="Dealer stock / unit number")
    serial_number: str | None = Field(None, description="Machine serial number / PIN / VIN")
    options: list[OptionItem] = Field(default_factory=list, description="Add-ons chosen on top of the base model")
    base_price: float | None = Field(None, description="Price of the model alone, before options, discounts and tax")
    msrp: float | None = Field(None, description="Manufacturer's suggested retail / list price, if printed")
    margin_amount: float | None = Field(None, description="Margin By: dealer margin as an amount")
    margin_percent: float | None = Field(None, description="Margin By %: dealer margin as a percentage")
    quantity: float | None = None
    unit: str | None = None
    unit_price: float | None = None
    discount: float | None = Field(None, description="Discount amount for this line, in currency")
    tax_rate: float | None = Field(None, description="Sales tax rate in percent, e.g. 7.5")
    amount: float | None = Field(None, description="Line amount as printed, before tax")
    custom_fields: dict[str, Any] = Field(default_factory=dict, description="Values of custom line fields (settings page)")


class ExtractedDocument(BaseModel):
    document_type: DocType = DocType.OTHER
    document_number: str | None = Field(None, description="Invoice / quotation number")
    document_date: str | None = Field(None, description="ISO date YYYY-MM-DD")
    due_date: str | None = Field(None, description="ISO date YYYY-MM-DD")
    valid_until: str | None = Field(None, description="Quotation validity date, ISO YYYY-MM-DD")
    po_number: str | None = None
    currency: str | None = Field(None, description="ISO 4217 code, e.g. USD")
    vendor: Party = Field(default_factory=Party)
    buyer: Party = Field(default_factory=Party)
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: float | None = Field(None, description="Sum of line amounts before tax")
    discount_total: float | None = None
    tax_total: float | None = Field(None, description="Total tax amount")
    shipping: float | None = None
    other_charges: float | None = Field(None, description="Doc, title, UCC, processing, setup and similar fees")
    trade_in: float | None = Field(None, description="Trade-in allowance credited against the sale (positive number)")
    down_payment: float | None = Field(None, description="Cash down payment paid by the customer (positive number)")
    deductions: list[dict] = Field(default_factory=list, description="Every reduction printed: {label, amount (positive), kind}")
    offers: list[dict] = Field(default_factory=list, description="Financing and incentive offers printed on the quote: "
                               "{kind, description, percent, amount, term_months, monthly_payment}")
    has_options_section: bool = Field(False, description="The quote has its own Options heading / section")
    round_off: float | None = None
    total: float | None = Field(None, description="Grand total payable")
    payment_terms: str | None = None
    margin_amount: float | None = Field(None, description="Margin By: total dealer margin on the quote")
    margin_percent: float | None = Field(None, description="Margin By %: total margin as a percentage")
    notes: str | None = Field(None, description="Comment / Notes: remarks, conditions, special terms")
    margin_source: str | None = Field(None, description="Where the margin came from, e.g. the price file used")
    custom_fields: dict[str, Any] = Field(default_factory=dict, description="Values of custom fields (settings page)")
    # The client's pricing view (app/pipeline/pricing.py): filled from the document text after extraction
    client_document_type: str | None = Field(None, description="Quote, Bill of sale, Sales order or Other (...)")
    document_kind: str | None = Field(None, description="The AI's reading of the document's kind (quote, sales_order, ...)")
    discounts: list[dict] | None = Field(None, description="Each discount: {label, amount, funding, type, program, nsp}")
    fees: list[dict] | None = Field(None, description="Each fee or tax: {label, amount, category, declined, nsp, otd}")
    trade_payoff: float | None = Field(None, description="Lien payoff on the trade, separate from the trade value")
    salesperson: str | None = Field(None, description="Dealer salesperson who prepared the quote")
    amount_financed: float | None = Field(None, description="Amount financed, when the quote shows financing")
    finance_apr: float | None = Field(None, description="Finance rate in percent")
    finance_term_months: float | None = Field(None, description="Finance term in months")
    monthly_payment: float | None = Field(None, description="Monthly payment, when the quote shows financing")
    trade_description: str | None = Field(None, description="Trade-in make / model as printed")
    payment_type: str | None = Field(None, description="Cash or Finance: which scenario the price reflects")
    finance_program_code: str | None = Field(None, description="Kubota Credit program code, e.g. RFB-2026-C04-R4")
    program_numbers: list[str] = Field(default_factory=list, description="Kubota program / bulletin numbers printed")
    competitor: str | None = Field(None, description="Competing brand / model mentioned on the quote")
    dealer_id: str | None = Field(None, description="Kubota dealer entity number, when entered on the quote")
    won_lost: str | None = Field(None, description="Won or Lost, when known")
    net_selling_price: float | None = Field(None, description="Net Selling Price entered by a reviewer (else calculated)")
    nsp_with_dealer_fees: float | None = Field(None, description="NSP incl. dealer fees entered by a reviewer (else calculated)")
    out_the_door_price: float | None = Field(None, description="Out-the-door price entered by a reviewer (else calculated)")
