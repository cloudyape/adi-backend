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

# Extra fields every install reads out of the box (editable and removable on the Settings page). Chosen from the
# labels most often printed on dealer quotes. `labels` are patterns for the words printed before the value.
DEFAULT_FIELDS_VERSION = 1  # bump when adding defaults: existing settings then gain the new ones once
DEFAULT_CUSTOM_FIELDS: list[dict] = [
    {"key": "salesperson", "label": "Salesperson", "type": "text", "level": "quote",
     "labels": [r"sales\s*person", r"salesman", r"sales\s*rep(?:resentative)?", r"sales\s*consultant", r"quoted\s+by",
                r"prepared\s+by"],
     "words": ["Salesperson", "Salesman", "Sales Rep", "Quoted By", "Prepared By"],
     "ai_rule": "The dealership employee who prepared or sold the quote (a person's name, not the dealership)."},
    {"key": "customer_number", "label": "Customer #", "type": "text", "level": "quote",
     "labels": [r"customer\s*(?:#|no\.?|number)", r"cust\.?\s*(?:#|no\.?)", r"account\s*(?:#|no\.?|number)"],
     "words": ["Customer #", "Customer No.", "Account #"],
     "ai_rule": "The dealer's account / customer number for the buyer."},
    {"key": "total_cash_price", "label": "Total cash price", "type": "number", "level": "quote",
     "labels": [r"total\s*cash\s*price", r"cash\s*price"],
     "words": ["Total Cash Price", "Cash Price"],
     "ai_rule": "The printed cash price of the deal before trade-in, payoff and down payment."},
    {"key": "doc_fee", "label": "Doc / setup fee", "type": "number", "level": "quote",
     "labels": [r"doc(?:ument(?:ation)?)?\.?\s*fees?(?:\s*(?:and|&)\s*set\s*-?\s*up\s*fees?)?", r"set\s*-?\s*up\s*fees?",
                r"(?:dealer\s*)?prep(?:aration)?\s*fees?"],
     "words": ["Doc Fee", "Document Fee and Set Up Fee", "Setup Fee", "Prep Fee"],
     "ai_rule": "Documentation, setup or preparation fee charged on the quote."},
    {"key": "payoff_amount", "label": "Trade payoff", "type": "number", "level": "quote",
     "labels": [r"pay\s*-?\s*off\s*amount", r"trade(?:[\s-]*in)?\s*pay\s*-?\s*off", r"lien\s*pay\s*-?\s*off", r"payoff"],
     "words": ["Payoff Amount", "Trade Payoff", "Lien Payoff"],
     "ai_rule": "Loan payoff owed on the trade-in, added back to the amount due (positive number)."},
    {"key": "amount_due", "label": "Balance due", "type": "number", "level": "quote",
     "labels": [r"total\s*amount\s*due", r"balance\s*(?:due|owed|to\s*be\s*paid(?:\s*by)?)", r"amount\s*(?:due|owing)",
                r"net\s*(?:due|amount\s*due)", r"cash\s*due"],
     "words": ["Total Amount Due", "Balance Due", "Balance Owed", "Balance to be Paid by", "Amount Due"],
     "ai_rule": "What the customer still has to pay after trade-in, payoff and down payment."},
    {"key": "amount_financed", "label": "Amount financed", "type": "number", "level": "quote",
     "labels": [r"amount\s*financed", r"amount\s*to\s*(?:be\s*)?financed?"],
     "words": ["Amount Financed", "Amount to Finance"],
     "ai_rule": "The amount financed, when the quote shows financing."},
    {"key": "finance_apr", "label": "Finance APR %", "type": "number", "level": "quote",
     "labels": [r"apr\b", r"annual\s*percentage\s*rate", r"interest\s*rate", r"finance\s*rate"],
     "words": ["APR", "Rate", "Interest Rate"],
     "ai_rule": "The finance rate in percent (0 for a 0% offer), when the quote shows financing."},
    {"key": "finance_term_months", "label": "Finance term (months)", "type": "number", "level": "quote",
     "labels": [r"term\s*\(?(?:in\s*)?months?\)?", r"finance\s*term", r"no\.?\s*of\s*payments"],
     "words": ["Term (months)", "Finance Term", "No. of Payments"],
     "ai_rule": "The finance term in months, when the quote shows financing."},
    {"key": "monthly_payment", "label": "Monthly payment", "type": "number", "level": "quote",
     "labels": [r"monthly\s*payment", r"est(?:imated)?\.?\s*(?:monthly\s*)?payment", r"payment\s*amount"],
     "words": ["Monthly Payment", "Est. Payment", "Payment Amount"],
     "ai_rule": "The monthly payment, when the quote shows financing."},
    {"key": "tax_exempt_cert", "label": "Tax-exempt cert #", "type": "text", "level": "quote",
     "labels": [r"exempt\s*tax\s*cert(?:ificate)?\s*#?", r"tax\s*exempt(?:ion)?\s*(?:cert(?:ificate)?|#|no\.?|number)",
                r"ag\s*exempt(?:ion)?\s*(?:#|no\.?|number)"],
     "words": ["Exempt Tax Cert #", "Tax Exemption #", "Ag Exemption #"],
     "ai_rule": "The buyer's sales-tax exemption certificate number (farm / ag exemptions)."},
    {"key": "delivery_date", "label": "Delivery date", "type": "date", "level": "quote",
     "labels": [r"delivery\s*date", r"est(?:imated)?\.?\s*delivery", r"ship\s*date", r"date\s*of\s*delivery"],
     "words": ["Delivery Date", "Est. Delivery", "Ship Date"],
     "ai_rule": "The promised or estimated delivery date."},
    {"key": "year", "label": "Year", "type": "number", "level": "line",
     "labels": [r"model\s*year", r"year", r"yr"],
     "words": ["Year", "Model Year", "Yr"],
     "ai_rule": "The machine's model year (four digits), when printed."},
    {"key": "condition", "label": "New / used", "type": "text", "level": "line",
     "labels": [r"condition", r"new\s*/\s*used"],
     "words": ["Condition", "New / Used"],
     "ai_rule": "'New' or 'Used' as printed for the machine."},
    {"key": "hours", "label": "Hours", "type": "number", "level": "line",
     "labels": [r"hours", r"hrs\.?", r"hour\s*meter"],
     "words": ["Hours", "Hrs", "Hour Meter"],
     "ai_rule": "The machine's hour-meter reading (used machines), when printed."},
]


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


