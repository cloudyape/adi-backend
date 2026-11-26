"""Validation: does an extraction add up?

Engines can be confidently wrong, so acceptance is decided by independent checks, not by the
engine's self-reported confidence alone: completeness, formats, GSTIN checksums, line arithmetic,
subtotal/tax/total reconciliation, and GST consistency.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

from app import tuning
from app.pipeline import formulas
from app.pipeline.derive import line_basis
from app.pipeline.normalize import GSTIN_RE, gstin_checksum_ok, is_iso_date
from app.schemas import FINANCIAL_TYPES, DocType, ExtractedDocument

PENALTY = {"critical": 0.25, "error": 0.12, "warning": 0.04}


@dataclass
class Issue:
    field: str
    code: str
    message: str
    severity: str  # critical | error | warning


@dataclass
class ValidationReport:
    score: float
    passed: bool
    issues: list[Issue] = field(default_factory=list)
    checks_run: int = 0

    @property
    def critical(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "critical"]

    def messages(self) -> list[str]:
        return [f"[{i.severity}] {i.field}: {i.message}" for i in self.issues]

    def to_dict(self) -> dict:
        return {"score": self.score, "passed": self.passed, "checks_run": self.checks_run, "issues": [asdict(i) for i in self.issues]}


TOTALS_LABEL = tuning.pattern(
    "totals_label", "Total labels", "Labels of total and tax rows. A line item that reads like one of these is flagged as a totals row.",
    r"^(sales\s+)?(price\s+)?(",
    [r"sub\s*-?\s*total", r"total", r"grand\s+total", r"sales\s+(price\s+)?total", r"sales\s+tax", r"tax", r"balance(\s+due)?",
     r"amount\s+due", r"selling\s+price\s+net", r"trade\s+(payoff|allowance)"], r")\b.*$", re.I)


C = tuning.register_check
C("not_financial", "It's a quote or other sales document", "Completeness", "critical")
C("dealer_missing", "Dealer name is present", "Completeness", "critical")
C("total_missing", "Grand total is present", "Completeness", "critical")
C("number_missing", "Document number is present", "Completeness", "auto",
  "auto = a warning on quotes and US paperwork (often printed without a number), an error otherwise.")
C("date_missing", "Document date is present", "Completeness", "error")
C("lines_missing", "The quote has lines", "Completeness", "error")
C("currency_missing", "Currency is present", "Completeness", "warning")
C("bad_date", "Dates are real dates", "Dates", "error")
C("future_date", "Document date isn't in the future", "Dates", "error")
C("very_old", "Document date isn't over 5 years old", "Dates", "warning")
C("due_before_issue", "Due date isn't before the document date", "Dates", "error")
C("dealer_is_customer", "Dealer and customer are different", "Dealer name", "critical")
C("dealer_name_shape", "Dealer name looks like a company", "Dealer name", "critical",
  "Not a table header, a label (Bill To, Quoted by…), equipment text, a date or a sentence.")
C("negative_amounts", "Subtotal, tax and total aren't negative", "Amounts", "error")
C("total_as_item", "No totals row read as a quote line", "Quote lines", "error")
C("line_math", "Each line: quantity x price - discount = amount", "Quote lines", "error",
  "After two failing lines the rest are only warnings.")
C("base_plus_options", "Machine: base price + options = unit price", "Quote lines", "warning")
C("margin_range", "Margin % is between 0 and 100", "Margin", "error")
C("margin_negative", "Margin amount isn't negative", "Margin", "error")
C("margin_mismatch", "Margin amount matches margin %", "Margin", "warning")
C("gstin", "GSTINs are valid and different", "India GST", "error")
C("gst_consistency", "CGST/SGST/IGST are used consistently", "India GST", "warning")

F = tuning.register_formula
F("lines_vs_subtotal", "Quote lines add up to the subtotal",
  "subtotal = line_sum or subtotal = line_sum - discount_total or subtotal = line_sum + fees", "error",
  "Runs when every line has an amount.")
F("total_mismatch", "Total adds up",
  "total = subtotal|line_sum + taxes + shipping + round_off + [fees] - [trade_in] - [discount_total] - [down_payment]",
  "critical", "Values in [ ] may or may not be counted in the printed total.")
F("tax_components", "GST parts add up to the tax total", "tax_total = gst", "error")
F("margin_exceeds_total", "Margin isn't larger than the total", "margin_amount <= total", "error")


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= max(tol, abs(b) * 0.002)


def _check_margin(check, where: str, amount: float | None, percent: float | None, bases: list[float], tol: float) -> None:
    prefix = "" if where == "quote" else f"{where}."
    if percent is not None:
        check(0 <= percent < 100, f"{prefix}margin_percent", "margin_range", f"margin {percent}% is outside 0-100%", "margin_range")
    if amount is not None:
        check(amount >= 0, f"{prefix}margin_amount", "margin_negative", "margin amount is negative", "margin_negative")
    if amount is not None and percent is not None and bases:
        ok = any(_close(b * percent / 100, amount, max(tol, 0.01 * amount)) for b in bases)
        check(ok, f"{prefix}margin_percent", "margin_mismatch",
              f"margin {amount:.2f} is not {percent}% of the price ({', '.join(f'{b:.2f}' for b in bases)})", "margin_mismatch")


def validate(doc: ExtractedDocument, engine_confidence: float = 0.5,
             extra: list[tuple[str, str, str, str]] | None = None) -> ValidationReport:
    tol = tuning.number("amount_tolerance")
    issues: list[Issue] = []
    checks = 0

    def check(ok: bool, fld: str, code: str, msg: str, key: str, sev: str | None = None) -> None:
        """`key`: the check's setting (switched off = not run, severity); None = always run with `sev`."""
        nonlocal checks
        if key is not None:
            on, setting = tuning.check_setting(key)
            if not on:
                return
            sev = sev or setting
            if sev == "auto":  # document number: US dealer paperwork often has none, and a reviewer can't invent one
                sev = "warning" if doc.document_type == DocType.QUOTATION or (doc.currency or "").upper() == "USD" else "error"
        checks += 1
        if not ok:
            issues.append(Issue(fld, code, msg, sev))

    # ---- completeness ----
    check(doc.document_type in FINANCIAL_TYPES, "document_type", "not_financial", f"type is '{doc.document_type}'", "not_financial")
    check(bool(doc.vendor.name), "vendor.name", "missing", "dealer name missing", "dealer_missing")
    check(doc.total is not None, "total", "missing", "grand total missing", "total_missing")
    check(bool(doc.document_number), "document_number", "missing", "document number missing", "number_missing")
    check(bool(doc.document_date), "document_date", "missing", "document date missing", "date_missing")
    check(bool(doc.line_items), "line_items", "missing", "no line items", "lines_missing")
    check(bool(doc.currency), "currency", "missing", "currency missing", "currency_missing")

    # ---- formats / plausibility ----
    for name in ("document_date", "due_date", "valid_until"):
        val = getattr(doc, name)
        if val:
            check(is_iso_date(val), name, "bad_date", f"'{val}' is not a valid YYYY-MM-DD date", "bad_date")
    if is_iso_date(doc.document_date):
        d = date.fromisoformat(doc.document_date)
        check(d <= date.today() + timedelta(days=2), "document_date", "future", f"{d} is in the future", "future_date")
        check(d >= date.today() - timedelta(days=365 * 5), "document_date", "very_old", f"{d} is over 5 years old", "very_old")
        if is_iso_date(doc.due_date):
            check(date.fromisoformat(doc.due_date) >= d, "due_date", "before_issue", "due date is before document date", "due_before_issue")
    if doc.vendor.name:
        vn = doc.vendor.name.strip().lower()
        check(vn != (doc.buyer.name or "").strip().lower(), "vendor.name", "same_as_buyer", "dealer name equals customer name", "dealer_is_customer")
        check(sum(h in vn for h in ("description", "qty", "rate", "amount", "price")) < 2, "vendor.name", "looks_like_header",
              f"dealer name '{doc.vendor.name}' looks like a table header", "dealer_name_shape")
        check(bool(re.search(r"[a-z]{3}", vn)) and not re.search(r"\d{1,2}/\d{1,2}/\d{2,4}|\bdate\b|:\s*\d", vn)
              and not re.match(r"^[\W\d]", vn) and len(vn) <= 70, "vendor.name", "not_a_name",
              f"dealer name '{doc.vendor.name}' doesn't look like a company name", "dealer_name_shape")
        check(not re.search(r"\b(seat|cab|rops|fops|tracks?|hydraulic|coupler|bucket|ride|heated|warranty|tile)\b", vn)
              or bool(re.search(r"\b(inc|llc|co|company|equipment|tractors?|sales|supply)\b", vn)), "vendor.name",
              "looks_like_spec", f"dealer name '{doc.vendor.name}' looks like equipment text", "dealer_name_shape")
        check(not re.search(r"(quoted\s+by|^\s*for\s*:|ship\s+to|bill\s+to|remit|^\s*page\b|^\s*www\.|@|prepared\s+by)", vn),
              "vendor.name", "looks_like_label", f"dealer name '{doc.vendor.name}' looks like a label, not a company", "dealer_name_shape")
    for party in ("vendor", "buyer"):
        g = getattr(doc, party).gstin
        if g:
            g = g.replace(" ", "").upper()
            check(bool(GSTIN_RE.fullmatch(g)), f"{party}.gstin", "bad_format", f"'{g}' is not a GSTIN", "gstin")
            if GSTIN_RE.fullmatch(g):
                check(gstin_checksum_ok(g), f"{party}.gstin", "bad_checksum", f"'{g}' fails GSTIN checksum (likely misread)", "gstin")
    if doc.vendor.gstin and doc.buyer.gstin:
        check(doc.vendor.gstin != doc.buyer.gstin, "buyer.gstin", "same_as_vendor", "buyer GSTIN equals vendor GSTIN", "gstin")
    for name in ("total", "subtotal", "tax_total"):
        v = getattr(doc, name)
        if v is not None:
            check(v >= 0 or doc.document_type == DocType.CREDIT_NOTE, name, "negative", f"{name} is negative", "negative_amounts")

    # A totals row is not an item ("Sales Price Total", "Subtotal", "Sales Tax") - a sign the table was misread
    for i, li in enumerate(doc.line_items):
        label = (li.description or "").strip()
        check(not (not li.model and TOTALS_LABEL.match(label)), f"line_items[{i}].description", "total_as_item",
              f"line '{label}' is a totals row, not an item", "total_as_item")

    # ---- line arithmetic ----
    bad_lines = 0
    for i, li in enumerate(doc.line_items):
        if li.quantity is not None and li.unit_price is not None and li.amount is not None:
            expected = li.quantity * li.unit_price - (li.discount or 0)
            # Some vendors print tax-inclusive line amounts
            incl = expected * (1 + (li.tax_rate or 0) / 100)
            opts = sum(o.price or 0 for o in li.options)  # the line's amount can include its attachments
            ok = _close(expected, li.amount, tol) or _close(li.quantity * li.unit_price, li.amount, tol) or (li.tax_rate and _close(incl, li.amount, tol)) \
                or (opts and _close(li.quantity * (li.unit_price + opts) - (li.discount or 0), li.amount, tol))
            check(bool(ok), f"line_items[{i}].amount", "line_math", f"{li.quantity} x {li.unit_price} - {li.discount or 0} != {li.amount}", "line_math", None if bad_lines < 2 else "warning")
            bad_lines += 0 if ok else 1

    # ---- formula checks (settings page) ----
    vals = formulas.values(doc)
    for f in tuning.formula_checks():
        if not f.get("enabled", True):
            continue
        try:
            parsed = formulas.parse_any(f["formula"])
        except ValueError:
            continue  # saving refuses a bad formula; an old one that no longer parses is skipped
        ran, ok, msg = formulas.evaluate_any(parsed, vals, tol)
        if ran:
            check(ok, parsed[0].left[0].names[0], f["key"], f"{f['label']}: {msg}" if msg else "", None, f["severity"])

    # ---- dealer quote: base price + options, margin ----
    for i, li in enumerate(doc.line_items):
        if li.base_price is not None and li.unit_price is not None and li.options and all(o.price is not None for o in li.options):
            expected = li.base_price + sum(o.price for o in li.options)
            ok = _close(expected, li.unit_price, tol) or _close(li.base_price, li.unit_price, tol)
            check(ok, f"line_items[{i}].base_price", "base_plus_options",
                  f"base price {li.base_price:.2f} + options {expected - li.base_price:.2f} != unit price {li.unit_price:.2f}", "base_plus_options")
        _check_margin(check, f"line_items[{i}]", li.margin_amount, li.margin_percent,
                      [b for b in (line_basis(li), li.base_price, li.amount) if b], tol)
    line_bases = [line_basis(li) for li in doc.line_items]
    quote_bases = [b for b in (sum(line_bases) if line_bases and all(line_bases) else None, doc.subtotal, doc.total) if b]
    _check_margin(check, "quote", doc.margin_amount, doc.margin_percent, quote_bases, tol)

    # ---- GST consistency ----
    if doc.cgst is not None or doc.sgst is not None:
        check(doc.cgst is not None and doc.sgst is not None and _close(doc.cgst, doc.sgst, tol), "sgst", "cgst_sgst", "CGST and SGST should be equal", "gst_consistency")
        check(not doc.igst, "igst", "mixed_gst", "both IGST and CGST/SGST charged", "gst_consistency")
    vg, bg = doc.vendor.gstin, doc.buyer.gstin
    if vg and bg and len(vg) >= 2 and len(bg) >= 2 and (doc.cgst or doc.sgst or doc.igst):
        same_state = vg[:2] == bg[:2]
        check(bool(doc.cgst or doc.sgst) == same_state, "igst", "place_of_supply",
              "intra-state supply should use CGST+SGST; inter-state should use IGST", "gst_consistency")

    for f in tuning.custom_fields():  # custom fields marked required on the settings page
        if not f.get("required"):
            continue
        if f.get("level") == "line":
            for i, li in enumerate(doc.line_items):
                if li.model:
                    check(li.custom_fields.get(f["key"]) is not None, f"line_items[{i}].custom_fields.{f['key']}", "missing",
                          f"{f['label']} is missing for {li.model}", None, "error")
        else:
            check(doc.custom_fields.get(f["key"]) is not None, f"custom_fields.{f['key']}", "missing",
                  f"{f['label']} is missing", None, "error")

    for fld, code, msg, sev in extra or []:  # engine-reported problems, e.g. values not found in the source text
        check(False, fld, code, msg, None, sev)

    penalty = sum(PENALTY[i.severity] for i in issues)
    validation_score = max(0.0, 1.0 - penalty)
    score = round(0.8 * validation_score + 0.2 * engine_confidence, 3)
    # Auto-accept only clean results: any critical or error issue means escalate (or human review).
    passed = not any(i.severity in ("critical", "error") for i in issues) and score >= tuning.number("accept_confidence")
    return ValidationReport(score=score, passed=passed, issues=issues, checks_run=checks)
