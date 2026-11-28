"""MCP の使われ方の記録と集計（docs/design.md §9.3）。

ツールの呼び出しとセッション開始時の引き継ぎを、1 回ごとに保管庫の mcp-usage.jsonl に追記する（バックアップに入る）。
記録するのは、ツール・問い（検索語・entity・セッション id。秘密情報は伏せる）・結果の件数・応答時間だけで、応答の本文は残さない。
集計（`kioku usage`）では、検索のあとに結果のセッションを開いたか（暗黙の正解）も見る。これを、実際の問いに基づく評価セットの
叩き台にする（`kioku usage --eval-out`。人が見直してから `kioku eval` で測る）。
"""
from __future__ import annotations

import json
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median

from .config import Settings
from .mask import mask

USAGE_FILE = "mcp-usage.jsonl"
# 記録する引数（ツールごと）。応答の本文は残さない
LOGGED_ARGS = {
    "kioku_search": ("query", "mode", "project", "source", "since", "until", "limit"),
    "kioku_get_session": ("session_id", "from_seq"),
    "kioku_topic": ("name", "include_old"),
    "kioku_note": ("kind", "project"),
    "kioku_recent_notes": ("kind", "project", "since"),
    "kioku_status": (),
    "context": ("project",),
    "daily": ("date", "days"),
}
ARG_MAX_CHARS = 300
# 検索のあと、この時間内に結果のセッションを開いたら「開いた」とみなす
OPEN_WINDOW = timedelta(minutes=30)
TOP_QUERIES = 15

_lock = threading.Lock()


def usage_path(settings: Settings) -> Path:
    return settings.archive_dir / USAGE_FILE


def result_size(tool: str, out: object) -> tuple[int | None, bool, list[str]]:
    """(結果の件数, エラーか, 検索で返したセッション id)。"""
    if not isinstance(out, dict):
        return (len(out) if isinstance(out, str) else None), False, []
    if "error" in out:
        return 0, True, []
    if tool == "kioku_search":
        ids = [s["session_id"] for s in out.get("sessions", [])]
        return len(ids), False, ids
    if tool == "kioku_get_session":
        return len(out.get("turns", [])), False, []
    if tool == "kioku_topic":
        return len(out.get("current", [])) + len(out.get("open", [])), False, []
    if tool == "kioku_recent_notes":
        return out.get("count", 0), False, []
    if tool == "daily":
        return len(out.get("days", [])), False, []
    if tool == "search_api":  # 問いも、返したセッションも残さない（問いと組みにして評価に使えないため）
        return len(out.get("sessions", [])), False, []
    return 1, False, []


def record(settings: Settings, tool: str, args: dict, out: object, ms: float) -> None:
    """1 回の呼び出しを追記する。記録に失敗しても、呼び出し自体は止めない。"""
    count, error, ids = result_size(tool, out)
    row = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"), "tool": tool, "ms": round(ms, 1),
        "args": {k: (mask(str(v))[:ARG_MAX_CHARS] if isinstance(v, str) else v)
                 for k, v in args.items() if k in LOGGED_ARGS.get(tool, ()) and v not in (None, "", [])},
        "count": count, "error": error,
    }
    if ids:
        row["result_ids"] = ids
    try:
        path = usage_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def load(settings: Settings, days: int | None = None) -> list[dict]:
    path = usage_path(settings)
    if not path.exists():
        return []
    since = (datetime.now().astimezone() - timedelta(days=days)).isoformat() if days else ""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("ts", "") >= since:
            rows.append(r)
    return rows


def _opened(rows: list[dict]) -> list[tuple[dict, str | None]]:
    """検索ごとに、その後 OPEN_WINDOW 内に開いた結果のセッション（無ければ None）。"""
    out = []
    for i, r in enumerate(rows):
        if r["tool"] != "kioku_search" or not r.get("result_ids"):
            continue
        start = datetime.fromisoformat(r["ts"])
        hit = None
        for later in rows[i + 1:]:
            if datetime.fromisoformat(later["ts"]) - start > OPEN_WINDOW:
                break
            sid = later.get("args", {}).get("session_id")
            if later["tool"] == "kioku_get_session" and sid in r["result_ids"]:
                hit = sid
                break
        out.append((r, hit))
    return out


def summarize(rows: list[dict]) -> dict:
    """ツール別の回数と応答時間、日別の回数、0 件の問い、検索のあとに結果を開いた割合。"""
    by_tool: dict[str, list[float]] = defaultdict(list)
    per_day: Counter = Counter()
    for r in rows:
        by_tool[r["tool"]].append(r.get("ms") or 0.0)
        per_day[r["ts"][:10]] += 1
    searches = [r for r in rows if r["tool"] == "kioku_search"]
    opened = _opened(rows)
    zero = Counter(r["args"].get("query", "") for r in searches if not r.get("error") and r.get("count") == 0)
    return {
        "calls": len(rows),
        "tools": {t: {"calls": len(ms), "median_ms": round(median(ms), 1), "max_ms": round(max(ms), 1)} for t, ms in sorted(by_tool.items())},
        "per_day": dict(sorted(per_day.items())),
        "searches": len(searches),
        "searches_opened": sum(1 for _, hit in opened if hit),
        "zero_result_queries": zero.most_common(TOP_QUERIES),
        "top_queries": Counter(r["args"].get("query", "") for r in searches).most_common(TOP_QUERIES),
    }


def eval_candidates(rows: list[dict]) -> list[dict]:
    """検索のあとに結果のセッションを開いたものを、評価の問いの叩き台にする（同じ問いは 1 件）。

    開いたセッションが本当に正解かは分からないので、人が見直してから使う（reviewed を true にする、不要な行は消す）。
    """
    seen: set[str] = set()
    out = []
    for r, hit in _opened(rows):
        query = r["args"].get("query", "").strip()
        if not hit or not query or query in seen:
            continue
        seen.add(query)
        out.append({"query": query, "expect_session": hit, "source": "usage", "asked_at": r["ts"], "reviewed": False,
                    **{k: r["args"][k] for k in ("project", "since", "until") if k in r["args"]}})
    return out
