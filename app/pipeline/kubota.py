"""Kubota-specific knowledge: machine model numbers and their series.

Series names come from Kubota spec sheets ("S Series SVL75-3HFWVRCC", "K Series KX040-4R3T").
Only prefixes with clear evidence are mapped; anything else is left for a reviewer. A series
printed on the document always wins over the mapping.
"""
from __future__ import annotations

import re

from app import tuning

# Whole-machine model numbers. Attachments/options use other codes (K7875A, DCU6770, S6606, AP-...).
MACHINE_MODEL = re.compile(
    r"\b(SVL|SSV|SCL|KX|U|R|MX|M|LX|L|BX|B|RTV)-?(\d{2,4})([A-Z0-9]*)((?:-\d[A-Z0-9]*)?)\b"
)
SERIES_BY_PREFIX = {
    "SVL": "S Series", "SSV": "S Series", "KX": "K Series", "U": "U Series",
    "B": "B Series", "BX": "BX Series", "L": "L Series", "LX": "LX Series", "MX": "MX Series",  # not M: M62 is a TLB
}
tuning.register_mapping("series_by_prefix", "Series names", "Model prefix -> series name written on the quote line (SVL -> S Series). "
                        "A series printed on the document always wins.", SERIES_BY_PREFIX)
# The series codes the CE team reports with (KTC CE Quotes): track loaders S, compact track loaders SC,
# excavators (KX, K008, U-series) K, wheel loaders R, skid steers SL.
KTC_SERIES_BY_PREFIX = {"SVL": "S", "SCL": "SC", "KX": "K", "K": "K", "U": "K", "R": "R", "SSV": "SL"}
tuning.register_mapping("ktc_series_by_prefix", "KTC series codes", "Model prefix -> the CE team's series code in the KTC export "
                        "(SVL -> S). Also decides which model codes count as machines.", KTC_SERIES_BY_PREFIX)


def ktc_series(model: str | None) -> str | None:
    m = re.match(r"[A-Z]+", normalize(model or "").upper())
    return tuning.mapping("ktc_series_by_prefix").get(m.group(0)) if m else None


WARRANTY_CODE = re.compile(r"\d\s*-?\s*YR|\bEW\b|WARR|PROTECT|ORANGE|\bPLAN\b|EXT", re.I)


ATTACHMENT_CODE = re.compile(r"^(?:AP-[A-Z0-9-]+|K\d{4}[A-Z]?|DCU\d{4}|S\d{4}[A-Z]?|[A-Z]{2,4}-\d{3,}[A-Z0-9-]*)\b", re.I)


def starts_with_attachment_code(text: str | None) -> bool:
    """Line text that begins with an attachment / option item code, after the quantity and any OCR debris:
    "1 K7174 74 BUCKET/R530/R630", "1 «K7174 ...", "1 =K7164 COUPLER/ R540 & R640", "AP-PFL5648 Forks"."""
    t = re.sub(r"^\s*(?:\d{1,3}(?:\.\d+)?)?[\s\W_]*", "", text or "")
    return bool(ATTACHMENT_CODE.match(t))


def is_machine(model: str | None) -> bool:
    """A real machine model (SVL75-3HFWVRCC, KX057-5R3AP), not an extended-warranty / protection code that starts
    the same way (SVL651YR = SVL65 1-year warranty) or an attachment named after its machine (KX080HYDTHUMBKIT)."""
    return (bool(model) and bool(ktc_series(model)) and not WARRANTY_CODE.search(model) and len(model) >= 4
            and not NOT_A_MACHINE.match(normalize(model).strip().upper())  # K7910A thumb, K7876 bucket, AP-... forks
            and not re.search(r"[A-Z]{6,}", normalize(model).upper().replace("-", "")[3:]))


PRINTED_SERIES = re.compile(r"\b([A-Z]{1,3}) Series\s+([A-Z]{1,4}-?\d[A-Z0-9-]*)")
# Codes that look like models but are attachments, options or part numbers
NOT_A_MACHINE = re.compile(r"^(K\d{4}|DCU\d|S\d{4}|AP-)")


OCR_DIGITS = str.maketrans({"S": "5", "O": "0", "I": "1", "l": "1", "B": "8"})
OCR_MODEL = re.compile(r"\b(SVL|SSV|SCL|KX|R|MX|LX|BX|RTV)-?([0-9SOIlB]{2,4})(?=[A-Z0-9-]*\b)")


def normalize(text: str) -> str:
    """Unicode hyphens/dashes in model numbers ("SVL75‐3") -> ASCII hyphen."""
    return re.sub(r"[‐‑‒–—]", "-", text)


SPLIT_MODEL = re.compile(r"\b(SVL|SSV|SCL|KX)\s+(\d{2,3}-\d)")  # "SVL 75-3HFWVRCC": OCR split the model
# Dash variant with OCR letters: KX040-5RIA -> KX040-5R1A, SVL65-2SHFWRCL -> ...RCC is left alone (can't know)
OCR_VARIANT = re.compile(r"\b(KX\d{3}-\d)R([IL])(A|AP|T|TP)?\b")


