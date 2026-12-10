"""The fields on the review form and the rules behind each one, for the settings page.

Each field can have:
- an AI rule: its part of the prompt sent to Azure OpenAI (the prompt in llm.py, split rule by rule);
- label patterns: how the rules engine finds the field's label on the page (registered next to the code that uses them);
- column headings: the words that identify its column in a table;
- label words told to the AI (for fields the rules engine has no labels for).
"""
from __future__ import annotations

from app import tuning
from app.pipeline.engines.llm import SYSTEM

# Which field each rule of the prompt (in order) is about. "general" = applies to the whole document.
PROMPT_OWNERS = [
    "vendor_name", "vendor_address", "customer", "document_number", "document_date", "item_code", "stock_serial", "options", "quantity",
    "description", "line_items", "discount_total", "customer", "options", "offers", "discount_total", "price", "total",
    "price", "total", "fees", "total", "trade_in", "document_type", "general", "document_type", "total", "subtotal",
    "down_payment", "salesperson", "trade_payoff", "finance_terms",
    "general", "document_type", "general", "general", "general",
]
tuning.register_prompt(SYSTEM, PROMPT_OWNERS)
tuning.register_text("llm_prompt", "General AI instructions",
                     "The start of the prompt and the rules that apply to the whole document. Each field's own rules are "
                     "below with the field. The answer format (JSON schema) is fixed in code.", tuning._default_general())

F = tuning.register_field
# ---- quote header ----
F("document_type", "Type", "Quote header", "Quote, sales order, invoice, contract... Decides whether it's a customer quote at all.")
F("document_number", "Document number", "Quote header", patterns=["quote_number_label"])
F("document_date", "Date", "Quote header", patterns=["date_label"])
F("due_date", "Due date", "Quote header", patterns=["due_date_label"], ai="date")
F("valid_until", "Valid until", "Quote header", patterns=["valid_until_label"])
F("po_number", "PO number", "Quote header", patterns=["po_label"], ai="string")
# ---- parties ----
F("vendor_name", "Dealer name", "Dealer", "Known dealers (Price files → dealers) also fix logos and misspellings.")
F("vendor_address", "Dealer address", "Dealer", "Address, phone, email and website of the dealer.")
F("customer", "Customer", "Customer", "Name, address, state, phone, email and website of the customer.", patterns=["customer_label", "customer_line"])
# ---- quote lines ----
F("line_items", "Whole item table", "Quote lines", "How to read the table of machines and options as a whole.")
F("item_code", "Item code / model", "Quote lines", columns=["model", "series"])
F("description", "Description", "Quote lines", columns=["description"])
F("quantity", "Quantity", "Quote lines", columns=["quantity"])
F("price", "Price", "Quote lines", "Machine base price and option prices.", columns=["unit_price", "base_price", "amount"])
F("stock_serial", "Stock # and Serial #", "Quote lines", patterns=["stock_label", "serial_label"])
F("options", "Options", "Quote lines", "Attachments and options under a machine.", patterns=["options_heading"], columns=["options"])
# ---- financing ----
F("offers", "Financing & offers", "Financing & offers",
  "Every offer field: kind, description, rate %, months, per month and amount.")
# ---- totals ----
F("subtotal", "Subtotal", "Totals", patterns=["subtotal_label"])
F("discount_total", "Discount", "Totals", "Discounts, rebates, promos and cash discounts.", patterns=["discount", "discount_label"])
F("tax_total", "Tax total", "Totals", patterns=["tax_label"])
F("shipping", "Shipping", "Totals", patterns=["shipping_label"], ai="number",
  help="US quotes count freight and delivery as fees. Write a rule to make the AI report shipping on its own.")
F("fees", "Fees", "Totals", "Doc, title, UCC, setup, freight and similar fees.", patterns=["fee"])
F("trade_in", "Trade-in", "Totals", patterns=["trade_in"])
F("down_payment", "Down payment", "Totals", "Cash paid up front by the customer. Doesn't change the total.",
  labels=["Down Payment", "Cash Down", "Deposit", "Customer Cash", "Amount Down"])
