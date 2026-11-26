"""Saving, activating and comparing versions of the editable extraction settings (see app.tuning)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app import tuning
from app.models import SettingsVersion


def ensure_seeded(session: Session) -> SettingsVersion:
    """Version 1 = the built-in defaults, active, the first time the app starts."""
    _snapshot_old_versions(session)
    current = session.scalar(select(SettingsVersion).where(SettingsVersion.active.is_(True)))
    if current is not None:
        return current
    latest = session.scalar(select(SettingsVersion).order_by(SettingsVersion.version.desc()))
    if latest is not None:  # versions exist but none is active (shouldn't happen): use the newest
        latest.active, latest.activated_at = True, datetime.now(timezone.utc)
        session.commit()
        return latest
    v = SettingsVersion(version=1, data=tuning.defaults(), note="Default (built-in values)", created_by="system",
                        active=True, activated_at=datetime.now(timezone.utc))
    session.add(v)
    session.commit()
    return v


def _snapshot_old_versions(session: Session) -> None:
    """Versions saved before rules followed the code have no built-in snapshot. Until now every version copied its
    unedited rules from version 1, so version 1's rules are the built-in text they were saved against."""
    try:
        versions = session.scalars(select(SettingsVersion).order_by(SettingsVersion.version)).all()
    except (OperationalError, ProgrammingError):
        session.rollback()
        return
    old = [v for v in versions if v.data and "builtin" not in v.data]
    if not old:
        return
    first = tuning.upgrade(versions[0].data)
    snap = {"field_rules": {k: (r or {}).get("ai_rule") or "" for k, r in (first.get("field_rules") or {}).items()},
            "llm_prompt": (first.get("texts") or {}).get("llm_prompt") or ""}
    for v in old:
        v.data = {**v.data, "builtin": snap}
    session.commit()


def active(session: Session) -> SettingsVersion | None:
    try:
        return session.scalar(select(SettingsVersion).where(SettingsVersion.active.is_(True)))
    except (OperationalError, ProgrammingError):  # table not created yet (scripts / tests without init_db)
        session.rollback()
        return None


def active_data(session: Session) -> tuple[dict | None, int | None]:
    v = active(session)
    return (v.data, v.version) if v else (None, None)


def get(session: Session, version: int) -> SettingsVersion:
    v = session.scalar(select(SettingsVersion).where(SettingsVersion.version == version))
    if v is None:
        raise LookupError(f"settings version {version} not found")
    return v


def _next_number(session: Session) -> int:
    return (session.scalar(select(func.max(SettingsVersion.version))) or 0) + 1


def _activate(session: Session, v: SettingsVersion) -> None:
    for other in session.scalars(select(SettingsVersion).where(SettingsVersion.active.is_(True))):
        other.active = False
    v.active, v.activated_at = True, datetime.now(timezone.utc)


def save(session: Session, data: dict, note: str | None, created_by: str | None, based_on: int | None,
         activate: bool = False) -> SettingsVersion:
    """A change is always a new version. Raises ValueError when a value is invalid."""
    v = SettingsVersion(version=_next_number(session), data=tuning.clean(data), note=(note or "").strip() or None,
                        created_by=created_by, based_on=based_on)
    session.add(v)
    session.flush()
    if activate:
        _activate(session, v)
    session.commit()
    return v


def activate(session: Session, version: int, by: str | None) -> SettingsVersion:
    """Make a version the one in use. A draft that was never used is activated as it is; going back to a version
    that was used before (a revert) makes a copy of it, so the history reads "v5 = revert to v3"."""
    v = get(session, version)
    if v.active:
        return v
    if v.activated_at is None:
        _activate(session, v)
        session.commit()
        return v
    copy = SettingsVersion(version=_next_number(session), data=v.data, note=f"Revert to v{v.version}", created_by=by,
                           based_on=v.version)
    session.add(copy)
    session.flush()
    _activate(session, copy)
    session.commit()
    return copy


def reset_to_defaults(session: Session, by: str | None, activate: bool = False) -> SettingsVersion:
    return save(session, tuning.defaults(), "Reset to built-in defaults", by, None, activate)


def out(v: SettingsVersion, with_data: bool = False) -> dict:
    d = {"version": v.version, "note": v.note, "created_by": v.created_by, "created_at": v.created_at,
         "based_on": v.based_on, "active": v.active, "activated_at": v.activated_at,
         "status": "active" if v.active else ("previously used" if v.activated_at else "draft")}
    if with_data:
        d["data"] = tuning.upgrade(v.data)
    return d


