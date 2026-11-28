"""索引 kioku.db（docs/design.md §5.2）。保管庫から作り直せる派生物。"""
from __future__ import annotations

import hashlib
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .models import SOURCE_PRIORITY, Role, Session, Source
from .textindex import TOKENIZER_VERSION, index_text

PRIVATE_FILE_MODE = 0o600
BUSY_TIMEOUT_MS = 30_000
# 語彙索引に入れない役割（META は hook のヘッダなど）
UNINDEXED_ROLES = {Role.META}


def empty_session_sql(alias: str = "session") -> str:
    """中身の無い会話（/clear だけ、疎通確認、応答の前に止めたものなど）に当たる SQL の条件。

    Claude Code と claude.ai の会話で、Claude の応答もツールの呼び出しも無いもの。ノートと mempalace は対象外。
    """
    return (f"({alias}.source IN ('claude_code', 'claude_ai') AND NOT EXISTS (SELECT 1 FROM turn x"
            f" WHERE x.session_id = {alias}.id AND x.role IN ('assistant', 'tool_call')))")

SCHEMA = """
CREATE TABLE IF NOT EXISTS session(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, project TEXT, cwd TEXT, host TEXT, title TEXT,
    started_at TEXT, ended_at TEXT, turn_count INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS session_started ON session(started_at);
CREATE INDEX IF NOT EXISTS session_project ON session(project);
CREATE TABLE IF NOT EXISTS turn(
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL,
    ts TEXT, text TEXT NOT NULL, source TEXT NOT NULL, key TEXT NOT NULL UNIQUE,
    blob TEXT, ref TEXT, sidechain INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS turn_session ON turn(session_id, seq);
CREATE VIRTUAL TABLE IF NOT EXISTS turn_fts USING fts5(body, content='', contentless_delete=1);
-- 意味検索の窓（docs/design.md §7.2）。ベクトルは chunk_vec（vec0、rowid = chunk.id）に入る
CREATE TABLE IF NOT EXISTS chunk(
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, first_turn INTEGER NOT NULL, last_turn INTEGER NOT NULL,
    text TEXT NOT NULL, text_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunk_session ON chunk(session_id);
-- KG（docs/design.md §5.4）。正本は archive/kg-events.jsonl（追記ログ）。この表はそれを再生した派生物
CREATE TABLE IF NOT EXISTS entity(
    id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT,
    pending INTEGER DEFAULT 0,  -- 書き込みで初めて現れた名前。週次レビューで昇格か統合を決める
    origin TEXT
);
CREATE TABLE IF NOT EXISTS entity_alias(entity_id TEXT NOT NULL, alias TEXT NOT NULL, canonical TEXT);
CREATE INDEX IF NOT EXISTS entity_alias_id ON entity_alias(entity_id);
CREATE INDEX IF NOT EXISTS entity_alias_alias ON entity_alias(alias COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS predicate_alias(alias TEXT NOT NULL, canonical TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS predicate_alias_alias ON predicate_alias(alias COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS fact(
    id TEXT PRIMARY KEY, subject TEXT NOT NULL, predicate TEXT NOT NULL, object TEXT NOT NULL,
    valid_from TEXT, valid_to TEXT, recorded_at TEXT, confidence REAL,
    source_session TEXT, source_ref TEXT, source_file TEXT, quote TEXT,
    status TEXT NOT NULL DEFAULT 'active',  -- active / retracted（誤りとして取り消した。消さずに残す）
    status_reason TEXT, close_reason TEXT, origin TEXT, actor TEXT, event_id TEXT,
    subject_raw TEXT, predicate_raw TEXT, object_raw TEXT,  -- 書かれたままの値（正規化の前）
    supersedes TEXT, superseded_by TEXT
);
CREATE INDEX IF NOT EXISTS fact_subject ON fact(subject);
CREATE INDEX IF NOT EXISTS fact_object ON fact(object);
-- 取り込み済みの元データ（同じ内容なら読み直さない）
CREATE TABLE IF NOT EXISTS ingested(uri TEXT PRIMARY KEY, sha256 TEXT NOT NULL, ingested_at TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS note(
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, tags TEXT, supersedes TEXT, created_at TEXT NOT NULL,
    source_session TEXT  -- 日誌の元になった会話（夜間バッチの日誌。会話の要約として検索結果などに添える）
);
CREATE INDEX IF NOT EXISTS note_created ON note(created_at);
-- オーナーの訂正（docs/design.md §5.8）。派生物で、元は保管庫の訂正のノート（kind=correction）。notes._index が書く
CREATE TABLE IF NOT EXISTS correction(
    note_id TEXT PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL, target_type TEXT, target_text TEXT,
    target_names TEXT, text TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS correction_target ON correction(target);
-- 会話ごとの要約（docs/design.md §5.6）。派生物で、元は derived/episode-steps.jsonl（LLM の出力の版つきのキャッシュ）。kioku.episodes が書く
CREATE TABLE IF NOT EXISTS episode(
    session_id TEXT PRIMARY KEY, generator TEXT NOT NULL, input_key TEXT NOT NULL,
    title TEXT, one_line TEXT, sections TEXT NOT NULL,
    first_ts TEXT, last_ts TEXT, last_turn_id INTEGER, parts INTEGER, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS episode_last ON episode(last_ts);
"""


