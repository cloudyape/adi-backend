"""The client's pricing rules (Field List and NSP Rules): funding sources, fee categories, NSP and out-the-door."""
from types import SimpleNamespace

import pytest

from app.pipeline import pricing
from app.pipeline.kubota import is_machine


@pytest.mark.parametrize("label,funding,kind,program", [
    ("FCE Loyalty Discount", "Dealer", "Dealer discount", None),
    ("Line Item Discount", "Dealer", "Dealer discount", None),
    ("Manager's Specials", "Dealer", "Dealer discount", None),
    ("Kubota/Creel Tractor Discount", "Unclear", "Unclear", None),
    ("DSB-2026-061 R3 CIR Promo Rate *NOT available on 0% for 36 months*", "Kubota", "Kubota program", "DSB-2026-061 R3 CIR"),
    ("Target Funds", "Kubota", "Kubota program", "Target Funds"),
    ("Promo Financing Discount", "Unclear", "Finance-rate program", None),
    ("RFB-2026-C04-R4 Kubota finance program", "Kubota", "Finance-rate program", None),
    ("Apply Multi-Unit Discount", "Dealer", "Multi-unit / package", None),
])
def test_discount_funding(label, funding, kind, program):
    got = pricing.classify_discount(label, "Creel Tractor Company")
    assert (got["funding"], got["type"]) == (funding, kind)
    if program:
        assert got["program"] == program


@pytest.mark.parametrize("label,category,otd", [
    ("Document Fee", "Dealer fee", True), ("Admin fee", "Dealer fee", True), ("Freight & Assembly", "Dealer fee", True),
    ("Set-up", "Dealer fee", True), ("Doc Stamp Tax", "Government fee & tax", True), ("Sales Tax", "Government fee & tax", True),
    ("UCC filing", "Government fee & tax", True), ("Tire & battery fee", "Government fee & tax", True),
    ("3% Card Processing Fee", "Card processing fee", True), ("Kubota Insurance", "Insurance", False),
    ("SVL97 1 YR Extended Warranty", "Extended warranty", True),
])
def test_fee_categories(label, category, otd):
    assert pricing.fee_category(label) == (category, otd)


def test_text_scan_finds_discounts_fees_trade_and_payment():
    text = """CRYSTAL TRACTOR - BILL OF SALE
Kubota SVL97-3HFCC                         $82,948.82
FCE Loyalty Discount                       ($3,500.00)
DSB-2026-061 R3 CIR Promo Rate             ($2,000.00)
Document Fee                                  $499.00
Extended Warranty - DECLINED                $1,700.00
Sales Tax                                   $4,977.00
Trade-in: 2016 Kubota R530
Trade Payoff                               $65,638.81
Finance program RFB-2026-C04-R4  1.68% APR 48 months
Compared to Case CX42D at the other dealer
"""
    doc = SimpleNamespace(vendor=SimpleNamespace(name="Crystal Tractor"), deductions=[], discount_total=5500.0,
                          tax_total=4977.0, other_charges=499.0, custom_fields={"finance_apr": 1.68}, offers=[],
                          document_type="invoice")
    pricing.enrich(doc, text)
    assert doc.client_document_type == "Bill of sale"
    assert [(d["funding"], d["amount"]) for d in doc.discounts] == [("Dealer", 3500.0), ("Kubota", 2000.0)]
    assert "DSB-2026-061 R3 CIR" in doc.program_numbers
    cats = {f["label"]: (f["category"], f["otd"]) for f in doc.fees}
    assert cats["Document Fee"] == ("Dealer fee", "Include") and cats["Sales Tax"] == ("Government fee & tax", "Include")
    assert cats["Extended Warranty - DECLINED"] == ("Extended warranty", "Exclude")
    assert doc.trade_payoff == 65638.81 and doc.trade_description == "2016 Kubota R530"
    assert (doc.payment_type, doc.finance_program_code) == ("Finance", "RFB-2026-C04-R4")
    assert doc.competitor == "Case CX42D"