def repair_models(text: str) -> str:
    """OCR damage in model numbers: letters among a model's digits back to digits (RS40R41 -> R540R41) when the run
    already has a digit, a space inside the model removed (SVL 75-3 -> SVL75-3), and I/L for 1 in an excavator's
    variant (KX040-5RIA -> KX040-5R1A)."""

    def fix(m: re.Match) -> str:
        run = m.group(2)
        if not any(ch.isdigit() for ch in run) or run.isdigit():
            return m.group(0)
        return m.group(0).replace(run, run.translate(OCR_DIGITS), 1)

    text = re.sub(r"\bSUL(?=\d{2})", "SVL", SPLIT_MODEL.sub(r"\1\2", text))  # OCR read V as U
    text = OCR_VARIANT.sub(lambda m: f"{m.group(1)}R1{m.group(3) or ''}", text)
    return OCR_MODEL.sub(fix, text)


# A dealer stock number that looks like a model: prefix + bare digits, no variant (KX3653, SVL032, SVL289)
STOCK_LIKE = re.compile(r"^(?:KX\d{4}|SVL\d{3}|SSV\d{3}|SCL\d{4,})$")
AFTER_KUBOTA = re.compile(r"\bKUBOTA\s+([A-Z]{0,4}\d{2,5}[A-Z0-9]*(?:-[A-Z0-9]+)?)\b")


def _real_model(model: str) -> bool:
    return "-" in model or bool(re.search(r"\d[A-Z]", model))


def machine_models(text: str) -> list[str]:
    """Distinct machine model numbers in order of appearance, longest variant kept."""
    found: list[str] = []
    for m in MACHINE_MODEL.finditer(repair_models(normalize(text).upper())):  # upper first: "Kxo57-5r3ap"
        model = m.group(0)
        prefix, digits = m.group(1), m.group(2)
        run = re.match(r"\d+", model[len(prefix):].lstrip("-")).group(0)
        if NOT_A_MACHINE.match(model) or len(run) >= 5 or (prefix in ("L", "B") and len(digits) != 4):
            continue  # stock numbers (B10399) and non-models (L190); B/L tractors have 4-digit models
        # keep the most specific spelling of the same base model (SVL75 < SVL75-3 < SVL75-3HFWVRCC)
        same = [i for i, f in enumerate(found) if f.startswith(model) or model.startswith(f)]
        if same:
            i = same[0]
            if len(model) > len(found[i]):
                found[i] = model
        else:
            found.append(model)
    if any(_real_model(f) for f in found):  # a dealer stock number next to the real model isn't a model
        found = [f for f in found if not STOCK_LIKE.match(f)]
    if not found:  # a model printed after the make that the series patterns don't know: "Kubota L47", "Kubota 4520P"
        for m in AFTER_KUBOTA.finditer(normalize(text).upper()):
            model = m.group(1)
            if not NOT_A_MACHINE.match(model) and not VIN_LIKE.match(model) and len(model) <= 16:
                found.append(model)
                break
    return found


def printed_series(text: str) -> dict[str, str]:
    """{model: "S Series"} for series printed next to a model on the document."""
    return {normalize(m.group(2)).upper(): f"{m.group(1)} Series" for m in PRINTED_SERIES.finditer(normalize(text))}


def series_for(model: str | None, printed: dict[str, str] | None = None) -> str | None:
    if not model:
        return None
    model = normalize(model).upper()
    for printed_model, series in (printed or {}).items():
        if model.startswith(printed_model) or printed_model.startswith(model):
            return series
    m = MACHINE_MODEL.match(model)
    return tuning.mapping("series_by_prefix").get(m.group(1)) if m else None


# Attachment / option part codes: Land Pride AP-..., Kubota K7875A, DCU6770, S6606 ...
PART_CODE = re.compile(r"\b(AP-[A-Z0-9]{3,}|K\d{4}[A-Z]?|DCU\d{4}|S\d{4}[A-Z]?|[A-Z]{2,4}\d{3,5}[A-Z0-9-]{0,8})\b")
VIN_LIKE = re.compile(r"^[A-Z0-9]{15,}$")


def part_code(text: str | None) -> str | None:
    if not text:
        return None
    for m in PART_CODE.finditer(normalize(text).upper()):
        if not VIN_LIKE.match(m.group(1)):
            return m.group(1)
    return None


def enrich_models(doc, text: str | None = None) -> None:
    """Fill model (machine model number, else attachment part code) and Kubota series on each line."""
    printed = printed_series(text) if text else {}
    for li in doc.line_items:
        blob = " ".join(filter(None, [li.model, li.description]))
        if not li.model:
            machines = machine_models(blob)
            li.model = machines[0] if machines else part_code(li.description)
        if not li.series and li.model:
            li.series = series_for(li.model, printed)
