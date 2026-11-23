"""Known-dealer list: recognise a dealer by web domain, letterhead phone or a mangled name; learn from approvals."""
from app.pipeline.dealers import KnownDealer, match

DEALERS = [KnownDealer("Pinecrest Kubota", phones=["5550101003"], domains=["pinecrestkubota.com"]),
           KnownDealer("Riverbend Tractor & Equipment", phones=["5550202148", "5550207225"], aliases=["Riverbend Tractor Co"])]


def test_match_by_domain_phone_and_name():
    logo_only = "Salesperson: Pat 6000 Example Ave\nIL OID ARCIOAISII Springfield\n555-010-1003 | PinecrestKubota.com\nQUOTE #: 1"
    assert match(DEALERS, logo_only, "Pinecrestkubotaea")[0].name == "Pinecrest Kubota"
    area_code_lost = "RIVERBEND\nP.O. Box 1\nPHONE: Springfield, (555) GA 30514\n020-2148 020-7225\n"
    assert match(DEALERS, area_code_lost, None) == (DEALERS[1], "phone number")
    assert match(DEALERS, "no letterhead here", "RIVERBEND TRACTOR CO.")[0] is DEALERS[1]
    assert match(DEALERS, "no letterhead here", "Some Other Dealer LLC") is None
    assert match([], "anything", "x") is None


def test_dealer_api_and_learning_from_approval(client_api=None):
    from fastapi.testclient import TestClient

    from app.api.main import app

    with TestClient(app) as c:
        r = c.put("/api/dealers", json={"name": "Pinecrest Kubota", "phones": ["(555) 010-1003"], "domains": ["www.PinecrestKubota.com"]})
        assert r.status_code == 200 and r.json()["phones"] == ["5550101003"] and r.json()["domains"] == ["pinecrestkubota.com"]
        assert any(d["name"] == "Pinecrest Kubota" for d in c.get("/api/dealers").json()["items"])


def test_printed_company_name_beats_a_phone_hit():
    from app.pipeline.dealers import apply
    from app.schemas import ExtractedDocument, Party

    freight = "Example Freight Lines Inc.\n1 Dock St\nBill To: Riverbend Tractor 555-020-2148\n"
    doc = ExtractedDocument(vendor=Party(name="Example Freight Lines Inc."))
    assert apply(doc, DEALERS, freight) is None and doc.vendor.name == "Example Freight Lines Inc."
    doc = ExtractedDocument(vendor=Party(name="Floridacoastea"))
    assert apply(doc, [KnownDealer("Florida Coast Equipment", domains=["floridacoasteq.com"])], "x\nFloridaCoastEq.com\n")
    assert doc.vendor.name == "Florida Coast Equipment"


def test_customer_read_as_dealer_is_replaced_by_the_letterhead_dealer():
    from app.pipeline.dealers import apply
    from app.schemas import ExtractedDocument, Party

    page = "Salesperson: Pat\n555-010-1003 | PinecrestKubota.com\nCustomer Name: SAMPLE LAWN CARE LLC Contact: Jo\n"
    doc = ExtractedDocument(vendor=Party(name="SAMPLE LAWN CARE LLC Contact:"))
    assert apply(doc, DEALERS, page) and doc.vendor.name == "Pinecrest Kubota"


def test_scanner_slips_in_dealer_names_still_match():
    known = [KnownDealer("PowerQuip"), KnownDealer("Riverbend Tractor & Equipment")]
    assert match(known, "", "POWERQUIR")[0].name == "PowerQuip"
    assert match(known, "", "Riverbend Tractor & Equipmnet")[0].name == "Riverbend Tractor & Equipment"
    assert match(known, "", "Rivertown Farm Supply") is None


def test_generic_words_alone_never_match_a_dealer():
    known = [KnownDealer("J & B Tractor Company Inc."), KnownDealer("Hagan's Outdoor Equipment"), KnownDealer("Capital Tractor")]
    assert match(known, "", "WILSON TRACTOR, INC.") is None
    assert match(known, "", "Plateau Truck & Tractor, LLC") is None
    assert match(known, "", "Power Machinery & Implement") is None
    assert match(known, "", "CAPITAL TRACTOR")[0].name == "Capital Tractor"
    assert match(known, "", "J&B Tractor Co")[0].name == "J & B Tractor Company Inc."


def test_options_heading_is_detected_only_when_printed():
    from app.pipeline.address import has_options_section

    assert has_options_section("Kubota SVL75-3 74.3 hp $74,500.00\nOPTIONS\nKubota H Hydraulic Coupler")
    assert has_options_section("Machine\nOptional Equipment:\n74 in bucket")
    assert not has_options_section("1 R640R41 WHEEL LOADER $85,736.57\n1 K7174 74 GENERAL PURPOSE BUCKET $3,863.22")
    assert not has_options_section("High flow option available in cab model only")
