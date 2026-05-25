"""`cctokens` command-line entry point."""
from __future__ import annotations

import argparse
import asyncio
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn

from .db import DEFAULT_DB_PATH, ingest_all, open_db
from .parser import DEFAULT_ROOT
from .server import LiveHub, create_app
from .watcher import start_watcher


def _print_progress(scanned: int, total: int, new_events: int) -> None:
    pct = (scanned / total * 100) if total else 100.0
    sys.stdout.write(f"\r  parsing {scanned}/{total} ({pct:5.1f}%)  new events: {new_events}   ")
    sys.stdout.flush()


def _ingest(reindex: bool, root: Path, db_path: Path) -> None:
    print(f"cctokens: scanning {root}", flush=True)
    conn = open_db(db_path)
    try:
        summary = ingest_all(conn, root, force=reindex, progress=_print_progress)
    finally:
        conn.close()
    sys.stdout.write("\n")
    print(
        f"  files scanned: {summary['files_scanned']}  "
        f"updated: {summary['files_with_new_data']}  "
        f"new events: {summary['new_events']}  "
        f"total events: {summary['total_events']}",
        flush=True,
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cctokens", description=__doc__)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="~/.claude/projects path")
    p.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite cache path")
    p.add_argument("--reindex", action="store_true", help="drop cache and re-parse everything")
    p.add_argument("--no-open", action="store_true", help="don't auto-open the browser")
    p.add_argument("--no-watch", action="store_true", help="disable live tail of new transcripts")
    args = p.parse_args(argv)

    _ingest(args.reindex, args.root, args.db)

    hub = LiveHub() if not args.no_watch else None
    app = create_app(args.db, live_hub=hub)

    # Start watcher once the event loop is running.
    if hub is not None:
        @app.on_event("startup")
        async def _start_watcher() -> None:
            loop = asyncio.get_running_loop()
            observer = start_watcher(loop, hub, args.root, args.db)
            app.state.observer = observer

        @app.on_event("shutdown")
        async def _stop_watcher() -> None:
            obs = getattr(app.state, "observer", None)
            if obs is not None:
                obs.stop()
                obs.join(timeout=2)

    url = f"http://{args.host}:{args.port}"
    print(f"cctokens: serving {url}", flush=True)

    if not args.no_open:
        def _open() -> None:
            time.sleep(0.6)  # let uvicorn bind before opening
            try:
                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
