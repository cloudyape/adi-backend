"""Editable extraction settings: field rules, label patterns, column headings, custom fields, series maps,
thresholds and rejection reasons.

The values written in code are the built-in defaults (version 1). The dashboard saves new versions to the
database (`SettingsVersion`); processing a document runs inside `use(active_version.data)`, so every engine reads
the values of the version that was active when the document started. Outside `use()` (tests, scripts) the
built-in defaults apply, so behaviour is unchanged unless someone edits a setting.

Pipeline modules register what is editable:
- `pattern(key, ...)` returns a LivePattern: a compiled regex built from editable fragments (one way a label can be
  written per fragment) between a fixed prefix and suffix. It behaves like `re.Pattern`; `.source` is its text.
- `register_prompt(...)` / `register_field(...)`: the AI prompt is split into one rule per field (see
  app.pipeline.field_rules); `prompt()` puts it back together in the original order.
- `text(key)`, `mapping(key)`, `number(key)`, `columns()`, `custom_fields()` read the current values.
"""
from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterator

FORMAT = 2  # data layout version: 2 = prompt split into field rules (1 = one prompt text)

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


@dataclass(frozen=True)
class FieldSpec:
    key: str
    label: str
    group: str
    help: str
    patterns: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    # How the AI reads the field: "yes" = always in its answer format; "<type>" (string/number/date) = added to the
    # answer format only when the field has an AI rule or label words; "no" = the AI doesn't read it.
    ai: str = "yes"
    labels: tuple[str, ...] = ()  # built-in label words told to the AI


@dataclass
class PromptSpec:
    intro: str = ""
    bullets: list[str] = field(default_factory=list)  # each starts with "- "
    owners: list[str] = field(default_factory=list)  # field key or "general", one per bullet


PATTERNS: dict[str, PatternSpec] = {}
TEXTS: dict[str, tuple[str, str, str]] = {}  # key -> (label, help, default)
MAPPINGS: dict[str, tuple[str, str, dict[str, str]]] = {}
FIELDS: dict[str, FieldSpec] = {}
PROMPT = PromptSpec()
COLUMNS: dict[str, list[str]] = {}  # table column field -> heading words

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
CUSTOM_TYPES = ("text", "number", "date", "yesno")
CUSTOM_LEVELS = ("quote", "line")


def _compile(spec: PatternSpec, fragments: tuple[str, ...]) -> re.Pattern:
    return re.compile(spec.prefix + "|".join(fragments) + spec.suffix, spec.flags)


@lru_cache(maxsize=512)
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

    @property
    def source(self) -> str:
        """The pattern text, for building a bigger regex around it."""
        return self.current().pattern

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


def register_columns(default: dict[str, list[str]]) -> None:
    COLUMNS.clear()
    COLUMNS.update({k: list(v) for k, v in default.items()})


def register_field(key: str, label: str, group: str, help: str = "", patterns: list[str] = (), columns: list[str] = (),
                   ai: str = "yes", labels: list[str] = ()) -> None:
    FIELDS[key] = FieldSpec(key, label, group, help, tuple(patterns), tuple(columns), ai, tuple(labels))


def register_prompt(full_prompt: str, owners: list[str]) -> None:
    """Split the AI prompt into its intro and its rules ("- ..." bullets); `owners` says which field each rule is for."""
    intro, bullets = split_bullets(full_prompt)
    if len(bullets) != len(owners):
        raise ValueError(f"prompt has {len(bullets)} rules but {len(owners)} owners")
    PROMPT.intro, PROMPT.bullets, PROMPT.owners = intro, bullets, list(owners)


def split_bullets(text: str) -> tuple[str, list[str]]:
    """'intro\\n- a\\n  more\\n- b' -> ('intro\\n', ['- a\\n  more', '- b']). Text with no bullet is one rule."""
    text = text or ""
    if text.startswith("- "):
        intro, rest = "", text
    elif "\n- " in text:
        i = text.index("\n- ")
        intro, rest = text[: i + 1], text[i + 1:]
    else:
        return text, []
    return intro, [b for b in re.split(r"\n(?=- )", rest) if b.strip()]


def _rule_bullets(text: str) -> list[str]:
    """A field rule as bullets; text typed without a leading "- " becomes one bullet."""
    text = (text or "").strip("\n")
    if not text.strip():
        return []
    intro, bullets = split_bullets(text)
    if intro.strip():
        bullets = ["- " + intro.strip()] + bullets
    return [b.rstrip() for b in bullets]