@dataclass(frozen=True)
class CheckSpec:
    key: str
    label: str
    group: str
    severity: str  # critical | error | warning, or "auto" (decided per document by the check itself)
    help: str = ""

    @property
    def severities(self) -> tuple[str, ...]:
        return ("auto", *SEVERITIES) if self.severity == "auto" else SEVERITIES


SEVERITIES = ("critical", "error", "warning")
CHECKS: dict[str, CheckSpec] = {}  # built-in checks written in code: they can be switched off or given another severity
FORMULAS: list[dict] = []  # built-in checks written as formulas (app.pipeline.formulas): editable like any other


def register_check(key: str, label: str, group: str, severity: str, help: str = "") -> None:
    CHECKS[key] = CheckSpec(key, label, group, severity, help)


def register_formula(key: str, label: str, formula: str, severity: str, help: str = "") -> None:
    FORMULAS[:] = [f for f in FORMULAS if f["key"] != key] + [
        {"key": key, "label": label, "formula": formula, "severity": severity, "help": help, "enabled": True}]


def _default_validations() -> dict:
    return {"checks": {k: {"enabled": True, "severity": c.severity} for k, c in CHECKS.items()},
            "formulas": [dict(f) for f in FORMULAS]}


def check_setting(key: str) -> tuple[bool, str]:
    """(switched on, severity) of a built-in check in the current settings."""
    c = ((_data().get("validations") or {}).get("checks") or {}).get(key)
    if c is None:
        return True, CHECKS[key].severity
    spec = CHECKS[key]
    return bool(c.get("enabled", True)), c.get("severity") if c.get("severity") in spec.severities else spec.severity


def formula_checks() -> list[dict]:
    v = _data().get("validations")
    return [dict(f) for f in (FORMULAS if v is None else v.get("formulas") or [])]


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
    data = _data()
    fields = data["custom_fields"] if "custom_fields" in data else DEFAULT_CUSTOM_FIELDS  # no settings: the built-ins
    return [f for f in fields or [] if level is None or f.get("level") == level]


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
    out.extend(custom_field_prompt(c) for c in custom_fields())
    return intro + "\n".join(out)


