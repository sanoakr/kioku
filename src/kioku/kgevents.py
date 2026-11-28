"""KG の追記ログ（docs/design.md §5.4）。KG の書き込みの正本。1 行 1 事件の JSONL で、書き換えも削除もしない。

表（entity / fact）はこのログを再生して作る派生物。複数のプロセス（サーバー、取り込み、CLI）が書くので、
追記と表への反映はファイルロックで 1 つずつ行う。
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

LOG_NAME = "kg-events.jsonl"
LOCK_NAME = "kg-events.lock"
FORMAT_VERSION = 1
PRIVATE_FILE_MODE = 0o600
EVENT_TYPES = ("entity", "assert", "close", "retract", "supersede")

logger = logging.getLogger(__name__)


class EventLog:
    def __init__(self, root: Path) -> None:
        self.path = root / LOG_NAME
        self.lock_path = root / LOCK_NAME
        root.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def lock(self) -> Iterator[None]:
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, PRIVATE_FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def append(self, type_: str, actor: str, payload: dict, raw: dict | None = None) -> dict:
        """事件を 1 行追記して返す（呼び出し側が lock() の中で呼ぶ）。raw は加工前の入力そのまま。"""
        if type_ not in EVENT_TYPES:
            raise ValueError(f"unknown event type: {type_}")
        now = datetime.now().astimezone()
        event = {
            "v": FORMAT_VERSION, "id": f"e_{now.strftime('%Y%m%dT%H%M%S')}_{secrets.token_hex(4)}",
            "ts": now.isoformat(timespec="seconds"), "type": type_, "actor": actor, "payload": payload,
        }
        if raw is not None:
            event["raw"] = raw
        line = json.dumps(event, ensure_ascii=False, sort_keys=True)
        new = not self.path.exists()
        with self.path.open("ab") as f:
            if new:
                os.chmod(self.path, PRIVATE_FILE_MODE)
            # 前回の書き込みが途中で切れていたら、その行は残したまま改行で区切る
            if f.tell() and self._last_byte() != b"\n":
                f.write(b"\n")
            f.write(line.encode("utf-8") + b"\n")
            f.flush()
            os.fsync(f.fileno())
        return event

    def _last_byte(self) -> bytes:
        with self.path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1)

    def read(self, start: int = 0) -> Iterator[tuple[int, dict | None]]:
        """(行番号, 事件) を返す。読めない行は事件が None（行番号は保つ）。"""
        if not self.path.exists():
            return
        with self.path.open("rb") as f:
            for index, raw in enumerate(f):
                if index < start:
                    continue
                try:
                    yield index, json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("%s の %d 行目が読めない（残したまま飛ばす）", self.path, index + 1)
                    yield index, None

    def count(self) -> int:
        if not self.path.exists():
            return 0
        with self.path.open("rb") as f:
            return sum(1 for _ in f)
