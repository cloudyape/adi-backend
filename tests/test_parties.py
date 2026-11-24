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
