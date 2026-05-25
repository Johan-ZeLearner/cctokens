"""Tail ~/.claude/projects for new transcript writes and push events to LiveHub."""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .db import DEFAULT_DB_PATH, ingest_file, open_db
from .parser import DEFAULT_ROOT
from .server import LiveHub


class _Handler(FileSystemEventHandler):
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        hub: LiveHub,
        db_path: Path,
    ) -> None:
        super().__init__()
        self.loop = loop
        self.hub = hub
        # The watcher thread owns its own connection (sqlite is single-thread by default).
        self.conn = open_db(db_path)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()

    def _handle(self, path: Path) -> None:
        if path.suffix != ".jsonl":
            return
        with self._lock:
            try:
                inserted = ingest_file(self.conn, path)
            except Exception:
                return
            if inserted <= 0:
                return
            # Look up the new rows we just inserted for this file so we can fan them out.
            rows = self.conn.execute(
                """
                SELECT ts, ts_minute, project, model, session_id,
                       input_tokens, output_tokens,
                       cache_create_5m, cache_create_1h, cache_read
                FROM events
                WHERE source_file = ?
                ORDER BY ts DESC
                LIMIT ?;
                """,
                (str(path), inserted),
            ).fetchall()
        for r in rows:
            self.hub.publish_threadsafe(
                self.loop,
                {
                    "ts": r["ts"],
                    "minute": r["ts_minute"] * 60,
                    "project": r["project"],
                    "model": r["model"],
                    "session_id": r["session_id"],
                    "input": r["input_tokens"],
                    "output": r["output_tokens"],
                    "cache_create_5m": r["cache_create_5m"],
                    "cache_create_1h": r["cache_create_1h"],
                    "cache_read": r["cache_read"],
                },
            )

    def on_modified(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        self._handle(Path(event.src_path))

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        self._handle(Path(event.src_path))


def start_watcher(
    loop: asyncio.AbstractEventLoop,
    hub: LiveHub,
    root: Path = DEFAULT_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
) -> Observer:
    handler = _Handler(loop, hub, db_path)
    observer = Observer()
    observer.schedule(handler, str(root), recursive=True)
    observer.daemon = True
    observer.start()
    return observer