def test_net_selling_price_and_out_the_door():
    data = {
        "line_items": [{"model": "SVL97-3HFCC", "quantity": 1, "base_price": 80000.0,
                        "options": [{"name": "80in bucket", "price": 2000.0}]}],
        "discounts": [{"label": "Dealer discount", "amount": 3000.0, "funding": "Dealer", "type": "Dealer discount", "nsp": "Subtract"},
                      {"label": "Target Funds", "amount": 3500.0, "funding": "Kubota", "type": "Kubota program", "nsp": "Subtract"},
                      {"label": "Promo financing", "amount": 1000.0, "funding": "Kubota", "type": "Finance-rate program", "nsp": "Exclude"}],
        "fees": [{"label": "Doc fee", "amount": 499.0, "category": "Dealer fee", "otd": "Include"},
                 {"label": "Sales tax", "amount": 5000.0, "category": "Government fee & tax", "otd": "Include"},
                 {"label": "Kubota Insurance", "amount": 8000.0, "category": "Insurance", "otd": "Exclude"},
                 {"label": "Extended warranty", "amount": 1700.0, "category": "Extended warranty", "otd": "Include"}],
        "trade_in": 70000.0, "down_payment": 5000.0,
    }
    c = pricing.calculate(data, is_machine)
    assert c["nsp"] == 75500.0  # 80,000 + 2,000 - 3,000 - 3,500 (finance program, fees, trade, down left out)
    assert c["nsp_with_dealer_fees"] == 75999.0
    assert c["otd"] == 82699.0  # NSP + warranty 1,700 + doc fee 499 + tax 5,000 (insurance left out)
    assert c["insurance"] == 8000.0 and c["finance_programs"] == 1000.0
    assert [u["type"] for u in c["units"]] == ["Machine", "Attachment"]


def test_multi_unit_lines_are_split_and_discounts_shared_by_price():
    data = {"line_items": [{"model": "KX040-4", "quantity": 2, "base_price": 40000.0}],
            "discounts": [{"label": "Multi-unit discount", "amount": 2000.0, "funding": "Dealer", "nsp": "Subtract"}]}
    c = pricing.calculate(data, is_machine)
    assert [(u["quantity"], u["selling_price"], u["nsp"]) for u in c["units"]] == [(1, 40000.0, 39000.0), (1, 40000.0, 39000.0)]
    assert c["nsp"] == 78000.0


def test_quality_states():
    calc = {"discounts": [{"funding": "Unclear", "amount": 100}]}
    values = {"Document type": "Quote", "Quote date": None, "Dealer": "X", "Customer state": "FL", "Model": "SVL97",
              "Quantity": 1, "Selling price": 1.0, "Discounts": 100, "Trade value": None, "Net Selling Price": 1.0,
              "Out-the-door price": 2.0}
    q = pricing.quality(values, "needs_review", "[critical] total: total doesn't add up", calc)
    assert q["Quote date"] == "Unresolved" and q["Discounts"] == "Unresolved" and q["Net Selling Price"] == "Conflict"
    assert q["Dealer"] == "Probable"
    assert pricing.quality(values, "approved", None, {"discounts": []})["Dealer"] == "Confirmed"


def test_a_discount_already_in_the_sale_price_is_not_subtracted_twice():
    text = "KUBOTA SSV75HFRC   57,646.00\nLIST PRICE: $69,722\nSALE PRICE: $57,646\nDISCOUNT: $12,076\nDOCUMENT FEES   195.00\n"
    doc = SimpleNamespace(vendor=SimpleNamespace(name="McCullough Kubota"), deductions=[], discount_total=12076.0,
                          tax_total=None, other_charges=195.0, custom_fields={}, offers=[], document_type="quotation")
    pricing.enrich(doc, text)
    assert doc.discounts[0]["netted"] is True
    assert [f["category"] for f in doc.fees] == ["Dealer fee"]
    data = {"line_items": [{"model": "SSV75HFRC", "quantity": 1, "base_price": 57646.0,
                            "options": [{"name": "Land Pride AP-CB2574 bucket", "price": 5223.0}]}],
            "discounts": doc.discounts, "fees": doc.fees, "subtotal": 63064.0}
    c = pricing.calculate(data, is_machine)
    assert c["nsp"] == 62869.0 and c["otd"] == 63064.0


def test_misread_lines_fall_back_to_the_printed_figure():
    data = {"line_items": [{"model": "U10-5", "quantity": 3, "base_price": 28999.0,
                            "options": [{"name": "PRICES ARE SUBJECT TO CHANGE", "price": 42399.0}]}],
            "total": 46320.91, "tax_total": 3921.91, "other_charges": 3921.91}
    c = pricing.calculate(data, is_machine)
    assert c["nsp"] == 42399.0 and c["nsp_basis"].startswith("printed subtotal")


