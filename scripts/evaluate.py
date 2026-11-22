"""Score a run (scripts/run_packet.py output) against hand-labelled ground truth.

    python scripts/evaluate.py labels.json results.json [--details details.md]

labels.json is a list of {start, end, kind, dealer, quote_number, date, model, base_price, options:[{price}],
total, duplicate_of_start, ...}; the labelling guide is kept with the data, outside the repo.

Reports:
  split   - quote start pages found (precision / recall) and exact page-range matches
  fields  - per field: correct / labelled, and how often the system produced any value
  trust   - of the quotes the system auto-accepted, how many have dealer, number and total right
            (the number that matters: an auto-accepted wrong total is worse than a review)
  status  - what the system did with each kind of document
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

FINANCIAL = {"quote", "sales_order", "invoice", "bill_of_sale", "purchase_order"}
STOP = {"inc", "llc", "co", "company", "the", "corp", "corporation", "ltd", "of", "and"}


def alnum(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def tokens(s) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", str(s or "").lower()) if t not in STOP}


def same_dealer(a, b) -> bool:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return False
    return alnum(a) in alnum(b) or alnum(b) in alnum(a) or len(ta & tb) / min(len(ta), len(tb)) >= 0.5


def same_number(a, b) -> bool:
    if alnum(a) and alnum(a) == alnum(b):
        return True
    da, db = re.sub(r"\D", "", str(a or "")), re.sub(r"\D", "", str(b or ""))
    return len(da) >= 4 and da == db


def same_amount(a, b, tol=1.0) -> bool:
    try:
        return a is not None and b is not None and abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def same_model(a, b) -> bool:
    x, y = alnum(a), alnum(b)
    return bool(x and y) and min(len(x), len(y)) >= 3 and (x == y or x.startswith(y) or y.startswith(x))


def options_f1(label_opts, pred_opts) -> float | None:
    want = Counter(round(float(o["price"]), 2) for o in label_opts or [] if o.get("price"))
    if not want:
        return None
    got = Counter(round(float(o["price"]), 2) for o in pred_opts or [] if o.get("price"))
    hit = sum((want & got).values())
    if not hit:
        return 0.0
    p, r = hit / sum(got.values()), hit / sum(want.values())
    return 2 * p * r / (p + r)


def predicted_fields(data: dict | None) -> dict:
    data = data or {}
    items = data.get("line_items") or []
    main = max(items, key=lambda li: li.get("base_price") or li.get("amount") or 0, default={})
    opts = [o for li in items for o in li.get("options") or []]
    return {
        "dealer": (data.get("vendor") or {}).get("name"), "quote_number": data.get("document_number"),
        "date": data.get("document_date"), "total": data.get("total"), "model": main.get("model"),
        "base_price": main.get("base_price"), "options": opts,
    }


CHECKS = {
    "dealer": same_dealer, "quote_number": same_number, "date": lambda a, b: bool(a) and a == b,
    "total": same_amount, "model": same_model, "base_price": same_amount,
}


def overlap(a, b) -> int:
    return max(0, min(a["end"], b["end"]) - max(a["start"], b["start"]) + 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("labels", type=Path)
    ap.add_argument("results", type=Path)
    ap.add_argument("--details", type=Path)
    args = ap.parse_args()
    labels = sorted(json.loads(args.labels.read_text()), key=lambda d: d["start"])
    run = json.loads(args.results.read_text())
    preds = sorted(run["documents"], key=lambda d: d["start"])

    # ---- split ----
    ls, ps = {d["start"] for d in labels}, {d["start"] for d in preds}
    exact = {(d["start"], d["end"]) for d in labels} & {(d["start"], d["end"]) for d in preds}
    fin_labels = [d for d in labels if d["kind"] in FINANCIAL]
    fin_exact = sum((d["start"], d["end"]) in exact for d in fin_labels)
    print(f"SPLIT   labelled documents {len(labels)} (financial {len(fin_labels)}), system produced {len(preds)}")
    print(f"        start pages: precision {len(ls & ps) / len(ps):.0%}  recall {len(ls & ps) / len(ls):.0%}")
    print(f"        exact page range: {len(exact)}/{len(labels)} all, {fin_exact}/{len(fin_labels)} financial")

    # ---- fields ----
    scored, correct, produced = Counter(), Counter(), Counter()
    opt_scores, trust_ok, trust_n = [], 0, 0
    status_by_kind = defaultdict(Counter)
    rows = []
    for lab in labels:
        match = max(preds, key=lambda p: overlap(lab, p), default=None)
        status = match["status"] if match and overlap(lab, match) else "missing"
        status_by_kind[lab["kind"]][status] += 1
        if lab["kind"] not in FINANCIAL or lab.get("duplicate_of_start") or not match:
            continue
        got = predicted_fields(match.get("data"))
        misses = []
        for f, ok in CHECKS.items():
            want = lab.get(f)
            if want in (None, ""):
                continue
            scored[f] += 1
            produced[f] += got[f] not in (None, "")
            if ok(want, got[f]):
                correct[f] += 1
            else:
                misses.append(f"{f}: want {want!r} got {got[f]!r}")
        f1 = options_f1(lab.get("options"), got["options"])
        if f1 is not None:
            opt_scores.append(f1)
            if f1 < 1:
                misses.append(f"options F1 {f1:.2f}")
        if status == "extracted":
            trust_n += 1
            key_ok = all(CHECKS[f](lab[f], got[f]) for f in ("dealer", "quote_number", "total") if lab.get(f) not in (None, ""))
            trust_ok += key_ok
            if not key_ok:
                misses.insert(0, "AUTO-ACCEPTED WITH A WRONG KEY FIELD")
        exact_split = (lab["start"], lab["end"]) == (match["start"], match["end"])
        rows.append((lab, match, status, exact_split, misses))

    print("\nFIELDS  (correct / labelled; 'filled' = system gave any value)")
    for f in [*CHECKS, "options"]:
        if f == "options":
            n = len(opt_scores)
            print(f"  {'options (F1)':<13} {sum(opt_scores) / n:.0%} mean over {n} quotes" if n else "  options       -")
            continue
        n = scored[f]
        print(f"  {f:<13} {correct[f]:>3}/{n:<3} {correct[f] / n:>5.0%}   filled {produced[f] / n:>4.0%}" if n else f"  {f:<13} -")
    n_fin = len(rows)
    print(f"\nTRUST   auto-accepted {trust_n}/{n_fin} financial documents ({trust_n / max(n_fin, 1):.0%} straight-through)")
    if trust_n:
        print(f"        of those, dealer + number + total all right: {trust_ok}/{trust_n} ({trust_ok / trust_n:.0%})")
    print("\nSTATUS  by labelled kind")
    for kind, c in sorted(status_by_kind.items()):
        print(f"  {kind:<16} " + ", ".join(f"{k} {v}" for k, v in c.most_common()))
    cost = sum(p.get("cost") or 0 for p in preds)
    print(f"\nRUN     {run.get('seconds')}s, Azure cost ${cost:.2f}")

    if args.details:
        out = ["| pages | kind | dealer | status | split ok | problems |", "|---|---|---|---|---|---|"]
        for lab, match, status, ok, misses in rows:
            out.append(f"| {lab['start']}-{lab['end']} (got {match['start']}-{match['end']}) | {lab['kind']} | "
                       f"{lab.get('dealer') or ''} | {status} | {'yes' if ok else 'NO'} | {'; '.join(misses)} |")
        args.details.write_text("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
