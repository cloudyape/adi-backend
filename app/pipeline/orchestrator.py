"""Adaptive extraction orchestration.

    EASY       -> tier 1 rules on the text layer               (free)
    MEDIUM     -> tier 2 local Tesseract OCR + rules            (free)
                  tier 3 Azure DI prebuilt-read OCR + rules     (cheapest Azure call)
    DIFFICULT  -> tier 4 Azure OpenAI over the OCR text (+ page images for scans / handwriting)
                  tier 5 Azure DI prebuilt-invoice              (fields + line items)
    any failure-> next tier up ... tier 6 prebuilt-invoice + high-resolution OCR, merged with earlier attempts
    still failing -> best attempt goes to human review

Pure logic, no database: returns every attempt so the caller can persist the audit trail.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from app import tuning
from app.pipeline.engines.azure_di import AzureHighResFallback, AzureInvoiceEngine, AzureReadRulesEngine
from app.pipeline.engines.base import Engine, EngineResult, EngineUnavailable
from app.pipeline.engines.llm import AzureOpenAIEngine
from app.pipeline.engines.rules import LocalOcrRulesEngine, RulesEngine
from app.pipeline import dealers as dealer_registry
from app.pipeline.address import customer_address, customer_state, has_options_section
from app.pipeline.parties import fill_identifiers, fix_bill_to
from app.pipeline.engines.us_quote import is_us
from app.pipeline import custom, pricing
from app.pipeline.derive import derive
from app.pipeline.preprocess import DocumentContext
from app.pipeline.validation import Issue, ValidationReport, validate
from app.schemas import Complexity, DocType

log = logging.getLogger(__name__)

START_TIER = {Complexity.EASY: 1, Complexity.MEDIUM: 2, Complexity.DIFFICULT: 4}

def finish(doc, ctx: DocumentContext) -> list[str]:
    """The steps every engine's result goes through, whatever read it: parties, identifiers, the known-dealer
    list, the customer's address and state, derived amounts and the custom / built-in extra fields."""
    warnings: list[str] = []
    text = ctx.cache.get("azure_text") or ctx.text
    if note := fix_bill_to(doc, text):
        warnings.append(note)
    warnings.extend(fill_identifiers(doc, text))
    if ctx.cache.get("dealers"):  # known-dealer list: fix logo / OCR-mangled dealer names
        first = ctx.cache.get("azure_text") or (ctx.pages[0].text if ctx.pages else "")
        if note := dealer_registry.apply(doc, ctx.cache["dealers"], first):
            warnings.append(note)
    doc.has_options_section = has_options_section(text)
    if addr := customer_address(text, doc.buyer.name):
        doc.buyer.address = addr  # the Billing / Shipping address printed first
    if not doc.buyer.state:
        doc.buyer.state = customer_state(text, doc.buyer.name)
    warnings.extend(derive(doc))
    custom.fill(doc, text, dayfirst=not is_us(ctx.text))
    try:
        pricing.enrich(doc, text)
    except Exception as exc:  # noqa: BLE001 - the client's pricing fields never fail an extraction
        warnings.append(f"pricing fields not filled: {exc}")
    return warnings


@dataclass
class Attempt:
    engine: str
    tier: int
    duration_ms: int
    result: EngineResult | None = None
    validation: ValidationReport | None = None
    error: str | None = None
    skipped: bool = False

    @property
    def score(self) -> float:
        return self.validation.score if self.validation else -1.0

    @property
    def cost(self) -> float:
        return self.result.cost_usd if self.result else 0.0


@dataclass
class Outcome:
    attempts: list[Attempt] = field(default_factory=list)
    best: Attempt | None = None
    accepted: bool = False

    @property
    def total_cost(self) -> float:
        return round(sum(a.cost for a in self.attempts), 6)


def default_ladder() -> list[Engine]:
    return [RulesEngine(), LocalOcrRulesEngine(), AzureReadRulesEngine(), AzureOpenAIEngine(), AzureInvoiceEngine(),
            AzureHighResFallback()]


# What the progress bar says while each engine runs
STAGES = {
    "rules": ("Reading prices and totals", 35), "local_ocr": ("Scanning the page (OCR)", 45),
    "azure_read": ("Scanning the page (Azure OCR)", 55), "azure_openai": ("AI reading the quote", 70),
    "azure_invoice": ("Azure invoice model", 80), "azure_invoice_highres": ("High-resolution scan", 88),
}


def _squash(name: str | None) -> str:
    return "".join(ch for ch in (name or "").lower() if ch.isalpha())


def _key(number: str) -> str:
    return "".join(ch for ch in number.upper() if ch.isalnum())


def _main_model(doc):
    machines = [li for li in doc.line_items if li.model and li.base_price]
    return max(machines, key=lambda li: li.base_price, default=None)


