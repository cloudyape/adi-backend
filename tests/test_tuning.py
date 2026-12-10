"""The built-in settings must reproduce the extraction rules exactly as they were written before they became editable."""
import re

import pytest

from app import tuning
from app.pipeline.engines.llm import SYSTEM

ORIGINAL = {
    'fee': ('\\b(doc(?:ument(?:ation)?)?\\.?\\s*fee|doc/setup|title\\s*(?:fee|tax)?|ucc\\b|cit\\b|processing\\s+fee|temp\\s+tag|filing\\s+fee|setup\\s+fee|delivery(?:\\s+charge)?|freight|registration|admin(?:istrative)?\\s+fee|credit\\s+card\\s+fee|[a-z]+\\s+fee)', 34),
    'trade_in': ('(?<!/)\\b(trade[\\s-]?in(?!\\s+totals?:\\s*\\$0)|trade\\s+(?:allowance|offer|value)|net\\s+trade|less\\s+lien)\\b|^\\s*used\\b', 34),
    'discount': ('\\b(total\\s*adjustments?|total\\s*savings|incentive|rebate|(?:[a-z]+\\s+)?discount\\b(?!\\s*(?:net|sub[\\s-]*total|price|total|pricing))|manufacturer\\s+credit|mfg\\s+credit)', 34),
    'customer_label': ("\\b(?:customer\\s*name|customer|sold\\s*to|bill\\s*to\\s*name\\s*\\d?|bill(?:ed)?\\s*to|purchaser(?:'s)?\\s*(?:full\\s*)?name|purchaser|buyer|quotation\\s+for|quote\\s+for|(?<![a-z]\\s)(?<![a-z])name|(?<![a-z]\\s)(?<![a-z])for)\\s*[:#]\\s*", 34),
    'customer_line': ('(customer|bill(?:ing)?\\s*(?:to|address)|sold\\s*to|ship(?:ping)?\\s*(?:to|address)|purchaser|buyer|name\\s*:)', 34),
    'options_heading': ('^\\W*(?:(?:optional|factory|selected|additional)\\s+)?(?:options?|equipment\\s+options|optional\\s+equipment|options?\\s*(?:&|and)\\s*attachments|attachments?\\s*(?:&|and)\\s*options?)\\W*$', 42),
    'totals_label': ('^(sales\\s+)?(price\\s+)?(sub\\s*-?\\s*total|total|grand\\s+total|sales\\s+(price\\s+)?total|sales\\s+tax|tax|balance(\\s+due)?|amount\\s+due|selling\\s+price\\s+net|trade\\s+(payoff|allowance))\\b.*$', 34),
}
# Patterns built into larger regexes (as text). stock_label gains a (?:) group so more than one label can be added.
SOURCES = {
    'quote_number_label': '(?:(?:quotation|quote|estimate)\\s*(?:no\\.?|number|#|ref\\.?)|(?:quotation|quote)\\s*(?=:)|sales\\s+agreement|document\\s*#)',
    'date_label': '(?:invoice|quotation|quote|bill|document|issue|effective)?\\s*(?:date(?:d)?(?:\\s+issued)?|issued)',
    'due_date_label': '(?:due\\s+date|payment\\s+due|due\\s+on|due\\s+by)',
    'valid_until_label': '(?:(?:quote\\s+)?valid\\s*(?:until|till|upto|up\\s+to|through|thru)|validity|expiry\\s+date|expiration\\s+date|expires(?:\\s+on)?|good\\s+(?:through|until))',
    'po_label': '(?:p\\.?o\\.?|purchase\\s+order)\\s*(?:no\\.?|number|#)',
    'payment_terms_label': '(payment\\s+terms?|terms\\s+of\\s+payment)',
    'notes_label': '^\\s*(remarks?|notes?|comments?|special\\s+(?:instructions|notes))\\s*[:\\-]\\s*(.*)$',
    'total_label': '(grand\\s+total|total\\s+amount\\s+(payable|due)|amount\\s+payable|net\\s+payable|total\\s+payable|invoice\\s+total|balance\\s+due|total\\s+due)',
    'subtotal_label': '((?<!discount\\s)(?<!discount)sub[\\s-]?total|taxable\\s+(value|amount)|total\\s+before\\s+tax|net\\s+amount|total\\s+taxable)',
    'tax_label': '(total\\s+tax|sales\\s+tax|tax\\s+amount|\\bvat\\b|total\\s+vat)',
    'discount_label': '\\b(discount|less(?!\\s+(?:amount\\s+owed|lien|pay\\s*-?off|trade|down)))\\b(?!\\s*(?:sub[\\s-]*total|price|pricing))',
    'shipping_label': '\\b(shipping|freight|delivery\\s+charges?|packing\\s*(&|and)?\\s*forwarding)\\b(?!\\s*(?:address|to\\b|via|method|date|instructions))',
    'round_off_label': '\\bround(ed)?[\\s-]*off\\b|\\brounding\\b',
    'serial_label': '\\b[A-Z0-9]{15,}\\b|\\(?serial\\s*number:|\\bS/N\\b',
    'stock_label': '\\b(?:stock\\s*#)',
}
COLUMNS = {'series': ['series', 'product line', 'range'], 'model': ['model', 'variant'], 'options': ['options', 'option', 'accessories', 'add-ons', 'addons', 'optional'], 'base_price': ['base price', 'basic price', 'ex-showroom', 'ex showroom', 'list price'], 'margin_percent': ['margin %', 'margin%', 'margin by %', 'margin (%)', 'margin pct', 'margin percent'], 'margin_amount': ['margin by', 'margin amount', 'margin amt', 'dealer margin', 'margin'], 'description': ['description', 'item', 'particulars', 'product', 'service', 'details', 'goods'], 'quantity': ['qty', 'quantity', 'nos', 'units'], 'unit_price': ['rate', 'unit price', 'price', 'unit cost', 'mrp'], 'unit': ['uom', 'unit'], 'discount': ['disc', 'discount'], 'tax_rate': ['tax %', 'tax%', 'tax rate', 'vat %'], 'amount': ['amount', 'total', 'value', 'line total', 'taxable']}
PROMPT_SHA256 = '60fe4fac9b208a85b49d69e783d9276b2681495cadf96a6cffa27fef5e8839b0'
SERIES = {'SVL': 'S Series', 'SSV': 'S Series', 'KX': 'K Series', 'U': 'U Series', 'B': 'B Series', 'BX': 'BX Series', 'L': 'L Series', 'LX': 'LX Series', 'MX': 'MX Series'}
KTC_SERIES = {'SVL': 'S', 'SCL': 'SC', 'KX': 'K', 'K': 'K', 'U': 'K', 'R': 'R', 'SSV': 'SL'}