def diff(a: dict, b: dict) -> list[dict]:
    """What changed from settings `a` to `b`, setting by setting, for the compare view."""
    a, b = tuning.upgrade(a), tuning.upgrade(b)
    schema = tuning.schema()
    label = {("texts", s["key"]): s["label"] for s in schema["texts"]} | \
        {("patterns", s["key"]): s["label"] for s in schema["patterns"]} | \
        {("mappings", s["key"]): s["label"] for s in schema["mappings"]} | \
        {("thresholds", s["key"]): s["label"] for s in schema["thresholds"]}
    out_: list[dict] = []
    for group in ("texts", "patterns", "mappings", "thresholds"):
        keys = list(dict.fromkeys([*(a.get(group) or {}), *(b.get(group) or {})]))
        for k in keys:
            va, vb = (a.get(group) or {}).get(k), (b.get(group) or {}).get(k)
            if va == vb:
                continue
            item = {"group": group, "key": k, "label": label.get((group, k), k)}
            if group == "texts":
                item |= {"kind": "text", "before": va or "", "after": vb or ""}
            elif group == "patterns":
                sa, sb = list(va or []), list(vb or [])
                item |= {"kind": "list", "added": [x for x in sb if x not in sa], "removed": [x for x in sa if x not in sb]}
            elif group == "mappings":
                ma, mb = va or {}, vb or {}
                item |= {"kind": "list",
                         "added": [f"{k2} → {mb[k2]}" for k2 in mb if ma.get(k2) != mb[k2]],
                         "removed": [f"{k2} → {ma[k2]}" for k2 in ma if mb.get(k2) != ma[k2]]}
            else:
                item |= {"kind": "value", "before": va, "after": vb}
            out_.append(item)
    for f in schema["fields"]:
        fa = (a.get("field_rules") or {}).get(f["key"]) or {}
        fb = (b.get("field_rules") or {}).get(f["key"]) or {}
        if (fa.get("ai_rule") or "") != (fb.get("ai_rule") or ""):
            out_.append({"group": "field_rules", "key": f["key"], "label": f"{f['label']}: AI rule", "kind": "text",
                         "before": fa.get("ai_rule") or "", "after": fb.get("ai_rule") or ""})
        la, lb = fa.get("labels") or [], fb.get("labels") or []
        if la != lb:
            out_.append({"group": "field_rules", "key": f["key"] + ".labels", "label": f"{f['label']}: label words for the AI",
                         "kind": "list", "added": [x for x in lb if x not in la], "removed": [x for x in la if x not in lb]})
    for k in tuning.COLUMNS:
        ca, cb = (a.get("columns") or {}).get(k) or [], (b.get("columns") or {}).get(k) or []
        if ca != cb:
            out_.append({"group": "columns", "key": k, "label": f"Column headings: {k.replace('_', ' ')}", "kind": "list",
                         "added": [x for x in cb if x not in ca], "removed": [x for x in ca if x not in cb]})
    show = lambda c: f"{c['label']} ({c['type']}, {'each line' if c['level'] == 'line' else 'quote'}" + \
        (", required" if c.get("required") else "") + ")"  # noqa: E731
    cfa = {c["key"]: c for c in a.get("custom_fields") or []}
    cfb = {c["key"]: c for c in b.get("custom_fields") or []}
    added = [show(c) for k, c in cfb.items() if k not in cfa]
    removed = [show(c) for k, c in cfa.items() if k not in cfb]
    changed = [show(c) for k, c in cfb.items() if k in cfa and cfa[k] != c]
    if added or removed or changed:
        out_.append({"group": "custom_fields", "key": "custom_fields", "label": "Custom fields", "kind": "list",
                     "added": added + [f"changed: {x}" for x in changed], "removed": removed})
    ra, rb = a.get("rejection_reasons") or [], b.get("rejection_reasons") or []
    if ra != rb:
        out_.append({"group": "rejection_reasons", "key": "rejection_reasons", "label": "Rejection reasons", "kind": "list",
                     "added": [x for x in rb if x not in ra], "removed": [x for x in ra if x not in rb]})
    va, vb = a.get("validations") or {}, b.get("validations") or {}
    state = lambda c: ("on" if c.get("enabled", True) else "off") + f", {c.get('severity')}"  # noqa: E731
    for c in schema["checks"]:
        ca, cb = (va.get("checks") or {}).get(c["key"]) or {}, (vb.get("checks") or {}).get(c["key"]) or {}
        if ca and cb and state(ca) != state(cb):
            out_.append({"group": "validations", "key": c["key"], "label": f"Check: {c['label']}", "kind": "value",
                         "before": state(ca), "after": state(cb)})
    fa = {f["key"]: f for f in va.get("formulas") or []}
    fb = {f["key"]: f for f in vb.get("formulas") or []}
    shown = lambda f: f"{f['label']}: {f['formula']} ({'on' if f.get('enabled', True) else 'off'}, {f['severity']})"  # noqa: E731
    gone = [shown(f) for k, f in fa.items() if k not in fb or fb[k] != f]
    new = [shown(f) for k, f in fb.items() if k not in fa or fa[k] != f]
    if gone or new:
        out_.append({"group": "validations", "key": "formulas", "label": "Formula checks", "kind": "list",
                     "added": new, "removed": gone})
    return out_
