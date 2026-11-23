"""Page-level PDF helpers used to split a merged PDF (a "packet" of several quotes) into one PDF per quote."""
from __future__ import annotations

import functools
import io
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger(__name__)
# PDFium is not thread-safe: with several workers, concurrent calls corrupt each other ("Failed to load document
# (Data format error)"). Every pdfium call in the app goes through this one process-wide lock.
PDFIUM_LOCK = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with PDFIUM_LOCK:
            return fn(*args, **kwargs)
    return wrapper

SPLIT_OCR_DPI = 200  # enough to read headers, quote numbers and totals; full extraction re-OCRs each quote
SPLIT_OCR_WORKERS = 4


def page_count(path: Path) -> int:
    import pypdfium2 as pdfium

    with PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(path))
        n = len(pdf)
        pdf.close()
        return n


def page_texts(path: Path, ocr: bool = True, azure: bool | None = None,
               progress=None) -> list[tuple[str, str]]:
    """(text, source) per page: the text layer, or OCR for pages without one.

    Source is text_layer | azure | ocr | none. With Azure Document Intelligence configured (and `azure` not
    False), pages without a text layer are read by Azure Read in parallel chunks: far faster than local
    OCR on a 300-page packet, and more accurate. Any chunk Azure can't read falls back to local OCR."""
    from app.pipeline.preprocess import _ocr_image, _tesseract_available

    out, need_ocr = _text_layer_pass(path)
    tick = progress or (lambda done, total: None)
    tick(len(out) - len(need_ocr), len(out))
    if not (ocr and need_ocr):
        return out
    if azure is not False and _azure_configured():
        failed = _azure_read_pages(path, need_ocr, out, lambda n: tick(len(out) - len(need_ocr) + n, len(out)))
        need_ocr = failed
        if not need_ocr:
            return out
    if not _tesseract_available():
        return out

    def run(i: int, img) -> tuple[int, str]:
        try:
            return i, _ocr_image(img)[0]
        except Exception as exc:  # noqa: BLE001 - one unreadable page must not stop the split
            log.warning("OCR failed on page %s of %s: %s", i + 1, path.name, exc)
            return i, ""

    import pypdfium2 as pdfium

    # pdfium is not thread-safe: render here, one page at a time; Tesseract runs as subprocesses in parallel.
    with PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(path))
    with ThreadPoolExecutor(SPLIT_OCR_WORKERS) as ex:
        futures = []
        for i in need_ocr:
            with PDFIUM_LOCK:
                img = pdf[i].render(scale=SPLIT_OCR_DPI / 72).to_pil().convert("RGB")
            futures.append(ex.submit(run, i, img))
            if len(futures) - sum(f.done() for f in futures) > SPLIT_OCR_WORKERS * 2:
                futures[-SPLIT_OCR_WORKERS * 2].result()  # bound the number of rendered pages held in memory
        for f in futures:
            i, text = f.result()
            overlay = out[i][0].strip()
            merged = f"{text}\n{overlay}" if overlay else text
            out[i] = (merged, "ocr" if merged.strip() else "none")
    return out


