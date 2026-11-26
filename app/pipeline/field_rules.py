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
    "down_payment",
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

# Which ExtractedDocument attribute an AI-read extension field fills
EXTENSION_ATTR = {"due_date": "due_date", "po_number": "po_number", "shipping": "shipping", "round_off": "round_off",
                  "margin_amount": "margin_amount", "margin_percent": "margin_percent", "payment_terms": "payment_terms"}