def readable_label(pattern: str) -> str:
    """A label pattern as the words it matches, for the AI prompt: r"sales\\s*rep(?:resentative)?" -> "sales rep"."""
    s = re.sub(r"\(\?:[^()]*\)\?", "", pattern)  # optional groups
    s = re.sub(r"\\s[*+?]?", " ", s)
    s = re.sub(r"\[[^\]]*\][*+?]?|\\b|\\\.|\(\?:|[()?*+^$|\\]", lambda m: "." if m.group(0) == "\\." else "", s)
    return re.sub(r"\s+", " ", s).strip(" .")


def custom_field_prompt(c: dict) -> str:
    where = "machines[].custom_fields" if c.get("level") == "line" else "custom_fields"
    kind = {"yesno": "true/false", "date": "date as YYYY-MM-DD"}.get(c.get("type"), c.get("type"))
    line = f"- {where}.{c['key']} = {c['label']} ({kind}, null when not printed)."
    if (c.get("ai_rule") or "").strip():
        line += " " + c["ai_rule"].strip()
    words = c.get("words") or list(dict.fromkeys(w for w in (readable_label(x) for x in c.get("labels") or []) if w))
    if words:
        line += " It may be labelled " + ", ".join(f'"{x}"' for x in words) + "."
    return line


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
        "custom_fields": [dict(f, required=False) for f in DEFAULT_CUSTOM_FIELDS],
        "default_fields": DEFAULT_FIELDS_VERSION,
        "thresholds": {k: getattr(s, k) for k in THRESHOLDS},
        "rejection_reasons": list(DEFAULT_REJECTION_REASONS),
        "validations": _default_validations(),
        "builtin": builtin(),
    }


def upgrade(data: dict) -> dict:
    """Settings saved before the prompt was split into field rules hold the whole prompt in texts.llm_prompt:
    give each rule that is still the built-in one back to its field, and keep the rest as general rules."""
    if not data:
        return data
    _ensure_registered()
    data = _fill_missing(_drop_india(data))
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
    return {"field_rules": {k: v["ai_rule"] for k, v in _default_field_rules().items()}, "llm_prompt": _default_general(),
            "formulas": {f["key"]: f["formula"] for f in FORMULAS}}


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
    out = {**data, "field_rules": rules, "texts": texts, "builtin": now}
    if data.get("validations") and "formulas" in base:  # unedited built-in formulas follow the code too
        forms = []
        for f in data["validations"].get("formulas") or []:
            k = f.get("key")
            unedited = k in base["formulas"] and (f.get("formula") or "").strip() == (base["formulas"].get(k) or "").strip()
            if unedited and k not in now["formulas"]:
                continue  # a built-in check the code no longer has
            if unedited:
                f = {**f, "formula": now["formulas"][k]}
            forms.append(f)
        out["validations"] = {**data["validations"], "formulas": forms}
    return out


# Label words saved before the app became US-only (Indian GST / HSN): taken out of every saved version
_INDIA_FRAGMENTS = {"tax_label": {r"total\s+gst": r"sales\s+tax"}}
_INDIA_WORDS = {"tax_rate": {"gst %", "gst%", "gst rate"}}


def _drop_india(data: dict) -> dict:
    pats, cols = data.get("patterns") or {}, data.get("columns") or {}
    stale = any(f in (pats.get(k) or []) for k, m in _INDIA_FRAGMENTS.items() for f in m) or "hsn_sac" in cols or \
        any(w in (cols.get(k) or []) for k, ws in _INDIA_WORDS.items() for w in ws)
    if not stale:
        return data
    out = dict(data)
    out["patterns"] = dict(pats)
    for k, m in _INDIA_FRAGMENTS.items():
        if k in pats:
            out["patterns"][k] = list(dict.fromkeys(m.get(f, f) for f in pats[k]))
    if cols:
        out["columns"] = {k: [w for w in v if w not in _INDIA_WORDS.get(k, ())] for k, v in cols.items() if k != "hsn_sac"}
    return out


