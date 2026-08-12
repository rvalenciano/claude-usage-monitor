# Claude Code Usage Monitor

A local, live dashboard for Claude Code usage: sessions, prompts, tokens, and
cost — read straight off the transcript files Claude Code already writes to
your machine. No API keys, no external service, no data ever leaves your
computer.

Think Langfuse/observability-dashboard, but zero setup: it's a single Python
file with no dependencies, reading files that already exist on disk.

## Why this exists

Claude Code writes a JSONL transcript per session to `~/.claude/projects/`,
including per-message token usage. This app parses those files, prices each
message against Anthropic's published rates, and serves a small web dashboard
so you can answer "how much am I spending, and on what" without digging
through raw JSON.

## Requirements

- **Python 3.8+** — that's it. No `pip install`, no virtualenv, no
  `requirements.txt`. The whole app is stdlib only (`http.server`, `json`,
  `pathlib`, `datetime`, `re`, `argparse`).
- A browser. The frontend is a single self-contained HTML file (vanilla
  JS/CSS, no build step, no CDN dependencies).
- **macOS/Linux/WSL** with a `~/.claude` directory — i.e., you've used Claude
  Code on this machine. (On Windows, adjust `PROJECTS_DIR` in `app.py` if your
  Claude config lives somewhere else.)

## Quick start

Get the two files (`app.py` and `static/index.html`) onto the machine you
want to run it on — clone this repo if it's hosted somewhere, or just copy
the `claude-usage-monitor/` directory:

```sh
cd claude-usage-monitor
python3 app.py
```

Then open **http://localhost:8787**.

That's the whole install. Stop it with `Ctrl+C`, or from another terminal:

```sh
pkill -f "python3 app.py"
```

### CLI flags

```sh
python3 app.py [--port 8787] [--days 95]
```

| Flag | Default | Meaning |
|---|---|---|
| `--port` | `8787` | Port to serve the dashboard on |
| `--days` | `95` | How many days of transcript history to load into memory (`0` = load everything, no cutoff) |

The dashboard's weekly chart looks back 12 calendar weeks (~84 days) and the
daily chart always shows a fixed 90-day window, so `--days` below ~95 doesn't
gain you anything — it exists mainly as a way to bound memory/scan time on a
machine with a very long Claude Code history, or to force-load everything
with `--days 0`.

## How it works

```
~/.claude/projects/*/*.jsonl   (Claude Code's own transcripts)
              │
              ▼
        app.py (stdlib HTTP server)
              │  parses each line, extracts:
              │   - role, timestamp, model
              │   - token usage (input/output/cache read/cache write)
              │   - visible text (prompts + responses)
              │  prices each assistant message against Anthropic's
              │  published per-model rates
              ▼
        GET /api/data   →  aggregated JSON (daily/weekly rollups,
                            session summaries, week-to-date totals)
        GET /api/session?id=<id>  →  full prompt/response text for one session,
                                      fetched lazily only when you expand a row
              │
              ▼
        static/index.html (vanilla JS, polls /api/data every 30s)
```

**Nothing is sent anywhere.** The server binds to `127.0.0.1` only, reads
local files, and does all pricing math in-process. The only "storage" beyond
the transcript files themselves is two numbers (your daily and weekly budget
thresholds) kept in your browser's `localStorage` — never sent to the server.

### One quirk worth knowing: sessions vs. transcript files

Each `.jsonl` file under a project directory is treated as one "session" in
the dashboard (grouped by filename, which is a UUID Claude Code assigns per
conversation). A file's `session_id` field inside the JSON can occasionally
differ from its own filename (e.g. for background/sub-agent runs) — the
dashboard always groups by the file, since that's the natural "one
conversation" unit to look at cost/prompts/tokens for.

## Features

### Today's budget
A simple $-per-day threshold you set yourself (stored in your browser). Bar
turns amber past 70%, red past 100%.

### Weekly hard limit
Tracks cost **Monday–Sunday** against a limit you set (defaults to $100/week
— edit the field, it's just a number). Shows day-of-week progress and a
straight-line projection to the end of the week based on your average daily
spend so far.

### Cost by day (last 90 days)
A daily bar chart with a real, contiguous 90-day x-axis — days with zero
usage still render as flat bars rather than being silently skipped, so the
timeline is honest about gaps (e.g. "there was no activity before this
date") instead of just showing whatever days happened to have data.

### Cost by week (last 12 weeks)
Same idea at week granularity, with your weekly limit drawn as a dashed
reference line on top of the bars (so it stays visible even when a week
blows past it) and each bar labeled with its exact cost.

### Sessions table
- **Sortable** — click any column header to sort by it (click again to
  reverse). The sorted column shows a ▲/▼ arrow.
- **Filterable per column** — text search on "Started", dropdowns for
  Project and Model(s) (auto-populated from your actual data), and "min"
  numeric thresholds on Prompts/Tokens in/Tokens out/Cache/Cost. Filters
  combine with each other, with sorting, and with the date-range tabs
  (Today / 7d / 30d / 3 months / all). "Clear column filters" resets them.
- **Detail view** — click a row to expand a full breakdown (duration,
  models used, token/cache split, total cost) plus every prompt and
  response in that session, fetched on demand via `/api/session` so the
  main table stays fast even with months of history loaded.

## Pricing model

Costs are computed from Anthropic's published **list pricing** (per-million-
token rates for input, output, cache write at 5m/1h TTL, and cache read),
hardcoded in the `PRICING` dict at the top of `app.py`. A few things worth
knowing if you're sharing this with a team:

- **This is list price, not your org's negotiated/discounted rate** — if
  your team has a different contract, the numbers here are an estimate, not
  an invoice.
- Sonnet 5 has an introductory rate that reverts to its full rate after a
  cutoff date (`SONNET5_INTRO_CUTOFF` in `app.py`) — update that constant
  when Anthropic's pricing page says otherwise.
- Unrecognized model IDs fall back to `DEFAULT_PRICE` (Sonnet-tier pricing)
  rather than erroring, so a new model release won't break the dashboard —
  but it will silently under/over-estimate cost for that model until you add
  it to `PRICING`. Check `app.py`'s `PRICING` dict against
  [Anthropic's pricing page](https://platform.claude.com/docs/en/pricing) if
  a new model looks off.
- `<synthetic>` model entries (Claude Code's internal marker for local
  errors, e.g. "computer went to sleep mid-response") are excluded from the
  displayed model list and carry zero token usage, so they don't affect cost.

## Project structure

```
claude-usage-monitor/
├── app.py               # stdlib HTTP server: parses transcripts, prices usage, serves the API + HTML
├── static/
│   └── index.html       # the entire frontend: HTML + CSS + vanilla JS, no build step
├── .gitignore
└── README.md
```

## Troubleshooting

**"Address already in use" on startup** — another instance is already
running on that port:
```sh
lsof -ti tcp:8787 | xargs kill -9
```
or just pick a different port: `python3 app.py --port 8788`.

**Dashboard loads but shows no sessions** — the app reads from
`~/.claude/projects/`. If that directory doesn't exist or is empty on this
machine, there's nothing to show (this is expected on a machine where you
haven't run Claude Code, or one where transcripts have been cleared).

**Numbers look off for a very recent model** — see "Pricing model" above;
add the model to the `PRICING` dict in `app.py`.

**Sharing across a team** — this reads `~/.claude/projects` *on the machine
it runs on*. Each developer runs their own local instance against their own
transcripts; there's no server-side aggregation across users. If you want a
team-wide view, you'd need to point it at (or ship it) a shared transcript
directory, or extend it to accept uploaded/synced files — not implemented
here.
