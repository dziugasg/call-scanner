"""Command line: `calls-scanner serve` (dashboard + background monitor) and `calls-scanner scan` (one-off)."""

import argparse
import logging
import os

from . import db, scanner


def main() -> None:
    parser = argparse.ArgumentParser(prog="calls-scanner")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="Run the dashboard and the background monitor")
    serve.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    scan = sub.add_parser("scan", help="Scan sources once and exit")
    scan.add_argument("--source", type=int, action="append", help="Source id (repeatable). Default: all due sources")
    scan.add_argument("--all", action="store_true", help="Scan all enabled sources, due or not")
    sub.add_parser("reassess", help="Recompute relevance for all calls")
    sci = sub.add_parser("scan-scientists", help="Collect the latest publications of tracked scientists once")
    sci.add_argument("--id", type=int, action="append", help="Scientist id (repeatable). Default: all enabled")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    db.init_db()

    if args.cmd == "serve":
        import uvicorn

        uvicorn.run("calls_scanner.web:app", host=args.host, port=args.port, log_level="info")
    elif args.cmd == "scan":
        if args.source:
            ids = args.source
        elif args.all:
            with db.session() as conn:
                ids = [r["id"] for r in conn.execute("SELECT id FROM sources WHERE enabled = 1 ORDER BY id")]
        else:
            ids = scanner.due_sources()
        for sid in ids:
            stats = scanner.scan_source(sid, trigger="cli")
            print(f"source {sid}: found={stats.found} new={len(stats.new_ids)} changed={stats.changed} "
                  f"details={stats.details} scored={stats.scored} merged={stats.merged} credits={stats.credits}")
    elif args.cmd == "reassess":
        scanner.reassess_all()
    elif args.cmd == "scan-scientists":
        from .publications import scan_scientist

        with db.session() as conn:
            ids = args.id or [r["id"] for r in conn.execute("SELECT id FROM scientists WHERE enabled = 1 ORDER BY id")]
        for sid in ids:
            print(f"scientist {sid}: {scan_scientist(sid, trigger='cli')}")


if __name__ == "__main__":
    main()
