# cctokens

Minute-by-minute token consumption dashboard for Claude Code.

Reads the local transcripts under `~/.claude/projects/` and serves a local web
dashboard with three views:

- **Historical** — all-time, by day/hour, filterable by project/model
- **Window** — last N hours/days, zoomable timeline
- **Live** — current session, streaming as new messages arrive

## Install

```bash
pip install -e .
```

## Run

```bash
cctokens                # default: http://127.0.0.1:8765
cctokens --port 9000    # custom port
cctokens --no-open      # don't auto-open browser
cctokens --reindex      # force full re-parse of transcripts
```

On first run it parses every `~/.claude/projects/*/*.jsonl` file once into a
local SQLite cache (`~/.cctokens/cache.db`). Subsequent runs only ingest new
lines, and the live view tails new writes as they happen.

Only assistant messages with a `message.usage` block are counted, deduped by
`requestId` so the same API call across resumed transcripts isn't double-counted.