def _fill_missing(data: dict) -> dict:
    """Settings saved before a pattern / column / field became editable don't mention it: use its built-in value."""
    missing_patterns = [k for k in PATTERNS if k not in (data.get("patterns") or {})]
    missing_columns = [k for k in COLUMNS if k not in (data.get("columns") or {})] if "columns" in data else []
    missing_rules = [k for k in FIELDS if k not in (data.get("field_rules") or {})] if "field_rules" in data else []
    val = data.get("validations")
    missing_checks = val is None or any(k not in (val.get("checks") or {}) for k in CHECKS)
    new_defaults = (data.get("default_fields") or 0) < DEFAULT_FIELDS_VERSION
    if not (missing_patterns or missing_columns or missing_rules or missing_checks or new_defaults):
        return data
    out = dict(data)
    if new_defaults:  # built-in fields added since these settings were saved: add them once (deleting one later sticks)
        have = {c.get("key") for c in data.get("custom_fields") or []}
        out["custom_fields"] = list(data.get("custom_fields") or []) + [
            dict(f, required=False) for f in DEFAULT_CUSTOM_FIELDS if f["key"] not in have]
        out["default_fields"] = DEFAULT_FIELDS_VERSION
    if val is None:
        out["validations"] = _default_validations()
    elif missing_checks:
        out["validations"] = {**val, "checks": {**_default_validations()["checks"], **(val.get("checks") or {})}}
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
        "checks": [{"key": c.key, "label": c.label, "group": c.group, "help": c.help, "severities": list(c.severities)}
                   for c in CHECKS.values()],
        "severities": list(SEVERITIES),
        "variables": [{"key": k, "label": v} for k, v in _variables().items()],
    }


def _variables() -> dict[str, str]:
    from app.pipeline.formulas import VARIABLES

    return VARIABLES


def _slug(label: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
    return (s if s and not s[0].isdigit() else f"f_{s}")[:40] or "field"


def clean(data: dict) -> dict:
    """Validate and normalise settings before saving. Raises ValueError with every problem found."""
    _ensure_registered()
    data = upgrade(data)
    base = defaults()
    out: dict = {"format": FORMAT, "texts": {}, "field_rules": {}, "patterns": {}, "columns": {}, "mappings": {},
                 "custom_fields": [], "thresholds": {}, "rejection_reasons": [],
                 "default_fields": data.get("default_fields") or DEFAULT_FIELDS_VERSION}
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
                                     "ai_rule": (c.get("ai_rule") or "").strip(),
                                     "words": [w.strip() for w in c.get("words") or [] if isinstance(w, str) and w.strip()]})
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
    out["validations"] = _clean_validations(data.get("validations") or base["validations"], problems,
                                           out["custom_fields"])
    if problems:
        raise ValueError("; ".join(problems))
    out["builtin"] = builtin()  # the built-in rules this version was saved against (see follow_builtin)
    return out


def _clean_validations(v: dict, problems: list[str], custom: list[dict] = ()) -> dict:
    from app.pipeline.formulas import custom_names, parse_any

    checks = {}
    for k, c in CHECKS.items():
        got = (v.get("checks") or {}).get(k) or {}
        sev = got.get("severity") if got.get("severity") in c.severities else c.severity
        checks[k] = {"enabled": bool(got.get("enabled", True)), "severity": sev}
    forms, seen = [], set(CHECKS)
    for f in v.get("formulas") or []:
        label = (f.get("label") or "").strip()
        text = " ".join((f.get("formula") or "").split())
        if not label and not text:
            continue
        if not label:
            problems.append(f"Check '{text}' needs a name")
            continue
        try:
            parse_any(text, custom_names(list(custom)))
        except ValueError as exc:
            problems.append(f"Check '{label}': {exc}")
        key = _slug(f.get("key") or label)
        while key in seen:
            key = f"{key}_2"
        seen.add(key)
        forms.append({"key": key, "label": label, "formula": text,
                      "severity": f.get("severity") if f.get("severity") in SEVERITIES else "error",
                      "help": (f.get("help") or "").strip(), "enabled": bool(f.get("enabled", True))})
    return {"checks": checks, "formulas": forms}
