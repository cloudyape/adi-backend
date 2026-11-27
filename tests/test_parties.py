from app.pipeline import dealers as dealer_registry
from app.pipeline.parties import fix_bill_to
from app.schemas import ExtractedDocument, Party

FREIGHT = """Ridge Freight Inc.
1200 King St, Suite 100
Chattanooga, TN 37403
Bill To:                                Invoice # 9400001
Sample Tractor Co., Inc - Accounts Payable
100 Ga Hwy 24 W
Waynesboro, Georgia 30830  (706) 555-0100
Freight Charges  1.00  1,450.00  USD 1,450.00
Remit To: Ridge Freight Inc."""


def doc(vendor, buyer):
    return ExtractedDocument(vendor=Party(name=vendor), buyer=Party(name=buyer))


def test_bill_to_party_is_moved_to_buyer():
    d = doc("Sample Tractor Co., Inc", "Ridge Freight Inc.")
    note = fix_bill_to(d, FREIGHT)
    assert (d.vendor.name, d.buyer.name) == ("Ridge Freight Inc.", "Sample Tractor Co., Inc")
    assert "Bill To" in note


def test_bill_to_party_without_a_buyer_leaves_vendor_empty():
    d = doc("Sample Tractor Co., Inc", None)
    fix_bill_to(d, FREIGHT)
    assert d.vendor.name is None and d.buyer.name == "Sample Tractor Co., Inc"


def test_correct_parties_are_left_alone():
    d = doc("Ridge Freight Inc.", "Sample Tractor Co., Inc")
    assert fix_bill_to(d, FREIGHT) is None
    assert d.vendor.name == "Ridge Freight Inc."


def test_kubota_layout_with_dealer_and_customer_under_one_label_is_left_alone():
    text = "Ship To Kubota Dealer Bill To\nSAMPLE FARMS LLC Sample Tractor Co John Doe SAMPLE FARMS LLC\n"
    d = doc("Sample Tractor Co", "SAMPLE FARMS LLC")
    assert fix_bill_to(d, text) is None


def test_known_dealer_phone_does_not_undo_the_swap():
    d = doc("Sample Tractor Co., Inc", "Ridge Freight Inc.")
    fix_bill_to(d, FREIGHT)
    known = [dealer_registry.KnownDealer(name="Sample Tractor Co., Inc", phones=["7065550100"])]
    dealer_registry.apply(d, known, FREIGHT)
    assert d.vendor.name == "Ridge Freight Inc."


def test_serial_and_stock_are_read_when_one_machine_is_quoted():
    from app.pipeline.parties import fill_identifiers
    from app.schemas import LineItem
    d = ExtractedDocument(line_items=[LineItem(model="KX040-4R3A", base_price=60000)])
    notes = fill_identifiers(d, "KX040-4R3A Excavator\nStock #: KX1725   S/N: KBCDZ26MCN1234567\nwww.sampletractor.com  www.kubotausa.com")
    li = d.line_items[0]
    assert (li.stock_number, li.serial_number) == ("KX1725", "KBCDZ26MCN1234567") and len(notes) == 2
    assert d.vendor.website == "www.sampletractor.com"


def test_serial_is_not_guessed_with_two_machines():
    from app.pipeline.parties import fill_identifiers
    from app.schemas import LineItem
    d = ExtractedDocument(line_items=[LineItem(model="KX040-4R3A", base_price=1), LineItem(model="SVL75-3", base_price=1)])
    fill_identifiers(d, "S/N 11111111")
    assert all(li.serial_number is None for li in d.line_items)


def test_dealer_and_customer_contacts_are_mapped():
    from app.pipeline.engines.llm import to_document
    doc = to_document({"document_kind": "quote",
                       "dealer": {"name": "Sample Tractor", "address": "1 Main St, Town, GA 30000", "phone": "706-555-0100",
                                  "email": "sales@sample.com", "website": "www.sample.com", "state": "GA"},
                       "customer": {"name": "Sample Farms", "address": None, "phone": "706-555-0199", "email": None,
                                    "website": None, "state": "ga"}, "machines": []})
    assert doc.vendor.website == "www.sample.com" and doc.vendor.state == "GA" and doc.buyer.phone == "706-555-0199"
    assert doc.buyer.state == "GA"


def test_unedited_saved_rules_follow_the_code_and_edited_ones_stay():
    from app import tuning
    saved = tuning.defaults()
    saved["builtin"]["field_rules"]["vendor_address"] = ""  # saved back when the rule was blank
    saved["field_rules"]["vendor_address"]["ai_rule"] = ""
    saved["field_rules"]["total"]["ai_rule"] = "- my own total rule"
    out = tuning.upgrade(saved)
    assert out["field_rules"]["vendor_address"]["ai_rule"].startswith("- dealer.address")
    assert out["field_rules"]["total"]["ai_rule"] == "- my own total rule"


def test_attachment_line_that_is_already_an_option_is_not_added_twice():
    from app.pipeline.derive import tidy_items
    from app.schemas import LineItem, OptionItem
    d = ExtractedDocument(line_items=[
        LineItem(model="SCL1000", base_price=35862, amount=36957, options=[OptionItem(name='36" Low Profile Tooth Bucket', price=1095)]),
        LineItem(model="AP-CL136LT", description='36" Low Profile Tooth Bucket', base_price=1095, amount=1095)])
    tidy_items(d)
    assert len(d.line_items) == 1 and len(d.line_items[0].options) == 1 and d.line_items[0].amount == 36957


