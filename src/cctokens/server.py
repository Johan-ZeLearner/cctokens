"""FastAPI server: minute-bucketed token timeseries + filter metadata + live SSE."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .db import DEFAULT_DB_PATH, open_db


STATIC_DIR = Path(__file__).parent / "static"


def _rows_to_buckets(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        out.append(
            {
                "minute": r["ts_minute"] * 60,  # unix seconds, start of minute
                "input": r["input_tokens"],
                "output": r["output_tokens"],
                "cache_create_5m": r["cache_create_5m"],
                "cache_create_1h": r["cache_create_1h"],
                "cache_read": r["cache_read"],
                "events": r["events"],
            }
        )
    return out


def _build_filter(
    start: int | None,
    end: int | None,
    project: str | None,
    model: str | None,
    session: str | None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if start is not None:
        clauses.append("ts_minute >= ?")
        params.append(start // 60)
    if end is not None:
        clauses.append("ts_minute < ?")
        params.append(-(-end // 60))  # ceil-div so [start, end) covers all of end's minute
    if project:
        clauses.append("project = ?")
        params.append(project)
    if model:
        clauses.append("model = ?")
        params.append(model)
    if session:
        clauses.append("session_id = ?")
        params.append(session)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def create_app(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    live_hub: "LiveHub | None" = None,
) -> FastAPI:
    app = FastAPI(title="cctokens")

    conn = open_db(db_path)
    conn.row_factory = sqlite3.Row
    app.state.conn = conn
    app.state.live_hub = live_hub

    @app.get("/api/summary")
    def summary() -> dict[str, Any]:
        c = app.state.conn
        total = c.execute("SELECT COUNT(*) AS n FROM events;").fetchone()["n"]
        first = c.execute("SELECT MIN(ts_minute) AS m FROM events;").fetchone()["m"]
        last = c.execute("SELECT MAX(ts_minute) AS m FROM events;").fetchone()["m"]
        sums = c.execute(
            """
            SELECT
                COALESCE(SUM(input_tokens),0)    AS input,
                COALESCE(SUM(output_tokens),0)   AS output,
                COALESCE(SUM(cache_create_5m),0) AS cache_create_5m,
                COALESCE(SUM(cache_create_1h),0) AS cache_create_1h,
                COALESCE(SUM(cache_read),0)      AS cache_read
            FROM events;
            """
        ).fetchone()
        return {
            "total_events": total,
            "first_minute": (first or 0) * 60,
            "last_minute": (last or 0) * 60,
            "totals": dict(sums) if sums else {},
        }

    @app.get("/api/projects")
    def projects() -> list[dict[str, Any]]:
        rows = app.state.conn.execute(
            """
            SELECT project, COUNT(*) AS events, SUM(input_tokens+output_tokens+cache_create_5m+cache_create_1h+cache_read) AS tokens
            FROM events GROUP BY project ORDER BY tokens DESC;
            """
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/models")
    def models() -> list[dict[str, Any]]:
        rows = app.state.conn.execute(
            """
            SELECT model, COUNT(*) AS events, SUM(input_tokens+output_tokens+cache_create_5m+cache_create_1h+cache_read) AS tokens
            FROM events GROUP BY model ORDER BY tokens DESC;
            """
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/sessions")
    def sessions(
        project: str | None = None,
        limit: int = Query(50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        where, params = _build_filter(None, None, project, None, None)
        rows = app.state.conn.execute(
            f"""
            SELECT
                session_id,
                project,
                MIN(ts) AS first_ts,
                MAX(ts) AS last_ts,
                COUNT(*) AS events,
                SUM(input_tokens+output_tokens+cache_create_5m+cache_create_1h+cache_read) AS tokens
            FROM events {where}
            GROUP BY session_id
            ORDER BY last_ts DESC
            LIMIT ?;
            """,
            (*params, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/timeseries")
    def timeseries(
        start: int | None = Query(None, description="unix seconds, inclusive"),
        end: int | None = Query(None, description="unix seconds, exclusive"),
        project: str | None = None,
        model: str | None = None,
        session: str | None = None,
    ) -> dict[str, Any]:
        where, params = _build_filter(start, end, project, model, session)
        rows = app.state.conn.execute(
            f"""
            SELECT
                ts_minute,
                SUM(input_tokens)    AS input_tokens,
                SUM(output_tokens)   AS output_tokens,
                SUM(cache_create_5m) AS cache_create_5m,
                SUM(cache_create_1h) AS cache_create_1h,
                SUM(cache_read)      AS cache_read,
                COUNT(*) AS events
            FROM events {where}
            GROUP BY ts_minute
            ORDER BY ts_minute ASC;
            """,
            params,
        ).fetchall()
        return {"buckets": _rows_to_buckets(rows)}

    @app.get("/api/live")
    async def live(request):
        hub = app.state.live_hub

        async def event_stream():
            # Send initial hello so the browser flips into "connected" state.
            yield f"event: hello\ndata: {json.dumps({'ts': datetime.now(timezone.utc).isoformat()})}\n\n"
            if hub is None:
                # No watcher attached — just keep the connection alive with heartbeats.
                while True:
                    if await request.is_disconnected():
                        return
                    await asyncio.sleep(15)
                    yield ": keepalive\n\n"
                    return
            queue: asyncio.Queue = await hub.subscribe()
            try:
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        payload = await asyncio.wait_for(queue.get(), timeout=15)
                        yield f"event: usage\ndata: {json.dumps(payload)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                await hub.unsubscribe(queue)

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    return app


class LiveHub:
    """Tiny fan-out for the SSE endpoint."""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        async with self._lock:
            self._subs.add(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        async with self._lock:
            self._subs.discard(q)

    def publish_threadsafe(self, loop: asyncio.AbstractEventLoop, payload: dict) -> None:
        """Called from the watchdog thread."""

        def _do():
            for q in list(self._subs):
                if q.full():
                    try:
                        q.get_nowait()  # drop oldest
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(payload)

        loop.call_soon_threadsafe(_do)