class TokenizerMismatch(RuntimeError):
    """索引を作ったときと変換規則の版が違う。`kioku reindex` で作り直す。"""


def connect(path: Path, check_tokenizer: bool = True) -> sqlite3.Connection:
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    if new:
        path.chmod(PRIVATE_FILE_MODE)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    # 取り込み（launchd）とサーバーが同じ DB に書くので、ロックは待つ
    con.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    con.executescript(SCHEMA)
    _migrate_kg(con)
    # 足した列の索引は、列を足したあとで作る
    con.execute("CREATE INDEX IF NOT EXISTS note_source ON note(source_session)")
    row = con.execute("SELECT value FROM meta WHERE key = 'tokenizer'").fetchone()
    if row is None:
        con.execute("INSERT INTO meta VALUES ('tokenizer', ?)", (TOKENIZER_VERSION,))
        con.commit()
    elif row[0] != TOKENIZER_VERSION and check_tokenizer:
        raise TokenizerMismatch(f"index built with {row[0]}, current is {TOKENIZER_VERSION}")
    return con


# 古い版の entity / fact に足す列（KG は派生テーブルなので、足りない列は ALTER で足してから再生し直す）
KG_ADDED_COLUMNS = {
    "entity": {"pending": "INTEGER DEFAULT 0", "origin": "TEXT"},
    "fact": {
        "quote": "TEXT", "status": "TEXT NOT NULL DEFAULT 'active'", "status_reason": "TEXT", "close_reason": "TEXT",
        "origin": "TEXT", "actor": "TEXT", "event_id": "TEXT", "subject_raw": "TEXT", "predicate_raw": "TEXT",
        "object_raw": "TEXT", "supersedes": "TEXT", "superseded_by": "TEXT",
    },
}


# 後から足した列（古い DB には接続時に足す）。KG のほかにノートも
ADDED_COLUMNS = {**KG_ADDED_COLUMNS, "note": {"source_session": "TEXT"}}


def _migrate_kg(con: sqlite3.Connection) -> None:
    for table, columns in ADDED_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def already_ingested(con: sqlite3.Connection, uri: str, sha: str) -> bool:
    row = con.execute("SELECT sha256 FROM ingested WHERE uri = ?", (uri,)).fetchone()
    return row is not None and row[0] == sha


def mark_ingested(con: sqlite3.Connection, uri: str, sha: str) -> None:
    con.execute(
        "INSERT INTO ingested VALUES (?, ?, datetime('now', 'localtime'))"
        " ON CONFLICT(uri) DO UPDATE SET sha256 = excluded.sha256, ingested_at = excluded.ingested_at",
        (uri, sha),
    )


def _turn_keys(session: Session) -> list[str]:
    """発話の重複判定キー。

    元データを持つ入口（claude_code は jsonl の行、claude_ai はメッセージの uuid）は ref で一意になる。
    mempalace の hook 保存は同じ会話を
    何度も保存するので、保存（segment）の中での同一発話の出現順 k を使い、保存をまたいで一致させる。
    """
    keys: list[str] = []
    bounds = (session.segments or [0]) + [len(session.turns)]
    for start, end in zip(bounds, bounds[1:]):
        seen: Counter[tuple[str, str]] = Counter()
        for t in session.turns[start:end]:
            if session.source is not Source.MEMPALACE:
                parts = (session.id, t.role, t.ref or "", t.text)
            else:
                seen[(t.role, t.text)] += 1
                parts = (session.id, t.role, t.text, str(seen[(t.role, t.text)]))
            keys.append(hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest())
    return keys