def disagreements(best: "Attempt", check: "Attempt", tol: float) -> list[str]:
    mine, theirs = best.result.document, check.result.document
    a, b = best.engine, check.engine
    out = [i.message for i in check.validation.issues if i.code in ("several_documents", "not_a_quote")] \
        if check.validation else []
    computed = any("no grand total printed" in w for r in (best.result, check.result) for w in r.warnings)
    # 0 / missing = no reading, not a disagreement; a calculated total is not a second reading of a printed one
    if mine.total and theirs.total and not computed and abs(mine.total - theirs.total) > tol:
        out.append(f"engines disagree on the total: {a} read {mine.total:,.2f}, {b} read {theirs.total:,.2f}")
    if mine.document_number and theirs.document_number and _key(mine.document_number) != _key(theirs.document_number):
        out.append(f"engines disagree on the quote number: {mine.document_number} vs {theirs.document_number}")
    ma, mb = _main_model(mine), _main_model(theirs)
    if ma and mb:
        ka, kb = _key(ma.model), _key(mb.model)
        stocks = {_key(li.stock_number) for d in (mine, theirs) for li in d.line_items if li.stock_number}
        if ka in stocks or kb in stocks:
            pass  # one engine took the dealer stock number ("KX1725") for the model
        elif not (ka.startswith(kb) or kb.startswith(ka)):
            out.append(f"engines disagree on the model: {ma.model} vs {mb.model}")
        elif ma.base_price and mb.base_price and abs(ma.base_price - mb.base_price) > tol and not any(
                # one read gave the list price, the other the price after the printed discount
                d is not None and abs(abs(ma.base_price - mb.base_price) - d) <= tol
                for d in (mine.discount_total, theirs.discount_total)) and not any(
                m is not None and abs(m - other) <= tol
                for m, other in ((ma.msrp, mb.base_price), (mb.msrp, ma.base_price))):
            out.append(f"engines disagree on the machine price: {ma.base_price:,.2f} vs {mb.base_price:,.2f}")
    return out


