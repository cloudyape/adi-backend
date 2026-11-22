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

from app.config import get_settings
from app.pipeline.engines.azure_di import AzureHighResFallback, AzureInvoiceEngine, AzureReadRulesEngine
from app.pipeline.engines.base import Engine, EngineResult, EngineUnavailable
from app.pipeline.engines.llm import AzureOpenAIEngine
from app.pipeline.engines.rules import LocalOcrRulesEngine, RulesEngine
from app.pipeline import dealers as dealer_registry
from app.pipeline.derive import derive
from app.pipeline.preprocess import DocumentContext
from app.pipeline.validation import Issue, ValidationReport, validate
from app.schemas import Complexity, DocType

log = logging.getLogger(__name__)

START_TIER = {Complexity.EASY: 1, Complexity.MEDIUM: 2, Complexity.DIFFICULT: 4}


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


def _key(number: str) -> str:
    return "".join(ch for ch in number.upper() if ch.isalnum())


class Orchestrator:
    def __init__(self, ladder: list[Engine] | None = None):
        self.ladder = sorted(ladder or default_ladder(), key=lambda e: e.tier)

    def run(self, ctx: DocumentContext, complexity: Complexity, doc_type: DocType | None) -> Outcome:
        settings = get_settings()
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
        for engine in (e for e in self.ladder if e.tier >= start and e.name not in skip):
            if outcome.total_cost >= settings.max_cost_per_document_usd:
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
        if outcome.accepted:
            self._cross_check(ctx, doc_type, outcome)
        return outcome

    def _cross_check(self, ctx: DocumentContext, doc_type: DocType | None, outcome: Outcome) -> None:
        """Second opinion before auto-accepting a multi-page result from the rules / OCR tiers.

        Multi-page segments are where a missed split hides: the rules read the first document's numbers,
        they add up, and the merged pages pass validation. The LLM reads the whole thing; if it disagrees
        on the total or the quote number, or says the pages hold several documents, a person checks it.
        """
        settings = get_settings()
        best = outcome.best
        if (settings.cross_check_min_pages <= 0 or ctx.page_count < settings.cross_check_min_pages
                or best.engine == AzureOpenAIEngine.name):
            return
        llm = next((e for e in self.ladder if e.name == AzureOpenAIEngine.name), None)
        if llm is None or not llm.available() or outcome.total_cost >= settings.max_cost_per_document_usd:
            return
        check = self._attempt(llm, ctx, doc_type)
        check.error = ("cross-check; " + check.error) if check.error else "cross-check"
        outcome.attempts.append(check)
        if check.result is None:
            return  # the second opinion failed to run: keep the first result rather than block on an outage
        mine, theirs = best.result.document, check.result.document
        problems = [i.message for i in check.validation.issues if i.code in ("several_documents", "not_a_quote")]
        if mine.total is not None and theirs.total is not None and abs(mine.total - theirs.total) > settings.amount_tolerance:
            problems.append(f"engines disagree on the total: {best.engine} read {mine.total:,.2f}, "
                            f"{check.engine} read {theirs.total:,.2f}")
        if mine.document_number and theirs.document_number and _key(mine.document_number) != _key(theirs.document_number):
            problems.append(f"engines disagree on the quote number: {mine.document_number} vs {theirs.document_number}")
        if problems:
            outcome.accepted = False
            best.validation.passed = False
            best.validation.issues.extend(Issue("cross_check", "disagreement", p, "error") for p in problems)

    def _attempt(self, engine: Engine, ctx: DocumentContext, doc_type: DocType | None) -> Attempt:
        t0 = time.monotonic()
        attempt = Attempt(engine.name, engine.tier, 0)
        try:
            result = engine.extract(ctx, doc_type)
            if doc_type and result.document.document_type == DocType.OTHER:
                result.document.document_type = doc_type
            if ctx.cache.get("dealers"):  # known-dealer list: fix logo / OCR-mangled dealer names
                first = ctx.cache.get("azure_text") or (ctx.pages[0].text if ctx.pages else "")
                if note := dealer_registry.apply(result.document, ctx.cache["dealers"], first):
                    result.warnings.append(note)
            result.warnings.extend(derive(result.document))
            attempt.result = result
            attempt.validation = validate(result.document, result.engine_confidence, result.issues)
        except EngineUnavailable as exc:
            attempt.error, attempt.skipped = str(exc), True
        except Exception as exc:  # noqa: BLE001 - any engine failure means escalate
            log.exception("engine %s failed on %s", engine.name, ctx.filename)
            attempt.error = f"{type(exc).__name__}: {exc}"
        attempt.duration_ms = int((time.monotonic() - t0) * 1000)
        return attempt