# ---------- reading the current value ----------
def _ensure_registered() -> None:
    # Importing the modules registers their defaults.
    from app.pipeline import address, field_rules, kubota, validation  # noqa: F401
    from app.pipeline.engines import llm, rules, us_quote  # noqa: F401


def _data() -> dict:
    return _current.get() or {}


def text(key: str) -> str:
    v = _data().get("texts", {}).get(key)
    return v if v and v.strip() else TEXTS[key][2]


def mapping(key: str) -> dict[str, str]:
    v = _data().get("mappings", {}).get(key)
    return v if v else MAPPINGS[key][2]


def columns() -> dict[str, list[str]]:
    v = _data().get("columns")
    if not v:
        return COLUMNS
    return {k: (v.get(k) or words) for k, words in COLUMNS.items()}


def number(key: str) -> float:
    v = _data().get("thresholds", {}).get(key)
    if v is None:
        from app.config import get_settings

        v = getattr(get_settings(), key)
    return THRESHOLDS[key][2](v)


def rejection_reasons(data: dict | None = None) -> list[str]:
    data = data if data is not None else _data()
    return [r for r in data.get("rejection_reasons") or [] if r.strip()] or list(DEFAULT_REJECTION_REASONS)


def custom_fields(level: str | None = None) -> list[dict]:
    return [f for f in _data().get("custom_fields") or [] if level is None or f.get("level") == level]


def _default_field_rules() -> dict[str, dict]:
    out = {k: {"ai_rule": "", "labels": list(f.labels)} for k, f in FIELDS.items()}
    for owner, bullet in zip(PROMPT.owners, PROMPT.bullets):
        if owner != "general":
            r = out[owner]
            r["ai_rule"] = (r["ai_rule"] + "\n" if r["ai_rule"] else "") + bullet
    return out


def _default_general() -> str:
    return PROMPT.intro + "\n".join(b for o, b in zip(PROMPT.owners, PROMPT.bullets) if o == "general")


def field_rule(key: str) -> dict:
    rules = _data().get("field_rules")
    if rules is None:
        return _default_field_rules()[key]
    return rules.get(key) or {"ai_rule": "", "labels": []}


def extended_fields() -> list[FieldSpec]:
    """Fields the AI doesn't read by default, switched on because someone wrote a rule or label words for them."""
    out = []
    for f in FIELDS.values():
        if f.ai in ("yes", "no"):
            continue
        r = field_rule(f.key)
        if (r.get("ai_rule") or "").strip() or r.get("labels"):
            out.append(f)
    return out


def prompt() -> str:
    """The full AI prompt: the general instructions and every field's rules, in the original order. With the
    built-in values this is exactly the prompt written in llm.py."""
    _ensure_registered()
    general_text = text("llm_prompt")
    intro, general = split_bullets(general_text)
    rules = {k: _rule_bullets(field_rule(k).get("ai_rule", "")) for k in FIELDS}
    slots = {k: PROMPT.owners.count(k) for k in FIELDS}
    out: list[str] = []
    gi, used = 0, {k: 0 for k in FIELDS}
    for owner in PROMPT.owners:
        if owner == "general":
            if gi < len(general):
                out.append(general[gi])
                gi += 1
            continue
        k, lst = used[owner], rules[owner]
        out.extend(lst[k:] if k == slots[owner] - 1 else lst[k:k + 1])
        used[owner] = k + 1
    out.extend(general[gi:])
    for k, f in FIELDS.items():
        if not slots[k]:
            out.extend(rules[k])
        labels = [x for x in field_rule(k).get("labels") or [] if x.strip()]
        if labels:
            out.append(f"- {f.label}: on these documents it may be labelled " + ", ".join(f'"{x}"' for x in labels) + ".")
    for c in custom_fields():
        where = "machines[].custom_fields" if c.get("level") == "line" else "custom_fields"
        kind = {"yesno": "true/false", "date": "date as YYYY-MM-DD"}.get(c.get("type"), c.get("type"))
        line = f"- {where}.{c['key']} = {c['label']} ({kind}, null when not printed)."
        if (c.get("ai_rule") or "").strip():
            line += " " + c["ai_rule"].strip()
        if c.get("labels"):
            line += " It may be labelled " + ", ".join(f'"{x}"' for x in c["labels"]) + "."
        out.append(line)
    return intro + "\n".join(out)


