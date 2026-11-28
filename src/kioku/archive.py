"""保管庫（docs/design.md §5.1）。元データを内容ハッシュで追記保存する。消す操作は持たない。"""
from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# 保管庫は会話の全文を含むので所有者以外から読めないようにする
PRIVATE_DIR_MODE = 0o700
LEDGER_NAME = "sources.jsonl"
LEDGER_LOCK_NAME = "ledger.lock"


class Archive:
    """blobs/<2文字>/<sha256>.gz と、取り込んだ元データの台帳 sources.jsonl。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        root.chmod(PRIVATE_DIR_MODE)
        self.ledger = root / LEDGER_NAME
        self.ledger_lock = root / LEDGER_LOCK_NAME
        self._seen: set[tuple[str, str]] = set()
        if self.ledger.exists():
            for line in self.ledger.read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                self._seen.add((rec["sha256"], rec["uri"]))

    @contextmanager
    def lock(self):
        """台帳の追記と書き換え（取り除き）を 1 つずつにする。"""
        fd = os.open(self.ledger_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def blob_path(self, sha: str) -> Path:
        return self.root / "blobs" / sha[:2] / f"{sha}.gz"

    def put(self, data: bytes, kind: str, uri: str, mtime: float | None = None) -> str:
        """元データを保存して sha256 を返す。同じ内容・同じ URI は二度書かない。"""
        sha = hashlib.sha256(data).hexdigest()
        path = self.blob_path(sha)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(gzip.compress(data, mtime=0))
            os.replace(tmp, path)
        if (sha, uri) not in self._seen:
            rec = {
                "sha256": sha, "kind": kind, "uri": uri, "size": len(data),
                "mtime": mtime, "imported_at": datetime.now().isoformat(timespec="seconds"),
            }
            with self.lock(), self.ledger.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._seen.add((sha, uri))
        return sha

    def get(self, sha: str) -> bytes:
        return gzip.decompress(self.blob_path(sha).read_bytes())

    def entries(self) -> list[dict]:
        """台帳の全行（取り込んだ順）。"""
        if not self.ledger.exists():
            return []
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
