"""Editable extraction settings: the LLM prompt, label patterns, series maps, thresholds and rejection reasons.

The values written in code are the built-in defaults (version 1). The dashboard saves new versions to the
database (`SettingsVersion`); processing a document runs inside `use(active_version.data)`, so every engine reads
the values of the version that was active when the document started. Outside `use()` (tests, scripts) the
built-in defaults apply, so behaviour is unchanged unless someone edits a setting.

Pipeline modules register what is editable:
- `pattern(key, ...)` returns a LivePattern: a compiled regex built from editable fragments (one way a label can be
  written per fragment) between a fixed prefix and suffix. It behaves like `re.Pattern`.
- `text(key)`, `mapping(key)`, `number(key)` read the current value.
"""
from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Iterator

_current: contextvars.ContextVar[dict | None] = contextvars.ContextVar("adi_tuning", default=None)


# ---------- registry of editable values ----------
@dataclass(frozen=True)
class PatternSpec:
    key: str
    label: str
    help: str
    prefix: str
    fragments: tuple[str, ...]
    suffix: str
    flags: int


PATTERNS: dict[str, PatternSpec] = {}
TEXTS: dict[str, tuple[str, str, str]] = {}  # key -> (label, help, default)
MAPPINGS: dict[str, tuple[str, str, dict[str, str]]] = {}

THRESHOLDS: dict[str, tuple[str, str, type]] = {
    "accept_confidence": ("Accept score", "A result is accepted automatically at or above this validation score (0-1).", float),
    "amount_tolerance": ("Amount tolerance ($)", "How far apart two amounts may be and still count as equal in the arithmetic checks.", float),
    "max_cost_per_document_usd": ("Max cost per quote ($)", "Stop escalating to paid engines once a quote has cost this much.", float),
    "cross_check_min_pages": ("Second-opinion from pages", "Quotes with at least this many pages are read twice and must agree before auto-accept (0 = off).", int),
}

DEFAULT_REJECTION_REASONS = [
    "Wrong total", "Wrong model or series", "Missing or extra options", "Wrong base price", "Wrong dealer",
    "Wrong customer", "Wrong quote number or date", "Wrong discount, tax or fees", "Quotes split wrongly",
    "Not a quote", "Other",
]


def _compile(spec: PatternSpec, fragments: tuple[str, ...]) -> re.Pattern:
    return re.compile(spec.prefix + "|".join(fragments) + spec.suffix, spec.flags)


@lru_cache(maxsize=256)
def _compiled(key: str, fragments: tuple[str, ...]) -> re.Pattern:
    return _compile(PATTERNS[key], fragments)


class LivePattern:
    """A regex whose alternatives come from the active settings version. Use it like a compiled `re.Pattern`."""

    def __init__(self, key: str):
        self.key = key

    def current(self) -> re.Pattern:
        frags = (_current.get() or {}).get("patterns", {}).get(self.key)
        spec = PATTERNS[self.key]
        frags = tuple(f for f in frags if f.strip()) if frags else spec.fragments
        return _compiled(self.key, frags)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.current(), name)

    def __repr__(self) -> str:
        return f"LivePattern({self.key!r})"


def pattern(key: str, label: str, help: str, prefix: str, fragments: list[str], suffix: str = "", flags: int = 0) -> LivePattern:
    PATTERNS[key] = PatternSpec(key, label, help, prefix, tuple(fragments), suffix, flags)
    return LivePattern(key)


def register_text(key: str, label: str, help: str, default: str) -> None:
    TEXTS[key] = (label, help, default)


def register_mapping(key: str, label: str, help: str, default: dict[str, str]) -> None:
    MAPPINGS[key] = (label, help, dict(default))


# ---------- reading the current value ----------
def _ensure_registered() -> None:
    # Importing the modules registers their defaults.
    from app.pipeline import address, kubota, validation  # noqa: F401
    from app.pipeline.engines import llm, us_quote  # noqa: F401


def text(key: str) -> str:
    v = (_current.get() or {}).get("texts", {}).get(key)
    return v if v and v.strip() else TEXTS[key][2]


