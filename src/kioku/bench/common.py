"""評価の置き場所、会話の分割、引用の照合。"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, time
from pathlib import Path
from typing import Any

# 会話の形と引用の照合は本体と共有する（kioku.transcript）
from ..transcript import (CHUNK_CHARS, TEXT_ROLES, TURN_MAX_CHARS, chunk_lines, clip, normalize, quote_found,  # noqa: F401
                          render_turns, session_lines)

# 夜間バッチ（3:00）と重ならないよう、この時間帯は呼び出しを止める
BATCH_WINDOW = (time(2, 55), time(3, 20))


def bench_dir() -> Path:
    return Path(os.environ.get("KIOKU_BENCH_DIR", Path.home() / ".kioku" / "bench"))


def evalset_dir() -> Path:
    return bench_dir() / "evalset"


def runs_dir() -> Path:
    return bench_dir() / "runs"


def model_slug(model: str) -> str:
    """モデル名をディレクトリ名にする（`qwen3.6:35b-a3b` → `qwen3.6_35b-a3b`）。"""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", model).strip("_")


def in_batch_window(now: datetime) -> bool:
    start, end = BATCH_WINDOW
    return start <= now.time() < end


def seconds_until_window_end(now: datetime) -> float:
    end = datetime.combine(now.date(), BATCH_WINDOW[1], tzinfo=now.tzinfo)
    return max(0.0, (end - now).total_seconds())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
