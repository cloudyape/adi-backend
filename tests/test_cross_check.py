"""Second opinion: a multi-page rules result is only auto-accepted when the LLM agrees with it."""
from app.pipeline.engines.base import EngineResult
from app.pipeline.engines.llm import AzureOpenAIEngine
from app.pipeline.orchestrator import Orchestrator
from app.pipeline.preprocess import DocumentContext, PageInfo
from app.schemas import Complexity, DocType, ExtractedDocument, LineItem, Party


def quote(total, number="Q-1001"):
    return ExtractedDocument(document_type=DocType.QUOTATION, document_number=number, document_date="2026-03-01",
                             currency="USD", vendor=Party(name="Pinecrest Kubota"), buyer=Party(name="Sample Farms"),
                             line_items=[LineItem(description="SVL75", model="SVL75", quantity=1, unit_price=total, amount=total)],
                             subtotal=total, total=total)


class Fake:
    def __init__(self, name, tier, doc, issues=()):
        self.name, self.tier, self.doc, self.issues, self.calls = name, tier, doc, list(issues), 0

    def available(self):
        return True

    def extract(self, ctx, hint=None):
        self.calls += 1
        return EngineResult(document=self.doc.model_copy(deep=True), engine_confidence=0.9, issues=list(self.issues))


def ctx(pages):
    return DocumentContext(path=None, mime_type="application/pdf", filename="q.pdf",
                           pages=[PageInfo(i + 1, "x" * 100, "text_layer") for i in range(pages)])


def run(pages, llm_doc, issues=()):
    rules = Fake("rules", 1, quote(70000))
    llm = Fake(AzureOpenAIEngine.name, 4, llm_doc, issues)
    out = Orchestrator([rules, llm]).run(ctx(pages), Complexity.EASY, DocType.QUOTATION)
    return out, llm


def test_single_page_rules_result_needs_no_second_opinion():
    out, llm = run(1, quote(99999))
    assert out.accepted and llm.calls == 0


def test_agreeing_second_opinion_keeps_the_result():
    out, llm = run(3, quote(70000))
    assert out.accepted and llm.calls == 1 and out.best.engine == "rules"


def test_disagreement_or_merged_documents_go_to_review():
    out, _ = run(3, quote(77380))
    assert not out.accepted and any("disagree on the total" in i.message for i in out.best.validation.issues)
    out, _ = run(3, quote(70000), [("document", "several_documents", "these pages seem to hold more than one document", "error")])
    assert not out.accepted and any("more than one document" in i.message for i in out.best.validation.issues)
