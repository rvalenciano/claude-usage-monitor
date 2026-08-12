#!/usr/bin/env python3
"""Local live dashboard for Claude Code usage: sessions, prompts, tokens, cost.

Reads transcripts straight from ~/.claude/projects/*/*.jsonl (the same files
Claude Code itself writes) — no API calls, no external deps, stdlib only.

Run:
    python3 app.py [--port 8787] [--days 95]

Then open http://localhost:8787
"""

import argparse
import json
import re
import threading
import time
from datetime import datetime, timezone, date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECTS_DIR = Path.home() / ".claude" / "projects"

# Anthropic API list pricing, $ per million tokens. Sonnet 5 intro pricing
# applies through 2026-08-31; after that its full rate ($3/$15 in, out) kicks
# in automatically based on wall-clock date. Update here if pricing changes.
SONNET5_INTRO_CUTOFF = date(2026, 8, 31)

def _sonnet5_price():
    if date.today() <= SONNET5_INTRO_CUTOFF:
        return dict(inp=2.0, out=10.0, cache_r=0.20, cache_w5=2.50, cache_w1h=4.00)
    return dict(inp=3.0, out=15.0, cache_r=0.30, cache_w5=3.75, cache_w1h=6.00)

PRICING = {
    "claude-opus-5":     dict(inp=5.0, out=25.0, cache_r=0.50, cache_w5=6.25, cache_w1h=10.00),
    "claude-opus-4-8":   dict(inp=5.0, out=25.0, cache_r=0.50, cache_w5=6.25, cache_w1h=10.00),
    "claude-opus-4-7":   dict(inp=5.0, out=25.0, cache_r=0.50, cache_w5=6.25, cache_w1h=10.00),
    "claude-opus-4-6":   dict(inp=5.0, out=25.0, cache_r=0.50, cache_w5=6.25, cache_w1h=10.00),
    "claude-opus-4-5":   dict(inp=5.0, out=25.0, cache_r=0.50, cache_w5=6.25, cache_w1h=10.00),
    "claude-opus-4-1":   dict(inp=15.0, out=75.0, cache_r=1.50, cache_w5=18.75, cache_w1h=30.00),
    "claude-opus-4-0":   dict(inp=15.0, out=75.0, cache_r=1.50, cache_w5=18.75, cache_w1h=30.00),
    "claude-sonnet-4-6": dict(inp=3.0, out=15.0, cache_r=0.30, cache_w5=3.75, cache_w1h=6.00),
    "claude-sonnet-4-5": dict(inp=3.0, out=15.0, cache_r=0.30, cache_w5=3.75, cache_w1h=6.00),
    "claude-sonnet-4-0": dict(inp=3.0, out=15.0, cache_r=0.30, cache_w5=3.75, cache_w1h=6.00),
    "claude-haiku-4-5":  dict(inp=1.0, out=5.0, cache_r=0.10, cache_w5=1.25, cache_w1h=2.00),
    "claude-fable-5":    dict(inp=10.0, out=50.0, cache_r=1.00, cache_w5=12.50, cache_w1h=20.00),
    "claude-mythos-5":   dict(inp=10.0, out=50.0, cache_r=1.00, cache_w5=12.50, cache_w1h=20.00),
}
DEFAULT_PRICE = dict(inp=3.0, out=15.0, cache_r=0.30, cache_w5=3.75, cache_w1h=6.00)

_DATE_SUFFIX = re.compile(r"-\d{8}$")


def normalize_model(model_id):
    if not model_id:
        return None
    return _DATE_SUFFIX.sub("", model_id)


def price_for(model_id):
    m = normalize_model(model_id)
    if m == "claude-sonnet-5":
        return _sonnet5_price()
    return PRICING.get(m, DEFAULT_PRICE)


