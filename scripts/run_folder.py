"""Run many files through the real pipeline and job queue, then write the CE team's quote table as JSON.

    ADI_DATABASE_URL=postgresql+psycopg://adi:adi@db:5432/adi_eval \\
    python scripts/run_folder.py files.json out.json --root /data/quotes --pricebook pricebook.xlsx --dealers dealers.json

files.json is a list of paths relative to --root. The database is emptied first (its name must contain
"eval"). Output: {"seconds", "cost", "rows": [export row + "source_file"], "documents": [...]}.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--pricebook", type=Path)
    ap.add_argument("--dealers", type=Path)
    args = ap.parse_args()

    os.environ["ADI_WORKER_THREADS"] = str(args.workers)
    from app.config import get_settings

    url = get_settings().database_url
    if "eval" not in url and not url.startswith("sqlite"):
        sys.exit(f"refusing to empty {url.split('@')[-1]}: use a database whose name contains 'eval'")
    from app import models  # noqa: F401
    from app.db import Base, engine

    Base.metadata.drop_all(engine)
    from app import export, worker
    from app.db import init_db, session_scope
    from app.models import Dealer, Document, Job
    from app.service import cost_lookup, guess_mime, import_price_file, store_document

    init_db()
    with session_scope() as s:
        if args.pricebook:
            import_price_file(s, args.pricebook.read_bytes(), args.pricebook.name, "eval")
        for d in json.loads(args.dealers.read_text()) if args.dealers else []:
            s.add(Dealer(name=d["name"], phones=d.get("phones", []), domains=d.get("domains", []),
                         aliases=d.get("aliases", []), region=d.get("region"), cebdm=d.get("cebdm"), source="manual"))
    files = json.loads(args.files.read_text())
    t0 = time.monotonic()
    source_of: dict[int, str] = {}
    copies: dict[int, list[str]] = {}  # identical files are stored once; report the result for every copy
    with session_scope() as s:
        for rel in files:
            path = args.root / rel
            doc, created = store_document(s, path.read_bytes(), path.name, guess_mime(path.name))
            s.flush()
            source_of.setdefault(doc.id, rel)
            copies.setdefault(doc.id, []).append(rel)
    for doc_id in source_of:
        worker.enqueue(doc_id)
    worker.start()
    last = None
    while True:
        with session_scope() as s:
            active = s.query(Job).filter(Job.status.in_(["queued", "running"])).count()
            done = s.query(Job).filter(Job.status.in_(["done", "failed"])).count()
        if (active, done) != last:
            print(f"jobs active={active} finished={done} elapsed={time.monotonic() - t0:.0f}s", flush=True)
            last = (active, done)
        if active == 0:
            break
        time.sleep(3)
    worker.stop()

    with session_scope() as s:
        def top_of(doc: Document) -> Document:
            while doc.parent_id:
                doc = s.get(Document, doc.parent_id)
            return doc

        def source(doc: Document) -> str:
            return source_of.get(top_of(doc).id, "")

        all_status = ["extracted", "approved", "needs_review", "duplicate", "failed", "ignored", "received", "processing"]
        table = export.rows(s, "http://eval", all_status, cost_lookup(s))
        expanded = []
        for row in table:
            doc = s.get(Document, row["Document ID"])
            row["pages"] = [doc.page_start, doc.page_end] if doc.page_start else None
            row["Quote Date"] = row["Quote Date"].isoformat() if row["Quote Date"] else None
            for rel in copies.get(top_of(doc).id, [source(doc)]):
                expanded.append({**row, "source_file": rel})
        table = expanded
        docs = [{"id": d.id, "source_file": source(d), "status": d.status, "error": d.error, "pages": [d.page_start, d.page_end],
                 "engine": d.final_engine, "cost": d.total_cost_usd} for d in s.query(Document)]
        cost = sum(d["cost"] or 0 for d in docs)
    args.out.write_text(json.dumps({"seconds": round(time.monotonic() - t0, 1), "cost": round(cost, 2),
                                    "rows": table, "documents": docs}, indent=1, default=str))
    print(f"{len(files)} files, {len(table)} rows in {time.monotonic() - t0:.0f}s, ${cost:.2f} -> {args.out}")


if __name__ == "__main__":
    main()