@pytest.mark.parametrize("key", sorted(ORIGINAL))
def test_default_patterns_are_the_original_regexes(key):
    pattern, flags = ORIGINAL[key]
    compiled = tuning.LivePattern(key).current()
    assert compiled.pattern == pattern
    assert compiled.flags == flags

# the code's prompt plus the built-in label words (Down payment)
CORE = SYSTEM + ('\n- Down payment: on these documents it may be labelled "Down Payment", "Cash Down", "Deposit", '
                 '"Customer Cash", "Amount Down".'
                 '\n- Salesperson: on these documents it may be labelled "Salesperson", "Salesman", "Sales Rep", '
                 '"Quoted By", "Prepared By".'
                 '\n- Trade payoff: on these documents it may be labelled "Payoff Amount", "Trade Payoff", "Lien Payoff", '
                 '"Amount Owed".'
                 '\n- APR, term, payment, amount financed: on these documents it may be labelled "APR", "Term", '
                 '"Monthly Payment", "Amount Financed".')# the built-in prompt, then one line per built-in extra field (salesperson, payoff, finance terms ...)
FULL = CORE + "".join("\n" + tuning.custom_field_prompt(c) for c in tuning.DEFAULT_CUSTOM_FIELDS)


def test_default_prompt_series_and_thresholds_unchanged():
    import hashlib

    from app.config import get_settings

    from app.pipeline.engines.llm import SYSTEM

    d = tuning.defaults()
    assert tuning.prompt() == FULL  # the rules, split per field, put back together are exactly the code's prompt
    with tuning.use(d):
        assert tuning.prompt() == FULL
    assert d["mappings"]["series_by_prefix"] == SERIES
    assert d["mappings"]["ktc_series_by_prefix"] == KTC_SERIES
    assert d["thresholds"]["accept_confidence"] == get_settings().accept_confidence