F("round_off", "Round off", "Totals", patterns=["round_off_label"], ai="number")
F("total", "Grand total", "Totals", patterns=["total_label", "totals_label"])
# ---- margin ----
F("margin_amount", "Margin By", "Margin", columns=["margin_amount"], ai="number",
  help="Calculated from the active price file unless the quote prints a margin.")
F("margin_percent", "Margin By %", "Margin", columns=["margin_percent"], ai="number",
  help="Calculated from the active price file unless the quote prints a margin.")
# ---- other ----
F("payment_terms", "Payment terms", "Other", patterns=["payment_terms_label"], ai="string")
F("notes", "Comment / Notes", "Other", patterns=["notes_label"])

# ---- the client's Field List (Dec 2026): read from the text after extraction (app/pipeline/pricing.py) ----
F("client_document_type", "Document type (client)", "Client: document",
  "Quote, Bill of sale, Sales order, or Other (credit contract, tax-exemption certificate, ID). Other documents are "
  "excluded from prices.", ai="no")
F("source_page", "Source file + page", "Client: document", "The file and the pages the quote came from.", ai="no")
F("salesperson", "Salesperson", "Client: dealer & customer", "The dealer's salesperson.",
  labels=["Salesperson", "Salesman", "Sales Rep", "Quoted By", "Prepared By"])
F("dealer_id", "Dealer ID", "Client: dealer & customer",
  "Kubota dealer entity number, from the dealer list (Dealer Master).", ai="no")
F("line_type", "Line type", "Client: equipment",
  "Machine, attachment, extended warranty or fee. Multi-unit lines are split one row per unit.", ai="no")
F("list_price", "List price per line", "Client: equipment",
  "Dealer list / MSRP before discount: the list-price column, or a printed \"List price\" under the machine.", ai="no")
F("discount_funding", "Discount funding source", "Client: discounts & programs",
  "Dealer, Kubota or Unclear, from the discount's own words. Mixed labels (\"Kubota/Dealer Discount\") are Unclear, "
  "never guessed. Finance-rate programs are kept out of the price.", ai="no")
F("program_number", "Program / bulletin number", "Client: discounts & programs",
  "Kubota program reference printed on the quote: DSB-2026-061 R3 CIR, Target Funds, RFB finance codes.", ai="no")
F("fee_category", "Fee category", "Client: fees & taxes",
  "Dealer fee, card processing fee, government fee & tax, insurance or extended warranty; declined items marked.",
  ai="no")
F("trade_payoff", "Trade payoff", "Client: trade-in", "Lien payoff on the trade, separate from the trade value.",
  labels=["Payoff Amount", "Trade Payoff", "Lien Payoff", "Amount Owed"])
F("trade_description", "Trade make / model", "Client: trade-in", "What was traded in, competitor brands included.",
  ai="no")
F("payment_type", "Cash vs. finance", "Client: payment", "Which scenario the price reflects.", ai="no")
F("finance_program_code", "Finance program code", "Client: payment", "Kubota Credit program code, e.g. RFB-2026-C04-R4.",
  ai="no")
F("finance_terms", "APR, term, payment, amount financed", "Client: payment", "Finance details; never part of the price.",
  labels=["APR", "Term", "Monthly Payment", "Amount Financed"])
F("net_selling_price", "Net Selling Price", "Client: calculated",
  "Machine + purchased attachments − all discounts (dealer, Kubota, unclear). See the formula checks.", ai="no")
F("out_the_door", "Out-the-door price", "Client: calculated",
  "Net Selling Price + purchased warranty + all fees and taxes, before trade-in and down payment.", ai="no")
F("quality_state", "Quality state", "Client: calculated",
  "Confirmed / Probable / Unresolved / Conflict for each critical field. Only Confirmed feeds reporting.", ai="no")
F("competitor", "Competitor mentioned", "Client: context", "A competing brand / model noted on the quote.", ai="no")
F("won_lost", "Won / lost status", "Client: context", "From Kubota's retail records once linked; not on the quote.",
  ai="no")

# Which ExtractedDocument attribute an AI-read extension field fills
EXTENSION_ATTR = {"due_date": "due_date", "po_number": "po_number", "shipping": "shipping", "round_off": "round_off",
                  "margin_amount": "margin_amount", "margin_percent": "margin_percent", "payment_terms": "payment_terms"}