def test_list_price_label_fills_the_machines_list_price():
    from app.schemas import ExtractedDocument, LineItem

    doc = ExtractedDocument(line_items=[LineItem(model="SSV75HFRC", base_price=57646.0)])
    pricing.enrich(doc, "KUBOTA SSV75HFRC 57,646.00\nLIST PRICE: $69,722\nSALE PRICE: $57,646\nDISCOUNT: $12,076\n")
    assert doc.line_items[0].msrp == 69722.0


def test_non_pricing_documents_are_excluded_from_prices():
    from app.client_export import quote_sheets

    data = {"client_document_type": "Other (credit contract)", "subtotal": 50000.0, "total": 50000.0}
    q = quote_sheets(data, source="x.pdf", pages=None, status="extracted", error=None, link=None)["quote"]
    assert q[("Validation & pricing", "Net Selling Price")] is None
    assert q[("Validation & pricing", "Trusted (all critical confirmed)")] == "No (not a pricing document)"


def test_kubota_quote_tool_purchase_options_table():
    from app.schemas import ExtractedDocument, LineItem

    text = ("Quote Number: 123456\nBlending may give a higher blended APR. Stand Alone implements excluded.\n"
            "Purchase Options\nPurchase Type Sub-Total ** Incentives Total After Est. Taxes Equipment Down Est. KTAC "
            "Amount Amount Est. Monthly\nIncentives Total Payment Insurance Financed at Financed at Payment *\nRate 0%\n"
            "Finance $50,000.00 $1,000.00 $49,000.00 $3,307.50 / $52,307.50 $2,000.00 $410.00 $50,717.50 $.00 $888.81\n"
            "Term: 60 Months 6.75%\nEst. APR: 2.99%\nMin Down: 0%\n")
    doc = ExtractedDocument(line_items=[LineItem(model="SVL75-3", base_price=50000.0)], subtotal=50000.0)
    pricing.enrich(doc, text)
    assert (doc.finance_apr, doc.finance_term_months, doc.payment_type) == (2.99, 60.0, "Finance")
    assert doc.tax_total is None  # the existing fields and checks are left as they were
    assert (doc.down_payment, doc.amount_financed, doc.monthly_payment) == (2000.0, 50717.5, 888.81)
    assert any(d["funding"] == "Kubota" and d["amount"] == 1000.0 for d in doc.discounts)
    cats = {f["category"]: f["amount"] for f in doc.fees}
    assert cats["Insurance"] == 410.0 and cats["Government fee & tax"] == 3307.5


def test_client_formulas_are_checks_and_reconcile():
    from app import tuning
    from app.pipeline import formulas
    from app.schemas import ExtractedDocument, LineItem, OptionItem

    keys = {f["key"]: f for f in tuning.defaults()["validations"]["formulas"]}
    assert {"client_net_selling_price", "client_out_the_door", "client_discount_split", "client_printed_total"} <= set(keys)
    assert keys["client_printed_total"]["enabled"] is False
    doc = ExtractedDocument(line_items=[LineItem(model="SVL97-3HFCC", quantity=1, base_price=80000.0,
                                                 options=[OptionItem(name="bucket", price=2000.0)])],
                            discount_total=6500.0, tax_total=5000.0, total=82500.0,
                            discounts=[{"label": "Dealer", "amount": 3000.0, "funding": "Dealer", "nsp": "Subtract"},
                                       {"label": "Target Funds", "amount": 3500.0, "funding": "Kubota", "nsp": "Subtract"}],
                            fees=[{"label": "Sales tax", "amount": 5000.0, "category": "Government fee & tax", "otd": "Include"}])
    vals = formulas.values(doc)
    assert (vals["equipment"], vals["net_selling_price"], vals["out_the_door"]) == (82000.0, 75500.0, 80500.0)
    for key in ("client_net_selling_price", "client_out_the_door", "client_discount_split"):
        ran, ok, msg = formulas.evaluate_any(formulas.parse_any(keys[key]["formula"]), vals, 1.0)
        assert ran and ok, (key, msg)
    ran, ok, msg = formulas.evaluate_any(formulas.parse_any(keys["client_printed_total"]["formula"]), vals, 1.0)
    assert ran and not ok and "out the door" in msg  # printed 82,500 vs out-the-door 80,500: flagged when switched on