def test_a_version_changes_what_the_pipeline_reads():
    from app.pipeline.engines.us_quote import FEE
    from app.pipeline.kubota import ktc_series

    data = tuning.defaults()
    data["patterns"]["fee"].append(r"hauling")
    data["mappings"]["ktc_series_by_prefix"]["SVL"] = "TL"
    data["thresholds"]["accept_confidence"] = 0.5
    assert not FEE.search("Hauling") and ktc_series("SVL75-3") == "S"
    with tuning.use(tuning.clean(data)):
        assert FEE.search("Hauling")
        assert ktc_series("SVL75-3") == "TL"
        assert tuning.number("accept_confidence") == 0.5
    assert not FEE.search("Hauling") and ktc_series("SVL75-3") == "S"


def test_clean_rejects_broken_patterns_and_empty_prompt():
    data = tuning.defaults()
    data["patterns"]["fee"] = ["doc fee", "(unclosed"]
    data["texts"]["llm_prompt"] = "  "
    with pytest.raises(ValueError) as exc:
        tuning.clean(data)
    assert "(unclosed" in str(exc.value) and "instructions" in str(exc.value).lower()


@pytest.mark.parametrize("key", sorted(SOURCES))
def test_label_patterns_used_as_text_are_the_original_regexes(key):
    assert tuning.LivePattern(key).source == SOURCES[key]


def test_default_column_headings_unchanged():
    tuning.defaults()
    assert tuning.columns() == COLUMNS


def test_editing_one_field_rule_changes_only_that_rule_in_place():
    from app.pipeline.engines.llm import SYSTEM

    data = tuning.defaults()
    old = data["field_rules"]["document_number"]["ai_rule"]
    data["field_rules"]["document_number"]["ai_rule"] = old + " Ignore 'Deal #' on finance pages."
    with tuning.use(tuning.clean(data)):
        assert tuning.prompt() == FULL.replace(old, old + " Ignore 'Deal #' on finance pages.")


def test_settings_saved_in_the_old_one_prompt_format_still_work():
    from app.pipeline.engines.llm import SYSTEM

    old = tuning.defaults()
    old.pop("format"), old.pop("field_rules"), old.pop("columns"), old.pop("custom_fields"), old.pop("default_fields")
    old["texts"]["llm_prompt"] = SYSTEM
    del old["patterns"]["po_label"], old["patterns"]["stock_label"]  # became editable later
    up = tuning.upgrade(old)
    assert up["patterns"]["po_label"] == list(tuning.PATTERNS["po_label"].fragments)
    assert set(up["field_rules"]) == set(tuning.FIELDS) and set(up["columns"]) == set(tuning.COLUMNS)
    with tuning.use(old):
        assert tuning.prompt() == FULL
    assert tuning.clean(old)["field_rules"]["total"]["ai_rule"].startswith("- Cash vs finance")


def test_a_rule_for_a_field_the_ai_skipped_adds_it_to_the_answer_format():
    from app.pipeline.engines.llm import SCHEMA, build_schema, to_document

    assert "po_number" not in SCHEMA["properties"] and "po_number" not in build_schema()["properties"]
    with tuning.use({**tuning.defaults(), "custom_fields": []}):
        assert build_schema() is SCHEMA  # no extra fields: the fixed answer format
    data = tuning.defaults()
    data["field_rules"]["po_number"] = {"ai_rule": "po_number = the customer's purchase order number.", "labels": ["Cust PO"]}
    with tuning.use(tuning.clean(data)):
        schema = build_schema()
        assert schema["properties"]["po_number"] == {"type": ["string", "null"]} and "po_number" in schema["required"]
        assert "purchase order number" in tuning.prompt() and '"Cust PO"' in tuning.prompt()
        assert to_document({"po_number": " 4471 ", "machines": []}).po_number == "4471"


