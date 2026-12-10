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
