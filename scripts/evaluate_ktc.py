"""Score a run_folder.py result against an answer table in the CE team's KTC CE Quotes columns.

    python scripts/evaluate_ktc.py answer_key.json run.json [--details details.md]

answer_key.json: list of rows with the spreadsheet's column names plus "file" (path relative to the run root).
Rows of the same file are matched to the system's rows for that file (merged PDFs give several) by model,
total and date. Money must match within $1; Discount is compared as an amount (sign ignored: it is always
subtracted); Margin % within 0.1 point; names by word overlap; Options by word-overlap F1.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

MONEY = ["Base Price", "Discount", "Subtotal", "Sales Tax / Fee", "Total Price", "Margin by $"]
STOP = {"inc", "llc", "co", "company", "the", "and", "of", "equipment", "tractor", "tractors"}


def num(v):
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None


def words(s, stop=STOP):
    return {w for w in re.findall(r"[a-z0-9]+", str(s or "").lower()) if w not in stop and len(w) > 1}


def same_name(a, b):
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.5


def same_model(a, b):
    x, y = re.sub(r"[^A-Z0-9]", "", str(a or "").upper()), re.sub(r"[^A-Z0-9]", "", str(b or "").upper())
    return bool(x and y) and (x == y or (min(len(x), len(y)) >= 5 and (x.startswith(y) or y.startswith(x))))


KINDS = ["bucket", "fork", "warranty", "coupler", "thumb", "grapple", "auger", "mulcher", "cutter", "mower", "blade",
         "breaker", "hammer", "trencher", "rake", "broom", "telematic", "protection", "guard", "door", "radio", "ksr",
         "fan", "track", "cab", "harness", "kit", "plate", "tooth", "edge", "trailer", "insurance", "grinder", "tiller"]


def _option_items(text):
    parts = [p for p in re.split(r"[;,]|\band\b", str(text or "")) if re.search(r"[A-Za-z]{3}", p)]
    out = []
    for p in parts:
        low = p.lower().replace("”", '"').replace("''", '"')
        nums = set(re.findall(r"(\d{2,3})\s*(?:\"|-?\s*in(?:ch)?\b|'')", low)) | set(re.findall(r"(\d)\s*-?\s*(?:yr|year)", low))
        kinds = {k for k in KINDS if k in low}
        if nums or kinds:
            out.append((nums, kinds))
    return out


def options_f1(a, b):
    """Options as items: an expected item is found when a system option shares its type (bucket, forks, warranty...)
    and, when the item has a size or term (36-inch, 2-year), that number too."""
    want, got = _option_items(a), _option_items(b)
    if not want and not got:
        return 1.0
    if not want or not got:
        return 0.0
    def hit(w, g):
        return bool(w[1] & g[1]) and (not w[0] or bool(w[0] & g[0]))
    recall = sum(any(hit(w, g) for g in got) for w in want) / len(want)
    precision = sum(any(hit(w, g) for w in want) for g in got) / len(got)
    return 0.0 if not recall + precision else 2 * recall * precision / (recall + precision)


def field_ok(f, want, got):
    if f in ("Discount", "Sales Tax / Fee") and num(want) == 0 and got in (None, "", 0, 0.0):
        return True  # "no discount" / "no tax": 0 and blank mean the same
    if f in MONEY:
        if isinstance(want, str) or isinstance(got, str):
            return str(want).strip().upper() == str(got).strip().upper()
        w, g = num(want), num(got)
        if w is None or g is None:
            return False
        return abs(abs(w) - abs(g)) <= 1.0 if f == "Discount" else abs(w - g) <= 1.0
    if f == "Margin by %":
        w, g = num(want), num(got)
        return w is not None and g is not None and abs(w - g) <= 0.001
    if f == "Model":
        return same_model(want, got)
    if f in ("Dealer Name", "Customer Name"):
        return same_name(want, got)
    if f == "Quote Date":
        return str(want)[:10] == str(got or "")[:10]
    return str(want).strip().upper() == str(got or "").strip().upper()


FIELDS = ["Quote Date", "Series", "Model", "Base Price", "Discount", "Subtotal", "Sales Tax / Fee", "Total Price",
          "Margin by $", "Margin by %", "Dealer Name", "Customer Name", "Customer State"]


def _machine_margin(r, f):
    """Margin recomputed on the machine price alone, for sheet rows that define Base Price that way."""
    base, eq, m = num(r.get("Machine Price")), num(r.get("Base Price")), num(r.get("Margin by $"))
    if base is None or eq is None or m is None:
        return None
    net = eq - m
    margin = base - net
    return margin if f == "Margin by $" else (margin / base if base else None)


def match_score(k, r):
    s = 0.0
    s += 3 if same_model(k.get("Model"), r.get("Model")) else 0
    s += 3 if field_ok("Total Price", k.get("Total Price"), r.get("Total Price")) else 0
    s += 2 if field_ok("Base Price", k.get("Base Price"), r.get("Base Price")) else 0
    s += 1 if field_ok("Quote Date", k.get("Quote Date"), r.get("Quote Date")) else 0
    s += 1 if same_name(k.get("Customer Name"), r.get("Customer Name")) else 0
    return s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("key", type=Path)
    ap.add_argument("run", type=Path)
    ap.add_argument("--details", type=Path)
    args = ap.parse_args()
    key = [k for k in json.loads(args.key.read_text()) if k.get("file")]
    run = json.loads(args.run.read_text())
    by_file = defaultdict(list)
    for r in run["rows"]:
        by_file[r["source_file"]].append(r)

    right, scored, filled = Counter(), Counter(), Counter()
    opt_scores, trust_n, trust_ok, missing = [], 0, 0, 0
    base_machine_only = 0
    details = []
    for file in sorted({k["file"] for k in key}):
        wants = [k for k in key if k["file"] == file]
        pool = list(by_file.get(file, []))
        pairs = sorted(((match_score(k, r), i, j) for i, k in enumerate(wants) for j, r in enumerate(pool)), reverse=True)
        used_k, used_r, got_for = set(), set(), {}
        for sc, i, j in pairs:
            if i in used_k or j in used_r or sc <= 0:
                continue
            used_k.add(i), used_r.add(j)
            got_for[i] = pool[j]
        for i, k in enumerate(wants):
            r = got_for.get(i)
            if r is None:
                missing += 1
                details.append((file, k, None, ["NO MATCHING ROW"]))
                continue
            misses = []
            for f in FIELDS:
                want = k.get(f)
                if want in (None, ""):
                    continue
                scored[f] += 1
                filled[f] += r.get(f) not in (None, "")
                if f == "Base Price" and not field_ok(f, want, r.get(f)) and field_ok(f, want, r.get("Machine Price")):
                    right[f] += 1  # the sheet sometimes means the machine alone (options only in Subtotal)
                    base_machine_only += 1
                    continue
                if f in ("Margin by $", "Margin by %") and r.get("Machine Price") is not None and not field_ok(f, want, r.get(f)):
                    alt = _machine_margin(r, f)
                    if alt is not None and field_ok(f, want, alt):
                        right[f] += 1
                        continue
                if field_ok(f, want, r.get(f)):
                    right[f] += 1
                else:
                    misses.append(f"{f}: want {want!r} got {r.get(f)!r}")
            if k.get("Options"):
                f1 = options_f1(k["Options"], r.get("Options"))
                opt_scores.append(f1)
                if f1 < 0.6:
                    misses.append(f"Options: want {k['Options']!r} got {r.get('Options')!r}")
            if r.get("Status") in ("extracted", "approved"):
                trust_n += 1
                key_fields = [f for f in ("Model", "Base Price", "Total Price", "Dealer Name") if k.get(f) not in (None, "")]
                ok = all(field_ok(f, k[f], r.get(f)) or (f == "Base Price" and field_ok(f, k[f], r.get("Machine Price")))
                         for f in key_fields)
                trust_ok += ok
                if not ok:
                    misses.insert(0, "AUTO-ACCEPTED WITH A WRONG KEY FIELD")
            details.append((file, k, r, misses))

    n = len(key)
    print(f"ROWS    {n} expected, {n - missing} matched to a system row, {missing} missing")
    print("FIELDS  (correct / expected; filled = any value given)")
    for f in FIELDS:
        if scored[f]:
            print(f"  {f:<16} {right[f]:>4}/{scored[f]:<4} {right[f] / scored[f]:>5.0%}   filled {filled[f] / scored[f]:>4.0%}")
    if opt_scores:
        print(f"  {'Options (F1)':<16} {sum(opt_scores) / len(opt_scores):>10.0%} over {len(opt_scores)} rows")
    print(f"  (Base Price matched as the machine alone in {base_machine_only} rows; as machine + options in the rest)")
    exact = sum(1 for _f, _k, r, m in details if r is not None and not m)
    print(f"ALL FIELDS RIGHT  {exact}/{n} rows ({exact / n:.0%})")
    print(f"TRUST   auto-accepted {trust_n}/{n}; model, base, total and dealer all right: {trust_ok}/{trust_n}"
          f" ({trust_ok / max(trust_n, 1):.0%})")
    print(f"RUN     {run.get('seconds')}s, ${run.get('cost')}")
    if args.details:
        lines = ["| file | key row | status | problems |", "|---|---|---|---|"]
        for file, k, r, misses in details:
            if misses:
                lines.append(f"| {file} | {k.get('row')} | {r.get('Status') if r else '-'} | {'; '.join(misses)} |")
        args.details.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