@contextmanager
def use(data: dict | None) -> Iterator[None]:
    """Run the pipeline with these settings (a version's `data`)."""
    token = _current.set(upgrade(data) if data else data)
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
        "format": FORMAT,
        "texts": {k: (_default_general() if k == "llm_prompt" else v[2]) for k, v in TEXTS.items()},
        "field_rules": _default_field_rules(),
        "patterns": {k: list(p.fragments) for k, p in PATTERNS.items()},
        "columns": {k: list(v) for k, v in COLUMNS.items()},
        "mappings": {k: dict(v[2]) for k, v in MAPPINGS.items()},
        "custom_fields": [],
        "thresholds": {k: getattr(s, k) for k in THRESHOLDS},
        "rejection_reasons": list(DEFAULT_REJECTION_REASONS),
        "builtin": builtin(),
    }


def upgrade(data: dict) -> dict:
    """Settings saved before the prompt was split into field rules hold the whole prompt in texts.llm_prompt:
    give each rule that is still the built-in one back to its field, and keep the rest as general rules."""
    if not data:
        return data
    _ensure_registered()
    data = _fill_missing(data)
    if data.get("format", 1) >= FORMAT:
        return follow_builtin(data)
    full = (data.get("texts") or {}).get("llm_prompt") or ""
    intro, bullets = split_bullets(full)
    owner_of = {b: o for o, b in zip(PROMPT.owners, PROMPT.bullets)}
    rules = {k: {"ai_rule": "", "labels": list(f.labels)} for k, f in FIELDS.items()}
    general = []
    for b in bullets:
        o = owner_of.get(b, "general")
        if o == "general":
            general.append(b)
        else:
            rules[o]["ai_rule"] = (rules[o]["ai_rule"] + "\n" if rules[o]["ai_rule"] else "") + b
    out = dict(data)
    out["texts"] = {**(data.get("texts") or {}), "llm_prompt": (intro or PROMPT.intro) + "\n".join(general)}
    out["field_rules"] = rules
    out.setdefault("columns", {k: list(v) for k, v in COLUMNS.items()})
    out.setdefault("custom_fields", [])
    out["format"] = FORMAT
    return follow_builtin(out)


def builtin() -> dict:
    """The built-in AI rules as written in code now. Each saved version keeps the snapshot from when it was saved."""
    return {"field_rules": {k: v["ai_rule"] for k, v in _default_field_rules().items()}, "llm_prompt": _default_general()}


def follow_builtin(data: dict) -> dict:
    """A rule nobody edited (still equal to the built-in text of its time) follows the code's current rule, so
    prompt fixes shipped in code reach every saved version. Rules someone edited are kept as they are."""
    base = data.get("builtin")
    if not base:
        return data
    now = builtin()
    rules = dict(data.get("field_rules") or {})
    for k, r in rules.items():
        if k in now["field_rules"] and ((r or {}).get("ai_rule") or "").strip() == (base["field_rules"].get(k) or "").strip():
            rules[k] = {**(r or {}), "ai_rule": now["field_rules"][k]}
    texts = dict(data.get("texts") or {})
    if (texts.get("llm_prompt") or "").strip() == (base.get("llm_prompt") or "").strip():
        texts["llm_prompt"] = now["llm_prompt"]
    return {**data, "field_rules": rules, "texts": texts, "builtin": now}


def _fill_missing(data: dict) -> dict:
    """Settings saved before a pattern / column / field became editable don't mention it: use its built-in value."""
    missing_patterns = [k for k in PATTERNS if k not in (data.get("patterns") or {})]
    missing_columns = [k for k in COLUMNS if k not in (data.get("columns") or {})] if "columns" in data else []
    missing_rules = [k for k in FIELDS if k not in (data.get("field_rules") or {})] if "field_rules" in data else []
    if not (missing_patterns or missing_columns or missing_rules):
        return data
    out = dict(data)
    out["patterns"] = {**(data.get("patterns") or {}), **{k: list(PATTERNS[k].fragments) for k in missing_patterns}}
    if missing_columns:
        out["columns"] = {**data["columns"], **{k: list(COLUMNS[k]) for k in missing_columns}}
    if missing_rules:
        defaults_ = _default_field_rules()
        out["field_rules"] = {**data["field_rules"], **{k: defaults_[k] for k in missing_rules}}
    return out


