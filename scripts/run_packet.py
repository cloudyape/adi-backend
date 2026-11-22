"""Run one PDF through the real pipeline and job queue, then dump every quote's result as JSON.

Use a separate database so evaluation runs never touch production data:

    ADI_DATABASE_URL=postgresql+psycopg://adi:adi@db:5432/adi_eval \\
    ADI_STORAGE_DIR=/tmp/adi-eval-storage \\
    python scripts/run_packet.py merged.pdf results.json --workers 4

The database is emptied first. Output: {"parent": {...}, "documents": [{start, end, status, error,
final_engine, confidence, cost, data}], "seconds": n}.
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
    ap.add_argument("pdf", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--keep", action="store_true", help="don't empty the database first")
    ap.add_argument("--dealers", type=Path, help="JSON list of {name, phones, domains, aliases} to load as known dealers")
    args = ap.parse_args()

    os.environ["ADI_WORKER_THREADS"] = str(args.workers)
    from app.config import get_settings

    url = get_settings().database_url
    if not args.keep:
        if "eval" not in url and not url.startswith("sqlite"):
            sys.exit(f"refusing to empty {url.split('@')[-1]}: use a database whose name contains 'eval'")
        from app.db import Base, engine

        from app import models  # noqa: F401

        Base.metadata.drop_all(engine)
    from app import worker
    from app.db import init_db, session_scope
    from app.models import Document, Job
    from app.service import store_document

    init_db()
    if args.dealers:
        from app.models import Dealer

        with session_scope() as s:
            for d in json.loads(args.dealers.read_text()):
                s.add(Dealer(name=d["name"], phones=d.get("phones", []), domains=d.get("domains", []),
                             aliases=d.get("aliases", []), source="manual"))
    t0 = time.monotonic()
    with session_scope() as s:
        doc, _ = store_document(s, args.pdf.read_bytes(), args.pdf.name, "application/pdf")
        s.flush()
        parent_id = doc.id
    worker.enqueue(parent_id)
    worker.start()
    last = ""
    while True:
        with session_scope() as s:
            active = s.query(Job).filter(Job.status.in_(["queued", "running"])).count()
            done = s.query(Job).filter(Job.status.in_(["done", "failed"])).count()
        line = f"jobs active={active} finished={done} elapsed={time.monotonic() - t0:.0f}s"
        if line.split(" elapsed")[0] != last:
            print(line, flush=True)
            last = line.split(" elapsed")[0]
        if active == 0:
            break
        time.sleep(3)
    worker.stop()

    with session_scope() as s:
        parent = s.get(Document, parent_id)
        docs = [parent] if not parent.children else parent.children
        out = {
            "seconds": round(time.monotonic() - t0, 1),
            "parent": {"status": parent.status, "reasons": parent.complexity_reasons, "error": parent.error},
            "documents": [{
                "start": d.page_start or 1, "end": d.page_end or (parent.features or {}).get("page_count", 1),
                "status": d.status, "error": d.error, "final_engine": d.final_engine, "confidence": d.confidence,
                "cost": d.total_cost_usd, "split_reason": (d.complexity_reasons or [None])[0],
                "attempts": [{"engine": a.engine, "score": a.confidence, "error": a.error, "ms": a.duration_ms} for a in d.attempts],
                "data": d.record.data if d.record else None,
            } for d in docs],
        }
    args.out.write_text(json.dumps(out, indent=1, default=str))
    print(f"{len(out['documents'])} documents in {out['seconds']}s -> {args.out}")


if __name__ == "__main__":
    main()