def test_existing_settings_gain_the_client_formulas_once():
    from app import tuning

    data = tuning.defaults()
    data["validations"]["formulas"] = [f for f in data["validations"]["formulas"] if not f["key"].startswith("client_")]
    data["default_fields"] = 2
    up = tuning.upgrade(data)
    assert sum(f["key"].startswith("client_") for f in up["validations"]["formulas"]) == 4
    up["validations"]["formulas"] = [f for f in up["validations"]["formulas"] if f["key"] != "client_discount_split"]
    again = tuning.upgrade(tuning.clean(up))  # a formula someone deleted stays deleted
    assert "client_discount_split" not in {f["key"] for f in again["validations"]["formulas"]}


def test_default_field_values_feed_the_client_columns():
    from app.schemas import ExtractedDocument

    doc = ExtractedDocument(custom_fields={"salesperson": "Pat Lee", "payoff_amount": 12000.0, "finance_apr": 0.0,
                                           "finance_term_months": 48.0})
    pricing.enrich(doc, "")
    assert (doc.salesperson, doc.trade_payoff, doc.finance_apr, doc.finance_term_months) == ("Pat Lee", 12000.0, 0.0, 48.0)


def test_client_checks_are_reported_apart_and_never_block_acceptance():
    from app.pipeline.validation import validate
    from app.schemas import ExtractedDocument, LineItem

    base = dict(document_type="quotation", document_number="Q1", document_date="2026-06-01", currency="USD",
                vendor={"name": "Crystal Tractor & Equipment"}, buyer={"name": "Pat Lee"},
                line_items=[LineItem(model="SVL97-3HFCC", quantity=1, base_price=80000.0, amount=80000.0)],
                subtotal=80000.0, total=80000.0, client_document_type="Quote", payment_type="Cash", fees=[],
                discounts=[{"label": "Kubota/Creel Tractor Discount", "amount": 1000.0, "funding": "Unclear", "nsp": "Subtract"}])
    with_issue = validate(ExtractedDocument(**base))
    codes = {(i.code, i.severity) for i in with_issue.client_issues}
    assert ("missing", "error") in codes and ("unclear_funding", "error") in codes  # no state, unclear funding
    assert all(i.code not in ("unclear_funding",) for i in with_issue.issues)  # not part of the extraction checks
    clean = validate(ExtractedDocument(**{**base, "discounts": []}))
    assert clean.passed == with_issue.passed  # acceptance is the same either way


def test_document_page_gets_the_client_view(client=None):
    from fastapi.testclient import TestClient

    from app.api.main import app
    from tests.samples import dealer_quote_pdf

    with TestClient(app) as c:
        doc_id = c.post("/api/documents/upload", files={"files": ("client_view.pdf", dealer_quote_pdf() + b"\n%cv",
                                                                 "application/pdf")}).json()["documents"][0]["id"]
        from app.db import session_scope
        from app.service import process_document

        with session_scope() as s:
            process_document(s, doc_id)
        view = c.get(f"/api/documents/{doc_id}").json()["client"]
    assert [g["group"] for g in view["groups"]][:3] == ["Validation & pricing", "Document", "Dealer & customer"]
    assert set(view["quality"]) >= {"Document type", "Customer state", "Net Selling Price", "Out-the-door price"}
    assert isinstance(view["issues"], list) and "discounts" in view and "fees" in view


def test_entered_prices_win_over_the_calculation():
    data = {"line_items": [{"model": "SVL75-3", "quantity": 1, "base_price": 50000.0}],
            "net_selling_price": 48000.0, "out_the_door_price": 51000.0}
    c = pricing.calculate(data, is_machine)
    assert (c["nsp"], c["otd"], c["nsp_with_dealer_fees"], c["nsp_basis"]) == (48000.0, 51000.0, 50000.0, "entered by a reviewer")


def test_document_type_title_first_then_ai_then_words_and_words_are_editable():
    from app import tuning

    assert pricing.client_document_type("BILL OF SALE\nKubota KX040", ai_kind="quote") == "Bill of sale"  # title wins
    body = "\n".join(["Kubota KX040-4"] * 25) + "\nThis quote is valid 30 days"
    assert pricing.client_document_type(body, ai_kind="sales_order") == "Sales order"  # no title: the AI's reading
    assert pricing.client_document_type(body) == "Quote"  # no AI: the words anywhere
    assert pricing.client_document_type("CREDIT APPLICATION\nName", ai_kind="quote") == "Other (credit contract)"
    data = tuning.defaults()
    data["patterns"]["doc_type_sales_order"] = data["patterns"]["doc_type_sales_order"] + [r"deal\s+sheet"]
    with tuning.use(data):  # a word added on the settings page
        assert pricing.client_document_type("DEAL SHEET\nKubota KX040") == "Sales order"