def schema() -> dict:
    """Labels and help text for the settings page, in display order."""
    _ensure_registered()
    return {
        "texts": [{"key": k, "label": v[0], "help": v[1]} for k, v in TEXTS.items()],
        "patterns": [{"key": k, "label": p.label, "help": p.help, "prefix": p.prefix, "suffix": p.suffix}
                     for k, p in PATTERNS.items()],
        "fields": [{"key": f.key, "label": f.label, "group": f.group, "help": f.help, "patterns": list(f.patterns),
                    "columns": list(f.columns), "ai": f.ai} for f in FIELDS.values()],
        "columns": list(COLUMNS),
        "mappings": [{"key": k, "label": v[0], "help": v[1]} for k, v in MAPPINGS.items()],
        "thresholds": [{"key": k, "label": v[0], "help": v[1], "type": v[2].__name__} for k, v in THRESHOLDS.items()],
        "custom_types": list(CUSTOM_TYPES),
    }


def _slug(label: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
    return (s if s and not s[0].isdigit() else f"f_{s}")[:40] or "field"


def clean(data: dict) -> dict:
    """Validate and normalise settings before saving. Raises ValueError with every problem found."""
    _ensure_registered()
    data = upgrade(data)
    base = defaults()
    out: dict = {"format": FORMAT, "texts": {}, "field_rules": {}, "patterns": {}, "columns": {}, "mappings": {},
                 "custom_fields": [], "thresholds": {}, "rejection_reasons": []}
    problems: list[str] = []
    for k in TEXTS:
        v = (data.get("texts") or {}).get(k, base["texts"][k])
        if not isinstance(v, str) or not v.strip():
            problems.append(f"{TEXTS[k][0]} can't be empty")
        out["texts"][k] = (v or "").strip("\n") + ("\n" if k == "llm_prompt" and v and not split_bullets(v)[1] else "")
    for k, f in FIELDS.items():
        r = (data.get("field_rules") or {}).get(k, base["field_rules"][k]) or {}
        rule = r.get("ai_rule") if isinstance(r.get("ai_rule"), str) else ""
        labels = [x.strip() for x in r.get("labels") or [] if isinstance(x, str) and x.strip()]
        if f.ai == "no" and (rule.strip() or labels):
            problems.append(f"{f.label}: the AI doesn't read this field, so it can't have an AI rule")
        out["field_rules"][k] = {"ai_rule": "\n".join(_rule_bullets(rule)), "labels": labels}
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
    for k in COLUMNS:
        words = (data.get("columns") or {}).get(k, base["columns"][k])
        words = [w.strip().lower() for w in words if isinstance(w, str) and w.strip()]
        if not words:
            problems.append(f"Column headings for {k.replace('_', ' ')}: add at least one word")
        out["columns"][k] = words
    for k in MAPPINGS:
        m = (data.get("mappings") or {}).get(k, base["mappings"][k])
        out["mappings"][k] = {str(a).strip().upper(): str(b).strip() for a, b in (m or {}).items() if str(a).strip() and str(b).strip()}
    seen: set[str] = set()
    for c in data.get("custom_fields") or []:
        label = (c.get("label") or "").strip()
        if not label:
            problems.append("Every custom field needs a name")
            continue
        key = _slug(c.get("key") or label)
        while key in seen:
            key = f"{key}_2"
        seen.add(key)
        typ = c.get("type") if c.get("type") in CUSTOM_TYPES else "text"
        level = c.get("level") if c.get("level") in CUSTOM_LEVELS else "quote"
        labels = [x.strip() for x in c.get("labels") or [] if isinstance(x, str) and x.strip()]
        for x in labels:
            try:
                re.compile(x)
            except re.error as exc:
                problems.append(f"{label}: label '{x}' is not a valid pattern ({exc})")
        out["custom_fields"].append({"key": key, "label": label, "type": typ, "level": level,
                                     "required": bool(c.get("required")), "labels": labels,
                                     "ai_rule": (c.get("ai_rule") or "").strip()})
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
    out["builtin"] = builtin()  # the built-in rules this version was saved against (see follow_builtin)
    return out
