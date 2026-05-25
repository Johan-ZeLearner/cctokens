"""SQLite cache for parsed usage events with incremental file ingest."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable

from .parser import (
    DEFAULT_ROOT,
    UsageEvent,
    parse_file,
    walk_transcripts,
)


DEFAULT_DB_PATH = Path(os.path.expanduser("~/.cctokens/cache.db"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    request_id        TEXT PRIMARY KEY,
    ts                TEXT NOT NULL,        -- ISO 8601 UTC
    ts_minute         INTEGER NOT NULL,     -- unix minute bucket
    session_id        TEXT NOT NULL,
    project           TEXT NOT NULL,
    model             TEXT NOT NULL,
    input_tokens      INTEGER NOT NULL,
    output_tokens     INTEGER NOT NULL,
    cache_create_5m   INTEGER NOT NULL,
    cache_create_1h   INTEGER NOT NULL,
    cache_read        INTEGER NOT NULL,
    source_file       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_minute ON events(ts_minute);
CREATE INDEX IF NOT EXISTS idx_events_project ON events(project);
CREATE INDEX IF NOT EXISTS idx_events_model ON events(model);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id);

CREATE TABLE IF NOT EXISTS files (
    path        TEXT PRIMARY KEY,
    size        INTEGER NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    last_offset INTEGER NOT NULL
);
"""


def open_db(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(SCHEMA)
    return conn


def _insert_events(conn: sqlite3.Connection, events: Iterable[UsageEvent]) -> int:
    rows = [
        (
            e.request_id,
            e.ts.isoformat(),
            int(e.ts.timestamp()) // 60,
            e.session_id,
            e.project,
            e.model,
            e.input_tokens,
            e.output_tokens,
            e.cache_creation_5m,
            e.cache_creation_1h,
            e.cache_read,
            e.source_file,
        )
        for e in events
    ]
    if not rows:
        return 0
    cur = conn.executemany(
        """
        INSERT OR IGNORE INTO events (
            request_id, ts, ts_minute, session_id, project, model,
            input_tokens, output_tokens, cache_create_5m, cache_create_1h,
            cache_read, source_file
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )
    return cur.rowcount or 0


def ingest_all(
    conn: sqlite3.Connection,
    root: Path = DEFAULT_ROOT,
    *,
    force: bool = False,
    progress=None,
) -> dict:
    """Ingest every transcript under `root`, incrementally.

    Returns a summary dict with counts.
    """
    if force:
        conn.execute("DELETE FROM events;")
        conn.execute("DELETE FROM files;")

    paths = list(walk_transcripts(root))
    total_files = len(paths)
    new_events_total = 0
    files_touched = 0

    conn.execute("BEGIN;")
    try:
        for i, path in enumerate(paths):
            stat = path.stat()
            row = conn.execute(
                "SELECT size, mtime_ns, last_offset FROM files WHERE path=?",
                (str(path),),
            ).fetchone()

            if row is not None:
                prev_size, prev_mtime, prev_offset = row
                # File shrunk → assume rotated/replaced; re-parse from start.
                if stat.st_size < prev_size:
                    start_offset = 0
                # Same size + same mtime → nothing changed.
                elif stat.st_size == prev_size and stat.st_mtime_ns == prev_mtime:
                    if progress and i % 50 == 0:
                        progress(i + 1, total_files, new_events_total)
                    continue
                else:
                    start_offset = prev_offset
            else:
                start_offset = 0

            events, end_offset = parse_file(path, start_offset, root=root)
            new_events_total += _insert_events(conn, events)
            files_touched += 1

            conn.execute(
                """
                INSERT INTO files(path, size, mtime_ns, last_offset)
                VALUES(?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                    size=excluded.size,
                    mtime_ns=excluded.mtime_ns,
                    last_offset=excluded.last_offset
                """,
                (str(path), stat.st_size, stat.st_mtime_ns, end_offset),
            )

            if progress and i % 50 == 0:
                progress(i + 1, total_files, new_events_total)
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise

    if progress:
        progress(total_files, total_files, new_events_total)

    total_events = conn.execute("SELECT COUNT(*) FROM events;").fetchone()[0]
    return {
        "files_scanned": total_files,
        "files_with_new_data": files_touched,
        "new_events": new_events_total,
        "total_events": total_events,
    }


def ingest_file(conn: sqlite3.Connection, path: Path) -> int:
    """Incremental ingest of a single file (used by the live watcher)."""
    if not path.exists() or not path.is_file():
        return 0
    stat = path.stat()
    row = conn.execute(
        "SELECT size, mtime_ns, last_offset FROM files WHERE path=?",
        (str(path),),
    ).fetchone()
    if row is None:
        start_offset = 0
    else:
        prev_size, _prev_mtime, prev_offset = row
        if stat.st_size < prev_size:
            start_offset = 0
        else:
            start_offset = prev_offset

    events, end_offset = parse_file(path, start_offset)
    conn.execute("BEGIN;")
    try:
        inserted = _insert_events(conn, events)
        conn.execute(
            """
            INSERT INTO files(path, size, mtime_ns, last_offset)
            VALUES(?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET
                size=excluded.size,
                mtime_ns=excluded.mtime_ns,
                last_offset=excluded.last_offset
            """,
            (str(path), stat.st_size, stat.st_mtime_ns, end_offset),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    return inserted


@contextmanager
def db_session(db_path: Path = DEFAULT_DB_PATH):
    conn = open_db(db_path)
    try:
        yield conn
    finally:
        conn.close()