def test_dealer_system_footer_and_prefixed_number_keep_two_pages_together():
    from app.pipeline import split
    p1 = "QUOTE QU1006640\\nSold To:\\nSample Contracting, LLC\\n$42717.00 $6855.00 $35862.00\\n$1095.00\\n1/6/2026 3:20:47 PM Invoice: QU1006640-01 1/2"
    p2 = ("QUOTE QU1006640\\nEFFECTIVE JULY 1ST THE STATE REQUIRES SALES TAX\\nTO BE TAX EXEMPT THE FOLLOWING WILL BE NEEDED\\n"
          "Equipment $36957.00\\nTotal Tax $2217.42\\nTotal $39174.42\\n1/6/2026 3:20:47 PM Invoice: QU1006640-01 2/2")
    assert [(s.start, s.end) for s in split.segment([p1, p2])] == [(1, 2)]
    assert split._marker("Date 1/6/2026") is None and split._marker("Bucket teeth 1/2") is None


def test_down_payment_read_from_answer_or_deductions():
    from app.pipeline.engines.llm import to_document
    base = {"document_kind": "quote", "machines": [{"model": "L3901", "base_price": 30000}], "subtotal": 30000, "total": 31800}
    assert to_document({**base, "down_payment": -5000}).down_payment == 5000
    d = to_document({**base, "deductions": [{"label": "Cash Down", "amount": 2500, "kind": "down_payment"}]})
    assert d.down_payment == 2500 and d.total == 31800


def test_down_payment_has_default_rule_and_label_words():
    from app import tuning
    r = tuning.defaults()["field_rules"]["down_payment"]
    assert "down_payment =" in r["ai_rule"] and "Cash Down" in r["labels"]


def test_total_after_discount_and_down_payment_passes_the_total_check():
    from app.pipeline.validation import validate
    from app.schemas import ExtractedDocument, LineItem
    doc = ExtractedDocument(document_type="quotation", line_items=[LineItem(description="L3901", amount=30000)],
                            subtotal=30000, tax_total=1800, discount_total=2000, down_payment=5000, total=24800)
    assert not [i for i in validate(doc).issues if i.code == "total_mismatch"]
    doc.total = 23800
    assert any(i.code == "total_mismatch" and "down payment 5,000.00" in i.message for i in validate(doc).issues)


def test_attachments_keep_their_own_stock_and_serial():
    from app.pipeline.engines.llm import to_document
    d = to_document({"document_kind": "quote", "machines": [{
        "model": "KX040-5R1A", "base_price": 60967, "stock_number": "KX3335", "serial_number": "KBCDZ18CKS3E13335",
        "options": [{"code": "K7910A", "description": "Hyd Thumb", "price": 3528, "stock_number": "KTH677", "serial_number": "NSN"},
                    {"code": "312-10HA", "description": "Hex bit", "price": 850, "stock_number": "N", "serial_number": None},
                    {"code": "K7918A", "description": "Bucket 18in", "price": 1683, "stock_number": "LPA711", "serial_number": "2520711"}]}]})
    li = d.line_items[0]
    assert (li.stock_number, li.serial_number) == ("KX3335", "KBCDZ18CKS3E13335")
    assert [(o.stock_number, o.serial_number) for o in li.options] == [("KTH677", None), (None, None), ("LPA711", "2520711")]


def test_attachment_line_moved_under_its_machine_keeps_stock_and_serial():
    from app.pipeline.derive import tidy_items
    from app.schemas import ExtractedDocument, LineItem
    d = ExtractedDocument(line_items=[
        LineItem(model="KX040-5R3A", base_price=64400, amount=64400, stock_number="KBX697", serial_number="KBCDZ18CCS3M15697"),
        LineItem(model="K7910A", description="Hyd thumb", base_price=3600, amount=3600, stock_number="KBXTH7")])
    tidy_items(d)
    assert len(d.line_items) == 1 and d.line_items[0].options[0].stock_number == "KBXTH7"


def test_customer_address_is_the_billing_or_shipping_address_printed_first():
    from app.pipeline.address import customer_address

    text = ("Customer Name: CASTLEGATE BUILDING CORP Contact: AP BUNNY\n"
            "Billing Address: 5700 CASTLEGATE AVENUE Phone: 239-260-4600\n"
            "DAVIE Florida 33331 Email: payables@castlegate.example\n"
            "Shipping Address: 12 HARBOR ROAD\nNAPLES FL 34102\n")
    assert customer_address(text) == "5700 CASTLEGATE AVENUE, DAVIE Florida 33331"
    ship_first = "Ship To:\nSample Farms LLC\n12 Oak Rd\nColumbus, OH 43004\nBill To: 9 Elm St, Dayton OH 45402"
    assert customer_address(ship_first, "Sample Farms LLC") == "12 Oak Rd, Columbus, OH 43004"
    assert customer_address("Bill To: Sample Farms LLC\nQty Item Amount") is None


def test_bill_to_beside_another_column_keeps_only_the_address():
    from app.pipeline.address import customer_address

    text = ("Bill To: Invoice #: 9412792\nSample Tractor Co. - Accounts Payable Load #: 9412792\n"
            "226 Ga Hwy 24 W PO #: PO#\nWaynesboro, Georgia 30830 RD-KX057-5R1AP\nUnited States\n")
    assert customer_address(text, "Sample Tractor Co. - Accounts Payable") == "226 Ga Hwy 24 W, Waynesboro, Georgia 30830"
