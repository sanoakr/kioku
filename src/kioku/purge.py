"""他のアカウントの claude.ai の会話を、保管庫と索引から取り除く（docs/design.md §6.5）。

保管庫は消さないのが原則だが、他人のプライバシーに関わるデータは取り除く（この原則の唯一の例外）。
組織のエクスポートに混ざっていた他のメンバーの会話が、取り込みの不備で入ってしまったときのための道具。
既定は取り除く対象の件数を出すだけ。実行（apply）は、会話を受け取るサーバーが止まっているときだけできる。
取り除いたことは、中身を含まない記録（purges.jsonl）に残す。
"""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import embed
from .archive import Archive

PURGE_LOG = "purges.jsonl"
HEALTH_TIMEOUT_S = 2


@dataclass
class Plan:
    keep_account: str
    entries: list[dict] = field(default_factory=list)  # 取り除く台帳の行
    conversations: set[str] = field(default_factory=set)  # 取り除く会話の uuid
    kept: int = 0  # 残す claude.ai の台帳の行
    missing_blobs: int = 0
    db: dict = field(default_factory=dict)

    @property
    def bytes(self) -> int:
        return sum(e.get("size", 0) for e in self.entries)


def _account_of(archive: Archive, sha: str) -> str | None | bool:
    """元データ（claude.ai の 1 会話）のアカウント。blob が無ければ False。"""
    path = archive.blob_path(sha)
    if not path.exists():
        return False
    return ((json.loads(gzip.decompress(path.read_bytes())).get("account")) or {}).get("uuid")


def plan(archive: Archive, con: sqlite3.Connection | None, keep_account: str) -> Plan:
    """取り除く対象を数える。何も変更しない。アカウントが違う、または書かれていない会話が対象。"""
    p = Plan(keep_account)
    for e in archive.entries():
        if e["kind"] != "claude_ai":
            continue
        account = _account_of(archive, e["sha256"])
        if account is False:
            p.missing_blobs += 1
        if account == keep_account:
            p.kept += 1
            continue
        p.entries.append(e)
        p.conversations.add(e["uri"].removeprefix("claude_ai:"))
    # 同じ uuid の会話の版が、自分のアカウントでも残っていれば、その会話は残す（取り除くのは別のアカウントのもの）
    kept_uuids = {e["uri"].removeprefix("claude_ai:") for e in archive.entries()
                  if e["kind"] == "claude_ai" and e not in p.entries}
    p.conversations -= kept_uuids
    if con is not None:
        p.db = _db_counts(con, p.conversations)
    return p


def _db_counts(con: sqlite3.Connection, uuids: set[str]) -> dict:
    marks = ",".join("?" * len(uuids)) or "''"
    ids = list(uuids)
    one = lambda sql: con.execute(sql, ids).fetchone()[0]
    return {
        "sessions": one(f"SELECT count(*) FROM session WHERE id IN ({marks})"),
        "turns": one(f"SELECT count(*) FROM turn WHERE session_id IN ({marks})"),
        "embedded_windows": one(f"SELECT count(*) FROM chunk WHERE session_id IN ({marks})"),
        "kg_facts_citing": one(f"SELECT count(*) FROM fact WHERE source_session IN ({marks})"),
    }


def server_is_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=HEALTH_TIMEOUT_S):
            return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def apply(archive: Archive, con: sqlite3.Connection, p: Plan, reason: str) -> dict:
    """索引、元データ、台帳から取り除く。呼び出し側が、サーバーとほかの書き込みが止まっていることを確かめておく。"""
    uuids = sorted(p.conversations)
    marks = ",".join("?" * len(uuids)) or "''"
    embed.load_vec(con)
    with archive.lock():
        # 1. 索引（意味検索の窓、語彙索引、発話、セッション、取り込み済みの記録）
        chunk_ids = [r[0] for r in con.execute(f"SELECT id FROM chunk WHERE session_id IN ({marks})", uuids)]
        turn_ids = [r[0] for r in con.execute(f"SELECT id FROM turn WHERE session_id IN ({marks})", uuids)]
        if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'chunk_vec'").fetchone():
            con.executemany("DELETE FROM chunk_vec WHERE rowid = ?", [(i,) for i in chunk_ids])
        con.executemany("DELETE FROM chunk WHERE id = ?", [(i,) for i in chunk_ids])
        con.executemany("DELETE FROM turn_fts WHERE rowid = ?", [(i,) for i in turn_ids])
        con.execute(f"DELETE FROM turn WHERE session_id IN ({marks})", uuids)
        con.execute(f"DELETE FROM session WHERE id IN ({marks})", uuids)
        for u in uuids:
            con.execute("DELETE FROM ingested WHERE uri LIKE ?", (f"claude_ai:{u}@%",))
        con.commit()
        # 2. 元データ（blob）。同じ blob を残す行が使っていなければ消す
        shas = {e["sha256"] for e in p.entries}
        kept_shas = {e["sha256"] for e in archive.entries() if e not in p.entries}
        removed_blobs = 0
        for sha in shas - kept_shas:
            path = archive.blob_path(sha)
            if path.exists():
                path.unlink()
                removed_blobs += 1
        # 3. 台帳から取り除く（一時ファイルに書いて置き換える）
        drop = {(e["sha256"], e["uri"]) for e in p.entries}
        lines = [ln for ln in archive.ledger.read_text(encoding="utf-8").splitlines()
                 if ln.strip() and (json.loads(ln)["sha256"], json.loads(ln)["uri"]) not in drop]
        tmp = archive.ledger.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, archive.ledger)
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"), "reason": reason,
            "kind": "claude_ai", "kept_account": p.keep_account, "conversations": len(uuids),
            "ledger_rows": len(p.entries), "blobs_removed": removed_blobs, "bytes": p.bytes, "db": p.db,
        }
        with (archive.root / PURGE_LOG).open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    # 4. 削除した内容を DB のファイルからも消す（VACUUM は削除済みのページを解放する）
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("VACUUM")
    return record
