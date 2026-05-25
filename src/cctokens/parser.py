"""Parse Claude Code transcripts into usage events.

Each `~/.claude/projects/<slug>/<session>.jsonl` is append-only newline-delimited
JSON. Assistant turns carry a `message.usage` block with the billable token
counts for that API call. Within one transcript the same `requestId` can appear
on multiple consecutive lines (one per response content block); the `usage`
numbers are identical across those lines, so we dedup by `requestId`.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator


@dataclass(frozen=True)
class UsageEvent:
    request_id: str
    ts: datetime           # earliest timestamp seen for this request_id
    session_id: str
    project: str           # absolute cwd of the session
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation_5m: int
    cache_creation_1h: int
    cache_read: int
    source_file: str       # absolute path to the transcript


def _parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    # ISO 8601 with trailing Z
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).astimezone(timezone.utc)
    except ValueError:
        return None


def _project_from_slug(slug: str) -> str:
    """`-Users-johanleche-Documents-Code-cctokens` -> `/Users/johanleche/Documents/Code/cctokens`."""
    if not slug.startswith("-"):
        return slug
    return "/" + slug[1:].replace("-", "/")


def iter_lines(path: Path, start_offset: int = 0) -> Iterator[tuple[int, dict]]:
    """Yield (byte_offset_after_line, parsed_json) starting at start_offset.

    Skips malformed lines silently — partial writes can land mid-line on a tailing run.
    """
    with path.open("rb") as f:
        f.seek(start_offset)
        while True:
            line = f.readline()
            if not line:
                return
            offset = f.tell()
            if not line.strip():
                continue
            try:
                yield offset, json.loads(line)
            except json.JSONDecodeError:
                # Truncated final line on a live tail — stop here so we retry next pass.
                return


def extract_event(raw: dict, source_file: str, slug_project: str) -> UsageEvent | None:
    """Return UsageEvent if this JSONL row is a billable assistant turn, else None."""
    if raw.get("type") != "assistant":
        return None
    msg = raw.get("message") or {}
    usage = msg.get("usage")
    if not usage:
        return None
    request_id = raw.get("requestId")
    if not request_id:
        return None
    ts = _parse_ts(raw.get("timestamp"))
    if ts is None:
        return None

    cc = usage.get("cache_creation") or {}
    return UsageEvent(
        request_id=request_id,
        ts=ts,
        session_id=raw.get("sessionId") or "",
        project=raw.get("cwd") or slug_project,
        model=msg.get("model") or "",
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_creation_5m=int(cc.get("ephemeral_5m_input_tokens") or 0),
        cache_creation_1h=int(cc.get("ephemeral_1h_input_tokens") or 0),
        cache_read=int(usage.get("cache_read_input_tokens") or 0),
        source_file=source_file,
    )


def walk_transcripts(root: Path) -> Iterable[Path]:
    """Yield every transcript .jsonl under ~/.claude/projects/, including subagent files."""
    if not root.exists():
        return
    for slug_dir in sorted(root.iterdir()):
        if not slug_dir.is_dir():
            continue
        # Subagent transcripts live in <session>/subagents/agent-*.jsonl, so recurse.
        yield from sorted(slug_dir.rglob("*.jsonl"))


def _slug_dir_for(path: Path, root: Path) -> str:
    """Return the immediate child of `root` that contains `path` — that's the project slug."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return path.parent.name
    return rel.parts[0] if rel.parts else path.parent.name


def parse_file(
    path: Path,
    start_offset: int = 0,
    root: Path | None = None,
) -> tuple[list[UsageEvent], int]:
    """Parse one transcript from start_offset. Returns (events, end_offset).

    Caller is responsible for global requestId dedup across files.
    """
    effective_root = root or DEFAULT_ROOT
    slug = _slug_dir_for(path, effective_root)
    slug_project = _project_from_slug(slug)
    events: list[UsageEvent] = []
    seen_in_file: set[str] = set()
    last_offset = start_offset
    for offset, raw in iter_lines(path, start_offset):
        last_offset = offset
        ev = extract_event(raw, str(path), slug_project)
        if ev is None:
            continue
        if ev.request_id in seen_in_file:
            continue
        seen_in_file.add(ev.request_id)
        events.append(ev)
    return events, last_offset


DEFAULT_ROOT = Path(os.path.expanduser("~/.claude/projects"))