def test_settings_show_one_document_type_with_its_words_and_ai_rule():
    from app import tuning

    tuning._ensure_registered()
    assert "client_document_type" not in tuning.FIELDS
    f = tuning.FIELDS["document_type"]
    assert (f.label, f.group) == ("Document type", "Document") and "doc_type_quote" in f.patterns
    assert tuning.field_rule("document_type")["ai_rule"]  # the AI rule (document kind) is on it


def test_csv_rows_follow_the_line_items_layout():
    from app.client_export import csv_rows

    data = {"document_number": "Q1", "document_date": "2026-06-30", "vendor": {"name": "Eberhard Equipment"},
            "buyer": {"name": "A-M Electric Service, Inc."},
            "line_items": [{"model": "U10-5", "description": "Minimal tail swing excavator", "quantity": 1, "base_price": 28999.0,
                            "serial_number": "KBCAZ16CJP3G11119",
                            "options": [{"name": "K9943A 3in retractable seat belt", "price": None},
                                        {"name": "04MHD18 18in pin-on bucket w/ cutting edge", "price": 800.0, "stock_number": "4290"},
                                        {"name": "AT&T TIER 3 TELEMATICS MODEM Kubota DCU6770", "price": 423.18}]}]}
    rows = csv_rows(data, 1)
    assert [(r["Line Number"], r["Category"], r["Model"], r["Line Amount"]) for r in rows] == [
        (1, "Machine", "U10-5", 28999.0), (2, "Option / accessory", "K9943A", None), (3, "Attachment", "04MHD18", 800.0),
        (4, "Option / accessory", "DCU6770", 423.18)]
    assert rows[3]["Description"] == "AT&T TIER 3 TELEMATICS MODEM"  # make and model have their own columns
    assert rows[3]["Make"] == "Kubota" and rows[0]["Quantity"] == 1
    assert rows[0]["Make"] == "Kubota" and rows[1]["Line Notes"] == "Included - no separate price shown"
    assert rows[2]["Stock Number"] == "4290" and {r["Equipment"] for r in rows} == {"Kubota U10-5"}


def test_csv_drops_page_footers_and_cleans_descriptions():
    from app.client_export import clean_description, csv_rows

    assert clean_description("KUBOTA SSV7SHFRC ? Machine ~ KBCZIMICPSGHH4254 AC Enclosed Cab", "SSV75HFRC", None) == \
        "AC Enclosed Cab"
    data = {"line_items": [{"model": "SSV75HFRC", "base_price": 57646.0, "quantity": 1,
                            "options": [{"name": "ofw507 8. cdkglobal-id_net:20208/CGI-BIN/LANSAWEB 7WEBEVENT", "price": None}]}]}
    assert len(csv_rows(data, 5)) == 1


def test_flat_csv_repeats_quote_fields_and_flags_the_first_line():
    import csv
    import io

    from app.client_export import CSV_COLUMNS, csv_rows, flat_rows, to_csv

    data = {"line_items": [{"model": "SVL97-3HFCC", "quantity": 1, "base_price": 87515.46,
                            "options": [{"name": "DCU6770 telematics modem", "price": 423.18}]}]}
    quote = {("Dealer & customer", "Dealer name"): "Linder Turf & Tractor", ("Validation & pricing", "Net Selling Price"): 91500.0,
             ("Document", "Quote / document date"): "2026-02-03"}
    rows = list(csv.DictReader(io.StringIO(to_csv(flat_rows(quote, csv_rows(data, 4))).decode("utf-8-sig"))))
    assert list(rows[0]) == CSV_COLUMNS
    assert [r["Dealer Name"] for r in rows] == ["Linder Turf & Tractor"] * 2  # repeated on every line
    assert rows[1]["Net Selling Price"] == "91500" and "Quote Row" not in rows[0]
    assert rows[0]["Unit Price"] == "87515.46" and rows[0]["Document Date"] == "2026-02-03"