# ---- the settings page lists the fields like the document page: same sections, order and names ----
VP, DOC, DC, EQ, DISC, FEE, TRADE, PAY, PRINTED, CTX, OTHER = (
    "Validation & pricing", "Document", "Dealer & customer", "Equipment", "Discounts & programs", "Fees & taxes",
    "Trade-in", "Payment", "Totals as printed", "Context", "Other fields")
PAGE_LAYOUT: list[tuple[str, str, str]] = [  # (field key, label on the document page, section)
    ("net_selling_price", "Net Selling Price", VP), ("out_the_door", "Out-the-door price", VP),
    ("quality_state", "Quality state (per critical field)", VP),
    ("source_page", "Source file + page", DOC), ("document_type", "Document type", DOC),
    ("document_date", "Quote / document date", DOC), ("document_number", "Quote / document number", DOC),
    ("vendor_name", "Dealer name", DC), ("dealer_id", "Dealer ID", DC), ("customer", "Customer state, name and contact", DC),
    ("salesperson", "Salesperson", DC), ("po_number", "PO number", DC), ("vendor_address", "Dealer contact", DC),
    ("line_items", "Whole item table", EQ), ("line_type", "Line type", EQ), ("item_code", "Model", EQ),
    ("description", "Description", EQ), ("quantity", "Quantity", EQ), ("list_price", "List price", EQ),
    ("price", "Selling price", EQ), ("stock_serial", "Stock # and serial number", EQ), ("options", "Attachments / options", EQ),
    ("program_number", "Program / bulletin numbers", DISC), ("discount_funding", "Funding source and discount type", DISC),
    ("fee_category", "Fee category", FEE),
    ("trade_in", "Trade value", TRADE), ("trade_payoff", "Trade payoff", TRADE), ("trade_description", "Trade make / model", TRADE),
    ("payment_type", "Cash vs. finance", PAY), ("finance_program_code", "Finance program code", PAY),
    ("down_payment", "Down payment", PAY), ("finance_terms", "APR, term, monthly payment, amount financed", PAY),
    ("subtotal", "Dealer subtotal (as printed)", PRINTED), ("total", "Dealer total (as printed)", PRINTED),
    ("won_lost", "Won / lost status", CTX), ("competitor", "Competitor mentioned", CTX),
    ("valid_until", "Valid until", OTHER), ("offers", "Financing & offers", OTHER), ("discount_total", "Discount", OTHER),
    ("tax_total", "Tax total", OTHER), ("shipping", "Shipping", OTHER), ("fees", "Fees", OTHER),
    ("round_off", "Round off", OTHER), ("margin_amount", "Margin By", OTHER), ("margin_percent", "Margin By %", OTHER),
    ("payment_terms", "Payment terms", OTHER), ("notes", "Comment / Notes", OTHER),
]


def _apply_page_layout() -> None:
    from dataclasses import replace

    from app.pipeline.pricing import DOC_TYPE_PATTERNS

    fields = dict(tuning.FIELDS)
    tuning.PROMPT_FIELDS.update({k: f.label for k, f in fields.items()})  # the AI prompt keeps its order and names
    # One "Document type": the keyword rule (its words, by category) decides from a title near the top; otherwise
    # the AI's reading of the document's kind (its AI rule below) is used. The separate "Type" entry is gone.
    fields.pop("client_document_type", None)
    fields.pop("due_date", None)  # not on the document page
    fields["document_type"] = replace(
        fields["document_type"], patterns=tuple(DOC_TYPE_PATTERNS),
        help="Quote, Bill of sale, Sales order or Other (credit contract, tax-exemption certificate, ID). The words "
             "below decide when one is printed as a title near the top; otherwise the AI's reading (its AI rule) "
             "is used, then the words anywhere on the page. Other documents are excluded from the prices.")
    ordered = {k: replace(fields.pop(k), label=label, group=group) for k, label, group in PAGE_LAYOUT if k in fields}
    ordered.update(fields)  # anything added later keeps its own group, after these
    tuning.FIELDS.clear()
    tuning.FIELDS.update(ordered)


_apply_page_layout()