def mapping(key: str) -> dict[str, str]:
    v = (_current.get() or {}).get("mappings", {}).get(key)
    return v if v else MAPPINGS[key][2]


def number(key: str) -> float:
    v = (_current.get() or {}).get("thresholds", {}).get(key)
    if v is None:
        from app.config import get_settings

        v = getattr(get_settings(), key)
    return THRESHOLDS[key][2](v)


def rejection_reasons(data: dict | None = None) -> list[str]:
    data = data if data is not None else (_current.get() or {})
    return [r for r in data.get("rejection_reasons") or [] if r.strip()] or list(DEFAULT_REJECTION_REASONS)


@contextmanager
def use(data: dict | None) -> Iterator[None]:
    """Run the pipeline with these settings (a version's `data`)."""
    token = _current.set(data)
    try:
        yield
    finally:
        _current.reset(token)


# ---------- versions' data ----------
def defaults() -> dict:
    """The built-in settings, written in code. Version 1 is a copy of these."""
    from app.config import get_settings

    _ensure_registered()
    s = get_settings()
    return {
        "texts": {k: v[2] for k, v in TEXTS.items()},
        "patterns": {k: list(p.fragments) for k, p in PATTERNS.items()},
        "mappings": {k: dict(v[2]) for k, v in MAPPINGS.items()},
        "thresholds": {k: getattr(s, k) for k in THRESHOLDS},
        "rejection_reasons": list(DEFAULT_REJECTION_REASONS),
    }


def schema() -> dict:
    """Labels and help text for the settings page, in display order."""
    _ensure_registered()
    return {
        "texts": [{"key": k, "label": v[0], "help": v[1]} for k, v in TEXTS.items()],
        "patterns": [{"key": k, "label": p.label, "help": p.help, "prefix": p.prefix, "suffix": p.suffix}
                     for k, p in PATTERNS.items()],
        "mappings": [{"key": k, "label": v[0], "help": v[1]} for k, v in MAPPINGS.items()],
        "thresholds": [{"key": k, "label": v[0], "help": v[1], "type": v[2].__name__} for k, v in THRESHOLDS.items()],
    }


def clean(data: dict) -> dict:
    """Validate and normalise settings before saving. Raises ValueError with every problem found."""
    _ensure_registered()
    base = defaults()
    out: dict = {"texts": {}, "patterns": {}, "mappings": {}, "thresholds": {}, "rejection_reasons": []}
    problems: list[str] = []
    for k in TEXTS:
        v = (data.get("texts") or {}).get(k, base["texts"][k])
        if not isinstance(v, str) or not v.strip():
            problems.append(f"{TEXTS[k][0]} can't be empty")
        out["texts"][k] = (v or "").strip()
    for k, spec in PATTERNS.items():
        frags = (data.get("patterns") or {}).get(k, base["patterns"][k])
        frags = [f.strip() for f in frags if isinstance(f, str) and f.strip()]
        if not frags:
            problems.append(f"{spec.label}: add at least one entry")
        for f in frags:
            try:
                re.compile(f)
                _compile(spec, (f,))
            except re.error as exc:
                problems.append(f"{spec.label}: '{f}' is not a valid pattern ({exc})")
        out["patterns"][k] = frags
    for k in MAPPINGS:
        m = (data.get("mappings") or {}).get(k, base["mappings"][k])
        out["mappings"][k] = {str(a).strip().upper(): str(b).strip() for a, b in (m or {}).items() if str(a).strip() and str(b).strip()}
    for k, (label, _h, typ) in THRESHOLDS.items():
        v = (data.get("thresholds") or {}).get(k, base["thresholds"][k])
        try:
            v = typ(v)
        except (TypeError, ValueError):
            problems.append(f"{label} must be a number")
            continue
        if v < 0 or (k == "accept_confidence" and v > 1):
            problems.append(f"{label} is out of range")
        out["thresholds"][k] = v
    reasons = [r.strip() for r in data.get("rejection_reasons") or [] if isinstance(r, str) and r.strip()]
    out["rejection_reasons"] = list(dict.fromkeys(reasons)) or list(DEFAULT_REJECTION_REASONS)
    if problems:
        raise ValueError("; ".join(problems))
    return out