class Orchestrator:
    def __init__(self, ladder: list[Engine] | None = None):
        self.ladder = sorted(ladder or default_ladder(), key=lambda e: e.tier)

    def run(self, ctx: DocumentContext, complexity: Complexity, doc_type: DocType | None) -> Outcome:
        start = START_TIER[complexity]
        # A doc with no text at all can't be handled by the rules engine regardless of score.
        if start == 1 and not ctx.has_usable_text:
            start = 2
        reuse_azure = bool(ctx.cache.get("text_from_azure"))
        if reuse_azure:
            # The pages were already read by Azure when the packet was split: run the rules on that text and
            # go straight to the LLM; local OCR and a second Azure Read would only re-read the same pages.
            start = 1
            ctx.cache.setdefault("azure_text", ctx.text)
        outcome = Outcome()

        skip = {"local_ocr", "azure_read"} if reuse_azure else set()
        if is_us(ctx.cache.get("azure_text") or ctx.text):
            # Azure's prebuilt invoice model reads US dealer quotes poorly (base price and model wrong far more often
            # than right in evaluation): a quote the LLM can't settle goes to a person instead.
            skip |= {"azure_invoice", "azure_invoice_highres"}
        for engine in (e for e in self.ladder if e.tier >= start and e.name not in skip):
            if outcome.total_cost >= tuning.number("max_cost_per_document_usd"):
                log.warning("cost cap reached for %s, stopping escalation", ctx.filename)
                break
            if not engine.available():
                outcome.attempts.append(Attempt(engine.name, engine.tier, 0, error="engine not configured", skipped=True))
                continue
            if hasattr(engine, "previous_results"):  # fallback merges what earlier tiers found, best first
                ranked = sorted((a for a in outcome.attempts if a.result), key=lambda a: a.score, reverse=True)
                engine.previous_results = [a.result.document for a in ranked]

            attempt = self._attempt(engine, ctx, doc_type)
            outcome.attempts.append(attempt)

            if attempt.validation and (outcome.best is None or attempt.score > outcome.best.score):
                outcome.best = attempt
            if attempt.validation and attempt.validation.passed:
                outcome.accepted = True
                outcome.best = attempt
                break
        if not outcome.accepted and outcome.best is not None:
            # Nothing passed: show the reviewer the LLM's reading unless another engine scored clearly higher.
            # Rules and OCR fail in ugly ways (totals rows as items, a label as the buyer); the LLM read the page.
            llm = [a for a in outcome.attempts if a.engine == "azure_openai" and a.validation and a.result]
            if llm and llm[-1].score >= outcome.best.score - 0.1:
                outcome.best = llm[-1]
            self._borrow_lines(outcome)
        if outcome.accepted:
            self._cross_check(ctx, doc_type, outcome)
        return outcome

    @staticmethod
    def _borrow_lines(outcome: Outcome) -> None:
        """The reading shown for review has no quote lines but another reader found some: show those lines
        (and that reader's totals where this one has none) rather than an empty quote."""
        best = outcome.best
        doc = best.result.document
        if doc.line_items:
            return
        donors = sorted((a for a in outcome.attempts if a is not best and a.result and a.validation
                         and a.result.document.line_items), key=lambda a: a.score, reverse=True)
        if not donors:
            return
        other = donors[0].result.document
        doc.line_items = [li.model_copy(deep=True) for li in other.line_items]
        for f in ("subtotal", "total", "tax_total", "discount_total", "other_charges"):
            if getattr(doc, f) is None and getattr(other, f) is not None:
                setattr(doc, f, getattr(other, f))
        best.result.warnings.append(f"quote lines taken from the {donors[0].engine} reading")
        best.validation = validate(doc, best.result.engine_confidence, best.result.issues)

    def _cross_check(self, ctx: DocumentContext, doc_type: DocType | None, outcome: Outcome) -> None:
        """Two independent reads must agree before a quote is auto-accepted.

        A result from the rules / OCR tiers is re-read by the LLM; a result from the LLM is compared with what
        the rules read, when the rules got that far. They must agree on the total, the quote number, the main
        machine model and its price. Any disagreement - or the LLM saying the pages hold several documents or
        aren't a quote (a missed split, a finance contract) - sends the quote to a person with both values.
        """
        best = outcome.best
        if tuning.number("cross_check_min_pages") <= 0 or ctx.page_count < tuning.number("cross_check_min_pages"):
            return
        if best.engine == AzureOpenAIEngine.name:
            # second opinion = the rules' own reading, when they produced the key fields
            others = [a for a in outcome.attempts if a is not best and a.result and a.engine != AzureOpenAIEngine.name
                      and a.result.document.total is not None and _main_model(a.result.document)]
            if not others:
                return
            check = max(others, key=lambda a: a.score)
        else:
            llm = next((e for e in self.ladder if e.name == AzureOpenAIEngine.name), None)
            if llm is None or not llm.available() or outcome.total_cost >= tuning.number("max_cost_per_document_usd"):
                return
            ctx.cache["second_check"] = True
            try:
                check = self._attempt(llm, ctx, doc_type)
            finally:
                ctx.cache.pop("second_check", None)
            check.error = ("cross-check; " + check.error) if check.error else "cross-check"
            outcome.attempts.append(check)
            if check.result is None:
                return  # the second opinion failed to run: keep the first result rather than block on an outage
        problems = disagreements(best, check, tuning.number("amount_tolerance"))
        if not problems and check.engine == AzureOpenAIEngine.name:
            # Both reads agree on the numbers. The rules often read the dealer from a web address or glued
            # letterhead text ("Rjvequipment"); the LLM reads the printed name, so its spelling wins.
            # The same goes for the customer and both parties' address, phone, email and website: the rules
            # glue the customer's name onto the dealer's ("STEVEN ROGER KEEBLE BESHEARS TRACTOR") or miss them.
            doc, other = best.result.document, check.result.document
            for role, title in (("vendor", "dealer"), ("buyer", "customer")):
                mine, theirs = getattr(doc, role), getattr(other, role)
                if mine.name and theirs.name and theirs.name != mine.name:
                    best.result.warnings.append(f"{title} name '{mine.name}' read as '{theirs.name}' by the second read")
                merged = theirs.model_copy() if theirs.name else mine.model_copy()
                for f in type(mine).model_fields:  # keep what only the first read found
                    if getattr(merged, f) in (None, "") and getattr(mine, f) not in (None, ""):
                        setattr(merged, f, getattr(mine, f))
                setattr(doc, role, merged)
            machines = [li for li in doc.line_items if li.model]
            theirs_m = [li for li in other.line_items if li.model]
            if len(machines) == 1 and len(theirs_m) == 1:
                for f in ("stock_number", "serial_number"):
                    if not getattr(machines[0], f) and getattr(theirs_m[0], f):
                        setattr(machines[0], f, getattr(theirs_m[0], f))
        if problems:
            outcome.accepted = False
            best.validation.passed = False
            best.validation.issues.extend(Issue("cross_check", "disagreement", p, "error") for p in problems)

    def _attempt(self, engine: Engine, ctx: DocumentContext, doc_type: DocType | None) -> Attempt:
        if (report := ctx.cache.get("progress")) and engine.name in STAGES:
            report(*(("Second check: reading it again independently", 85) if ctx.cache.get("second_check")
                     else STAGES[engine.name]))
        t0 = time.monotonic()
        attempt = Attempt(engine.name, engine.tier, 0)
        try:
            result = engine.extract(ctx, doc_type)
            if doc_type and result.document.document_type == DocType.OTHER:
                result.document.document_type = doc_type
            result.warnings.extend(finish(result.document, ctx))
            attempt.result = result
            attempt.validation = validate(result.document, result.engine_confidence, result.issues)
        except EngineUnavailable as exc:
            attempt.error, attempt.skipped = str(exc), True
        except Exception as exc:  # noqa: BLE001 - any engine failure means escalate
            log.exception("engine %s failed on %s", engine.name, ctx.filename)
            attempt.error = f"{type(exc).__name__}: {exc}"
        attempt.duration_ms = int((time.monotonic() - t0) * 1000)
        return attempt
