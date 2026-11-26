import pytest

from app import settings_store, tuning
from app.pipeline import formulas
from app.pipeline.validation import validate
from app.schemas import ExtractedDocument, LineItem, Party


def _doc(**kw):
    base = dict(document_type="quotation", document_number="Q1", document_date="2026-01-05", currency="USD",
                vendor=Party(name="Ridge Tractor Inc"), line_items=[LineItem(description="L3901", amount=30000)],
                subtotal=30000, tax_total=1800, total=31800)
    return ExtractedDocument(**(base | kw))


def _codes(doc, data=None):
    with tuning.use(data):
        return {i.code: i.severity for i in validate(doc).issues}


def test_formula_parse_and_evaluate():
    f = formulas.parse("total = subtotal|line_sum + taxes - [down_payment]")
    vals = formulas.values(_doc(down_payment=5000, total=26800))
    assert formulas.evaluate(f, vals, 1.0)[:2] == (True, True)
    ran, ok, msg = formulas.evaluate(f, formulas.values(_doc(total=1)), 1.0)
    assert ran and not ok and msg.startswith("total 1.00 != subtotal 30,000.00 + taxes 1,800.00")
    assert formulas.evaluate(f, formulas.values(_doc(total=None)), 1.0)[0] is False  # nothing to compare
    for bad in ("total subtotal", "total = subtotl", "total = [subtotal", "a = b = c"):
        with pytest.raises(ValueError):
            formulas.parse(bad)


def test_defaults_are_the_checks_in_code():
    v = tuning.defaults()["validations"]
    assert v["checks"]["dealer_missing"] == {"enabled": True, "severity": "critical"}
    assert any(f["key"] == "total_mismatch" and "[down_payment]" in f["formula"] for f in v["formulas"])


def test_switch_off_change_severity_edit_and_add_checks():
    data = tuning.defaults()
    assert "total_mismatch" in _codes(_doc(total=40000), data)
    data["validations"]["checks"]["currency_missing"] = {"enabled": False, "severity": "warning"}
    data["validations"]["checks"]["date_missing"] = {"enabled": True, "severity": "critical"}
    data["validations"]["formulas"] = [f for f in data["validations"]["formulas"] if f["key"] != "total_mismatch"]
    data["validations"]["formulas"].append({"label": "Down payment under half", "formula": "down_payment <= 0.5 * total",
                                            "severity": "warning"})
    with pytest.raises(ValueError, match="Down payment under half"):
        tuning.clean(data)  # "0.5 * total" isn't a formula this understands
    data["validations"]["formulas"][-1]["formula"] = "down_payment <= total - down_payment"
    data = tuning.clean(data)
    codes = _codes(_doc(currency=None, document_date=None, total=40000, down_payment=30000), data)
    assert "currency" not in str(codes) and codes["missing"] == "critical"
    assert "total_mismatch" not in codes and codes["down_payment_under_half"] == "warning"


def test_old_versions_get_the_default_checks_and_unedited_formulas_follow_code():
    old = tuning.defaults()
    old.pop("validations")
    assert tuning.upgrade(old)["validations"] == tuning._default_validations()
    saved = tuning.clean(tuning.defaults())
    saved["builtin"]["formulas"]["total_mismatch"] = "total = subtotal"  # pretend the code's formula changed since
    for f in saved["validations"]["formulas"]:
        if f["key"] == "total_mismatch":
            f["formula"] = "total = subtotal"
    up = tuning.upgrade(saved)
    assert next(f for f in up["validations"]["formulas"] if f["key"] == "total_mismatch")["formula"] == \
        next(f for f in tuning.FORMULAS if f["key"] == "total_mismatch")["formula"]


def test_compare_shows_check_changes():
    a = tuning.defaults()
    b = tuning.clean(tuning.defaults())
    b["validations"]["checks"]["very_old"]["enabled"] = False
    b["validations"]["formulas"][0]["severity"] = "warning"
    changes = {c["key"]: c for c in settings_store.diff(a, b)}
    assert changes["very_old"]["before"] == "on, warning" and changes["very_old"]["after"] == "off, warning"
    assert changes["formulas"]["added"][0].endswith("(on, warning)")


def test_defaults_behave_as_before():
    # document number: warning on quotes / US paperwork, error otherwise
    assert _codes(_doc(document_number=None))["missing"] == "warning"
    assert _codes(_doc(document_number=None, document_type="invoice", currency="INR"))["missing"] == "error"
    # lines vs subtotal: lines, lines - discount, or lines + fees; not lines - discount + fees together
    assert "lines_vs_subtotal" not in _codes(_doc(subtotal=29000, discount_total=1000, total=30800))
    assert "lines_vs_subtotal" in _codes(_doc(subtotal=29500, discount_total=1000, other_charges=500, total=31300))