@_locked
def _text_layer_pass(path: Path) -> tuple[list[tuple[str, str]], list[int]]:
    """Text layer of every page, and which pages need OCR. pdfium (C) is ~20x faster than pdfplumber on a
    300-page packet; pdfplumber is only used for fillable PDFs, whose typed values live in form fields."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    from app.pipeline.preprocess import THIN_TEXT_CHARS, form_fields_text

    pdf = pdfium.PdfDocument(str(path))
    forms: dict[int, str] = {}
    if _has_form_fields(path):
        import pdfplumber

        with pdfplumber.open(str(path)) as plumber:
            forms = {i: form_fields_text(pg) for i, pg in enumerate(plumber.pages)}
    out: list[tuple[str, str]] = []
    need: list[int] = []
    for i in range(len(pdf)):
        page = pdf[i]
        tp = page.get_textpage()
        text = _visual_text(tp)
        tp.close()
        if forms.get(i):
            text = f"{text}\n{forms[i]}" if text.strip() else forms[i]
        w, h = page.get_size()
        area = float(w * h) or 1.0
        covered = 0.0
        for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=2):
            left, bottom, right, top = obj.get_bounds()
            covered += max(0.0, right - left) * max(0.0, top - bottom)
        covered = min(1.0, covered / area)
        page.close()
        out.append((text, "text_layer" if len(text.strip()) >= 20 else "none"))
        if len(text.strip()) < 20 or (len(text.strip()) < THIN_TEXT_CHARS and covered > 0.5):
            need.append(i)
    pdf.close()
    return out, need


def _visual_text(tp) -> str:
    """Page text in reading order (top to bottom, left to right). pdfium's raw order follows the content
    stream, which often puts the letterhead last; the splitter and parsers read the top of the page first."""
    boxes = []
    for i in range(tp.count_rects()):
        left, bottom, right, top = tp.get_rect(i)
        text = tp.get_text_bounded(left, bottom, right, top).replace("\r", " ").replace("\n", " ").strip()
        if text:
            boxes.append(((top + bottom) / 2, left, top - bottom, text))
    if not boxes:
        return tp.get_text_range().replace("\r\n", "\n").replace("\r", "\n")
    heights = sorted(b[2] for b in boxes)
    tol = max(1.0, heights[len(heights) // 2] * 0.6)
    boxes.sort(key=lambda b: (-b[0], b[1]))
    rows: list[list[tuple[float, str]]] = []
    centre = None
    for y, x, _h, text in boxes:
        if centre is not None and abs(y - centre) <= tol:
            rows[-1].append((x, text))
        else:
            rows.append([(x, text)])
            centre = y
    return "\n".join(" ".join(t for _, t in sorted(r)) for r in rows)


@_locked
def _has_form_fields(path: Path) -> bool:
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    try:
        pdf = pdfium.PdfDocument(str(path))
        kind = pdfium_c.FPDF_GetFormType(pdf.raw)
        pdf.close()
        return kind != pdfium_c.FORMTYPE_NONE
    except Exception:  # noqa: BLE001 - unknown: assume no forms
        return False


def _azure_configured() -> bool:
    from app.config import get_settings

    s = get_settings()
    return bool(s.azure_di_endpoint and s.azure_di_key and s.split_ocr_azure)


def _chunks(pages: list[int], size: int) -> list[list[int]]:
    """Runs of consecutive page indexes, at most `size` long (one sub-PDF per Azure call)."""
    out: list[list[int]] = []
    for i in pages:
        if out and i == out[-1][-1] + 1 and len(out[-1]) < size:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def _azure_read_pages(path: Path, need: list[int], out: list[tuple[str, str]], on_pages=None) -> list[int]:
    """Azure Read on the pages in `need` (0-based), chunks in parallel. Fills `out`; returns pages it couldn't read."""
    from app.config import get_settings
    from app.pipeline.engines.azure_di import AzureClient

    s = get_settings()
    chunks = _chunks(need, s.split_ocr_chunk_pages)
    # pdfium is not thread-safe: cut every sub-PDF here first, then upload them in parallel
    payloads = [(c, extract_page_list(path, c)) for c in chunks]
    client = AzureClient()

    def read(chunk: list[int], data: bytes) -> tuple[list[int], list[str] | None]:
        try:
            texts = client.analyze("prebuilt-read", data).page_row_texts()
            return chunk, texts if len(texts) == len(chunk) else None
        except Exception as exc:  # noqa: BLE001 - fall back to local OCR for this chunk
            log.warning("Azure Read failed on pages %s-%s of %s: %s", chunk[0] + 1, chunk[-1] + 1, path.name, exc)
            return chunk, None

    failed: list[int] = []
    done = 0
    with ThreadPoolExecutor(s.split_ocr_parallel) as ex:
        for chunk, texts in ex.map(lambda p: read(*p), payloads):
            done += len(chunk)
            if on_pages:
                on_pages(done)
            if texts is None:
                failed.extend(chunk)
                continue
            for i, text in zip(chunk, texts):
                overlay = out[i][0].strip()
                merged = f"{text}\n{overlay}" if overlay and overlay not in text else text
                out[i] = (merged, "azure" if merged.strip() else "none")
    log.info("split OCR: Azure Read %s pages in %s calls, %s pages left for local OCR", len(need) - len(failed),
             len(chunks), len(failed))
    return failed


@_locked
def extract_page_list(path: Path, pages: list[int]) -> bytes:
    """A new PDF of the given 0-based pages."""
    import pypdfium2 as pdfium

    src = pdfium.PdfDocument(str(path))
    dst = pdfium.PdfDocument.new()
    dst.import_pages(src, pages)
    buf = io.BytesIO()
    dst.save(buf)
    return buf.getvalue()


@_locked
def extract_pages(path: Path, start: int, end: int) -> bytes:
    """A new PDF holding pages start..end (1-based, inclusive) of `path`."""
    import pypdfium2 as pdfium

    src = pdfium.PdfDocument(str(path))
    dst = pdfium.PdfDocument.new()
    dst.import_pages(src, list(range(start - 1, end)))
    buf = io.BytesIO()
    dst.save(buf)
    return buf.getvalue()
