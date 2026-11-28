"""評価セットの会話を選んで、分割済みのテキストを書き出す。

長さで 4 つの区分に分け、区分ごとに決まった数を無作為に選ぶ（種を固定して再現できるようにする）。
書き出すのは `evalset/sessions.jsonl`（会話の一覧）と `evalset/chunks/<id>.json`（モデルに渡す部分の列）。
記述の組（`evalset/pairs.jsonl`）は判定役が書く。
"""
from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .common import chunk_lines, evalset_dir, session_lines

SOURCES = ("claude_code", "claude_ai")
MIN_TURNS = 6
# 進行中の会話を避ける
QUIET = timedelta(days=1)
SEED = 20261121
# (区分, 下限の字数, 上限の字数, 選ぶ数)
BUCKETS: tuple[tuple[str, int, int | None, int], ...] = (
    ("short", 2000, 8000, 6),
    ("medium", 8000, 30000, 10),
    ("long", 30000, 100000, 6),
    ("very_long", 100000, None, 2),
)


def bucket_of(chars: int) -> str | None:
    for name, low, high, _ in BUCKETS:
        if chars >= low and (high is None or chars < high):
            return name
    return None


def candidates(con: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    rows = con.execute(
        f"SELECT id, source, project, title, started_at, ended_at FROM session WHERE source IN ({','.join('?' * len(SOURCES))})"
        " AND id NOT LIKE 'claude-project-%' AND id NOT LIKE 'claude-memory-%' ORDER BY id", SOURCES).fetchall()
    limit = (now - QUIET).isoformat()
    out = []
    for r in rows:
        if (r["ended_at"] or r["started_at"] or "") >= limit:
            continue
        lines = session_lines(con, r["id"])
        if len(lines) < MIN_TURNS:
            continue
        chars = sum(len(x) + 1 for x in lines)
        bucket = bucket_of(chars)
        if bucket:
            out.append({"id": r["id"], "source": r["source"], "project": r["project"], "title": r["title"],
                        "started_at": r["started_at"], "turns": len(lines), "chars": chars, "bucket": bucket})
    return out


def build(con: sqlite3.Connection, now: datetime, out_dir: Path | None = None, seed: int = SEED) -> list[dict[str, Any]]:
    out_dir = out_dir or evalset_dir()
    pool = candidates(con, now)
    rng = random.Random(seed)
    chosen: list[dict[str, Any]] = []
    for name, _, _, count in BUCKETS:
        items = [c for c in pool if c["bucket"] == name]
        chosen += rng.sample(items, min(count, len(items)))
    (out_dir / "chunks").mkdir(parents=True, exist_ok=True)
    with (out_dir / "sessions.jsonl").open("w", encoding="utf-8") as f:
        for c in chosen:
            chunks = chunk_lines(session_lines(con, c["id"]))
            c["chunks"] = len(chunks)
            (out_dir / "chunks" / f"{c['id']}.json").write_text(json.dumps(chunks, ensure_ascii=False), encoding="utf-8")
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    return chosen