@dataclass
class IngestResult:
    added: int = 0
    skipped: int = 0  # 重複
    replaced: int = 0  # 優先度の高い入口に置き換えた発話
    ignored_session: bool = False  # 優先度の高い入口が既にある


def ingest_session(con: sqlite3.Connection, session: Session, blob: str | dict[str, str]) -> IngestResult:
    """1 セッションを索引に入れる。冪等。呼び出し側で commit する。

    blob はファイル全体の blob、または発話の ref → blob の対応。
    """
    res = IngestResult()
    cur = con.execute("SELECT source FROM session WHERE id = ?", (session.id,)).fetchone()
    if cur is not None:
        current = Source(cur["source"])
        if SOURCE_PRIORITY[current] < SOURCE_PRIORITY[session.source]:
            res.ignored_session = True
            # 発話は採らないが、欠けているメタデータは補う（取り込みの順序で結果が変わらないように）
            con.execute("UPDATE session SET title = COALESCE(title, ?), project = COALESCE(project, ?) WHERE id = ?",
                        (session.title, session.project, session.id))
            return res
        if SOURCE_PRIORITY[current] > SOURCE_PRIORITY[session.source]:
            res.replaced = _drop_source(con, session.id, current)
    con.execute(
        "INSERT INTO session(id, source, project, cwd, host, title) VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(id) DO UPDATE SET source = excluded.source,"
        " project = COALESCE(excluded.project, project), cwd = COALESCE(excluded.cwd, cwd),"
        " host = COALESCE(excluded.host, host), title = COALESCE(excluded.title, title)",
        (session.id, session.source, session.project, session.cwd, session.host, session.title),
    )
    seq = con.execute("SELECT COALESCE(MAX(seq), -1) FROM turn WHERE session_id = ?", (session.id,)).fetchone()[0]
    for t, key in zip(session.turns, _turn_keys(session)):
        if con.execute("SELECT 1 FROM turn WHERE key = ?", (key,)).fetchone():
            res.skipped += 1
            continue
        seq += 1
        tid = con.execute(
            "INSERT INTO turn(session_id, seq, role, ts, text, source, key, blob, ref, sidechain)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (session.id, seq, t.role, t.ts, t.text, session.source, key,
             blob.get(t.ref or "") if isinstance(blob, dict) else blob, t.ref, int(t.sidechain)),
        ).lastrowid
        if t.role not in UNINDEXED_ROLES:
            con.execute("INSERT INTO turn_fts(rowid, body) VALUES (?, ?)", (tid, index_text(t.text)))
        res.added += 1
    _refresh_session(con, session.id)
    return res


def _drop_source(con: sqlite3.Connection, session_id: str, source: Source) -> int:
    ids = [r[0] for r in con.execute("SELECT id FROM turn WHERE session_id = ? AND source = ?", (session_id, source))]
    for tid in ids:
        con.execute("DELETE FROM turn_fts WHERE rowid = ?", (tid,))
    con.execute("DELETE FROM turn WHERE session_id = ? AND source = ?", (session_id, source))
    return len(ids)


def _refresh_session(con: sqlite3.Connection, session_id: str) -> None:
    con.execute(
        "UPDATE session SET turn_count = (SELECT count(*) FROM turn WHERE session_id = :id),"
        " started_at = (SELECT min(ts) FROM turn WHERE session_id = :id),"
        " ended_at = (SELECT max(ts) FROM turn WHERE session_id = :id) WHERE id = :id",
        {"id": session_id},
    )


def reindex(con: sqlite3.Connection) -> int:
    """語彙索引を現在の変換規則で作り直す。"""
    con.execute("DELETE FROM turn_fts")
    n = 0
    for r in con.execute("SELECT id, role, text FROM turn").fetchall():
        if r["role"] not in UNINDEXED_ROLES:
            con.execute("INSERT INTO turn_fts(rowid, body) VALUES (?, ?)", (r["id"], index_text(r["text"])))
            n += 1
    con.execute("INSERT INTO meta VALUES ('tokenizer', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (TOKENIZER_VERSION,))
    con.commit()
    return n