def test_custom_fields_are_asked_of_the_ai_found_by_label_and_can_be_required():
    from app.pipeline import custom
    from app.pipeline.engines.llm import build_schema, to_document
    from app.pipeline.validation import validate
    from app.schemas import ExtractedDocument

    data = tuning.defaults()
    data["custom_fields"] = [
        {"label": "Delivery date", "type": "date", "level": "quote", "required": True, "labels": [r"deliver(?:y)?\s+date"]},
        {"label": "Hours", "type": "number", "level": "line", "ai_rule": "Engine hours of a used machine."},
        {"label": "Delivery date", "type": "yesno"},  # same name: gets its own key
    ]
    clean = tuning.clean(data)
    assert [c["key"] for c in clean["custom_fields"]] == ["delivery_date", "hours", "delivery_date_2"]
    with tuning.use(clean):
        schema = build_schema()
        assert schema["properties"]["custom_fields"]["properties"]["delivery_date"] == {"type": ["string", "null"]}
        assert schema["properties"]["machines"]["items"]["properties"]["custom_fields"]["properties"]["hours"] == {"type": ["number", "null"]}
        assert "machines[].custom_fields.hours = Hours" in tuning.prompt()
        doc = to_document({"custom_fields": {"delivery_date": "03/15/2026", "delivery_date_2": "yes"},
                           "machines": [{"model": "SVL75-3", "base_price": 1, "custom_fields": {"hours": "1,250"}}]})
        assert doc.custom_fields == {"delivery_date": "2026-03-15", "delivery_date_2": True}
        assert doc.line_items[0].custom_fields == {"hours": 1250.0}

        empty = ExtractedDocument()
        assert any(i.field == "custom_fields.delivery_date" and i.severity == "error" for i in validate(empty).issues)
        custom.fill(empty, "QUOTE 1234\nDelivery Date: 04/02/2026     Salesman: Joe\n")
        assert empty.custom_fields["delivery_date"] == "2026-04-02"
        assert not any(i.field.startswith("custom_fields") for i in validate(empty).issues)


def test_pages_of_one_quote_are_not_several_documents():
    from app.pipeline.engines.llm import _same_quote_on_every_page
    from app.pipeline.preprocess import DocumentContext, PageInfo

    ctx = DocumentContext(None, "application/pdf", "q.pdf", [PageInfo(1, "QUOTE #: 128625 SSV75HC $53,829.98", "text_layer"),
                                                              PageInfo(2, "QUOTE#: 128625 DOWN PAYMENT RATE MONTHS", "text_layer")])
    assert _same_quote_on_every_page("128625", ctx)
    ctx.pages.append(PageInfo(3, "QUOTE #: 99117 KX040", "text_layer"))
    assert not _same_quote_on_every_page("128625", ctx)


def test_salesperson_payoff_and_finance_are_built_in_fields_read_by_label():
    from types import SimpleNamespace

    from app.pipeline import pricing

    text = ("Salesperson: Jane Rivera      Quote #: 1042\nCustomer #: AC-1182\nTotal Cash Price $84,250.00\n"
            "Document Fee and Set Up Fee: $499.00\nPayoff Amount: $ 1 2,300.00\nAmount Financed 71,950.00\n"
            "EST. MONTHLY\nPAYMENT\n$0.00 1.99% 60 $7,226.98 $876.51\nTerm (months): 60\n")
    doc = SimpleNamespace(salesperson=None, trade_payoff=None, amount_financed=None, finance_apr=None,
                          finance_term_months=None, monthly_payment=None)
    pricing._label_fields(doc, text)
    assert (doc.salesperson, doc.trade_payoff, doc.amount_financed, doc.finance_term_months) == (
        "Jane Rivera", 12300.0, 71950.0, 60.0)


def test_there_are_no_custom_fields_by_default():
    assert tuning.DEFAULT_CUSTOM_FIELDS == [] and tuning.defaults()["custom_fields"] == []
    assert {"salesperson", "trade_payoff", "finance_terms"} <= set(tuning.FIELDS)  # built-in fields instead


def test_saved_custom_fields_are_removed_once():
    for version in (1, 3, 4):  # the old 15, none, or the six client fields added in version 4
        data = tuning.defaults()
        data["custom_fields"] = [{"key": "salesperson", "label": "Salesperson", "type": "text", "level": "quote"}]
        data["default_fields"] = version
        up = tuning.upgrade(data)
        assert up["custom_fields"] == [] and up["default_fields"] == tuning.DEFAULT_FIELDS_VERSION
    up["custom_fields"] = [{"key": "po_ref", "label": "PO ref", "type": "text", "level": "quote"}]  # added later: stays
    assert [c["key"] for c in tuning.upgrade(tuning.clean(up))["custom_fields"]] == ["po_ref"]