def parse_ts(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone()
    except ValueError:
        return None


def extract_text(content):
    """Return (visible_text, is_tool_result_only) for a message content field."""
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    if not isinstance(content, list):
        return "", False
    texts = []
    saw_block = False
    saw_non_tool_result = False
    for block in content:
        if not isinstance(block, dict):
            continue
        saw_block = True
        btype = block.get("type")
        if btype == "text":
            saw_non_tool_result = True
            t = block.get("text")
            if t:
                texts.append(t)
        elif btype == "tool_use":
            saw_non_tool_result = True
            texts.append(f"[tool_use: {block.get('name')}]")
        elif btype == "tool_result":
            pass
        else:
            saw_non_tool_result = True
    is_tool_result_only = saw_block and not saw_non_tool_result
    return "\n".join(texts), is_tool_result_only


def truncate(text, limit=4000):
    if text and len(text) > limit:
        return text[:limit] + f"… [{len(text) - limit} more chars]"
    return text


def iso(dt):
    return dt.isoformat() if dt else None


def parse_session_file(path):
    """Parse one transcript file into a full session dict (incl. messages), or None if empty."""
    try:
        lines = path.read_text(errors="ignore").splitlines()
    except OSError:
        return None

    cwd = None
    prompt_count = 0
    tok_in = tok_out = tok_cache_read = tok_cache_write = 0
    cost = 0.0
    first_ts = last_ts = None
    models = set()
    messages = []

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        dt = parse_ts(obj.get("timestamp"))
        if dt:
            if first_ts is None or dt < first_ts:
                first_ts = dt
            if last_ts is None or dt > last_ts:
                last_ts = dt
        if cwd is None and obj.get("cwd"):
            cwd = obj["cwd"]

        msg = obj.get("message") or {}
        role = msg.get("role")
        otype = obj.get("type")

        if otype == "user" and role == "user":
            text, tool_result_only = extract_text(msg.get("content"))
            if text and not tool_result_only:
                prompt_count += 1
                messages.append({
                    "role": "user", "ts": iso(dt), "text": truncate(text),
                })
        elif otype == "assistant" and role == "assistant":
            text, _ = extract_text(msg.get("content"))
            usage = msg.get("usage") or {}
            model = msg.get("model")
            if model and model != "<synthetic>":
                models.add(model)
            pin = usage.get("input_tokens") or 0
            pout = usage.get("output_tokens") or 0
            pcache_read = usage.get("cache_read_input_tokens") or 0
            cc = usage.get("cache_creation") or {}
            c5 = cc.get("ephemeral_5m_input_tokens")
            c1h = cc.get("ephemeral_1h_input_tokens") or 0
            if c5 is None:
                c5 = usage.get("cache_creation_input_tokens") or 0

            price = price_for(model)
            msg_cost = (
                pin / 1e6 * price["inp"]
                + pout / 1e6 * price["out"]
                + pcache_read / 1e6 * price["cache_r"]
                + c5 / 1e6 * price["cache_w5"]
                + c1h / 1e6 * price["cache_w1h"]
            )
            tok_in += pin
            tok_out += pout
            tok_cache_read += pcache_read
            tok_cache_write += c5 + c1h
            cost += msg_cost

            if text:
                messages.append({
                    "role": "assistant", "ts": iso(dt), "text": truncate(text),
                    "model": model, "cost": round(msg_cost, 5),
                })

    if first_ts is None:
        return None

    project = cwd or path.parent.name
    return {
        "session_id": path.stem,
        "project": project,
        "date": first_ts.date().isoformat(),
        "start": iso(first_ts),
        "end": iso(last_ts),
        "prompt_count": prompt_count,
        "tokens": {
            "input": tok_in, "output": tok_out,
            "cache_read": tok_cache_read, "cache_write": tok_cache_write,
        },
        "cost": round(cost, 4),
        "models": sorted(models),
        "messages": messages,
    }


def scan_sessions(min_date=None):
    sessions = []
    if not PROJECTS_DIR.exists():
        return sessions

    for path in PROJECTS_DIR.glob("*/*.jsonl"):
        session = parse_session_file(path)
        if session is None:
            continue
        if min_date and session["date"] < min_date:
            continue
        sessions.append(session)

    sessions.sort(key=lambda s: s["start"] or "", reverse=True)
    return sessions


def find_session_file(session_id):
    if not PROJECTS_DIR.exists():
        return None
    matches = list(PROJECTS_DIR.glob(f"*/{session_id}.jsonl"))
    return matches[0] if matches else None


def build_payload(days=95):
    from datetime import timedelta

    today = date.today()
    week_start = today - timedelta(days=today.weekday())  # Monday of the current week
    NUM_WEEKS = 12
    earliest_week_start = week_start - timedelta(weeks=NUM_WEEKS - 1)
    min_date = earliest_week_start.isoformat()
    if days:
        days_cutoff = (today - timedelta(days=days)).isoformat()
        min_date = min(days_cutoff, min_date)
    sessions = scan_sessions(min_date=min_date)

    by_date = {}
    week_cost = 0.0
    for s in sessions:
        d = s["date"]
        agg = by_date.setdefault(d, {
            "cost": 0.0, "prompts": 0, "sessions": 0,
            "tokens_in": 0, "tokens_out": 0, "cache_read": 0, "cache_write": 0,
        })
        agg["cost"] += s["cost"]
        agg["prompts"] += s["prompt_count"]
        agg["sessions"] += 1
        agg["tokens_in"] += s["tokens"]["input"]
        agg["tokens_out"] += s["tokens"]["output"]
        agg["cache_read"] += s["tokens"]["cache_read"]
        agg["cache_write"] += s["tokens"]["cache_write"]
        if d >= week_start.isoformat():
            week_cost += s["cost"]
    for agg in by_date.values():
        agg["cost"] = round(agg["cost"], 4)

    days_elapsed = (today - week_start).days + 1
    avg_daily = week_cost / days_elapsed if days_elapsed else 0.0

    # Last 12 calendar weeks, Monday-Sunday (oldest first), each summed straight
    # from by_date — independent of whatever `days` the daily chart/session list use.
    weeks = []
    for i in range(NUM_WEEKS - 1, -1, -1):
        w_start = week_start - timedelta(weeks=i)
        w_end = w_start + timedelta(days=6)
        w_start_s, w_end_s = w_start.isoformat(), w_end.isoformat()
        w_cost = sum(agg["cost"] for d, agg in by_date.items() if w_start_s <= d <= w_end_s)
        w_prompts = sum(agg["prompts"] for d, agg in by_date.items() if w_start_s <= d <= w_end_s)
        weeks.append({
            "week_start": w_start_s,
            "week_end": w_end_s,
            "label": f"{w_start.month}/{w_start.day}",
            "range_label": f"{w_start.strftime('%b %d')} – {w_end.strftime('%b %d')}",
            "cost": round(w_cost, 4),
            "prompts": w_prompts,
            "is_current": w_start == week_start,
        })

    # Sessions returned to the client never carry full message text — that's
    # fetched lazily per-session via /api/session so a multi-month payload stays light.
    session_summaries = [{k: v for k, v in s.items() if k != "messages"} | {"message_count": len(s["messages"])}
                         for s in sessions]

    return {
        "generated_at": datetime.now().astimezone().isoformat(),
        "today": today.isoformat(),
        "by_date": by_date,
        "sessions": session_summaries,
        "weeks": weeks,
        "week_to_date": {
            "week_start": week_start.isoformat(),
            "week_end": (week_start + timedelta(days=6)).isoformat(),
            "cost": round(week_cost, 4),
            "days_elapsed": days_elapsed,
            "days_in_week": 7,
            "projected": round(avg_daily * 7, 4),
        },
    }


class Handler(BaseHTTPRequestHandler):
    days = 95

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        from urllib.parse import urlsplit, parse_qs

        parsed = urlsplit(self.path)
        if parsed.path == "/api/data":
            payload = build_payload(days=self.days)
            self._send(200, json.dumps(payload))
            return
        if parsed.path == "/api/session":
            session_id = parse_qs(parsed.query).get("id", [None])[0]
            path = find_session_file(session_id) if session_id else None
            if not path:
                self._send(404, json.dumps({"error": "session not found"}))
                return
            session = parse_session_file(path)
            self._send(200, json.dumps({"messages": session["messages"] if session else []}))
            return
        if parsed.path in ("/", "/index.html"):
            html_path = Path(__file__).parent / "static" / "index.html"
            self._send(200, html_path.read_bytes(), "text/html; charset=utf-8")
            return
        self._send(404, json.dumps({"error": "not found"}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--days", type=int, default=95, help="how many days of history to load (0 = all)")
    args = ap.parse_args()

    Handler.days = args.days or None
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Claude usage monitor running at http://localhost:{args.port}  (loading last {args.days or 'all'} days)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
