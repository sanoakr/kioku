"""合成データの fixture。実データは使わない。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from kioku.adapters.common import encode_cwd
from kioku.archive import Archive
from kioku.store import connect

SESSION_CC = "11111111-1111-1111-1111-111111111111"
SESSION_HOOK = "22222222-2222-2222-2222-222222222222"
SESSION_EXPORT = "33333333-3333-3333-3333-333333333333"
FAKE_TOKEN = "sk-ant-" + "A" * 40


def _rec(type_: str, content, ts: str, **extra) -> dict:
    return {"type": type_, "sessionId": SESSION_CC, "cwd": str(Path.home() / "work" / "kioku"),
            "timestamp": ts, "message": {"role": type_, "content": content}, **extra}


CC_RECORDS = [
    {"type": "ai-title", "aiTitle": "認証基盤の設計", "sessionId": SESSION_CC},
    _rec("user", "認証基盤の設計を相談したい", "2026-11-01T01:00:00Z"),
    _rec("assistant", [{"type": "thinking", "thinking": "秘密の思考"},
                       {"type": "text", "text": "Bearer トークンで認証します。"},
                       {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}], "2026-11-01T01:00:05Z"),
    _rec("user", [{"type": "tool_result", "content": "README.md\nsrc"}], "2026-11-01T01:00:06Z"),
    _rec("user", "<command-name>/clear</command-name>", "2026-11-01T01:01:00Z", isMeta=True),
]


@pytest.fixture()
def cc_file(tmp_path: Path) -> Path:
    d = tmp_path / "projects" / encode_cwd(str(Path.home() / "work" / "kioku"))
    d.mkdir(parents=True)
    path = d / f"{SESSION_CC}.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in CC_RECORDS) + "\n", encoding="utf-8")
    return path


UI_SCHEMA = """
CREATE TABLE drawer(id TEXT PRIMARY KEY, collection TEXT, wing TEXT, room TEXT, hall TEXT, added_by TEXT,
    agent TEXT, type TEXT, topic TEXT, source_raw TEXT, source_kind TEXT, source_path TEXT, source_url TEXT,
    source_exists INTEGER, session_key TEXT, parent_id TEXT, chunk_index INTEGER, filed_at TEXT, event_at TEXT,
    event_origin TEXT, body TEXT);
CREATE TABLE session(key TEXT PRIMARY KEY, kind TEXT, title TEXT, wing TEXT, rooms TEXT, started_at TEXT,
    event_origin TEXT, last_filed_at TEXT, drawer_count INTEGER, segment_count INTEGER, body_chars INTEGER,
    source_path TEXT, source_exists INTEGER);
CREATE TABLE entity(id TEXT PRIMARY KEY, name TEXT, type TEXT, properties TEXT, created_at TEXT);
CREATE TABLE triple(id TEXT PRIMARY KEY, subject TEXT, predicate TEXT, object TEXT, valid_from TEXT, valid_to TEXT,
    confidence REAL, source_file TEXT, source_drawer_id TEXT, drawer_ref TEXT, extracted_at TEXT);
"""


def _drawer(id_, session, kind, body, parent=None, chunk=0, filed="2026-10-01T10:00:00", **kw) -> dict:
    return {"id": id_, "collection": "mempalace_drawers", "wing": kw.get("wing", "claude_projects"),
            "source_kind": kind, "session_key": session, "parent_id": parent, "chunk_index": chunk,
            "filed_at": filed, "event_at": kw.get("event_at"), "agent": kw.get("agent"), "body": body}


HOOK_SAVE_1 = f"SessionEnd 保存 (session={SESSION_HOOK}, time=2026-10-01 09:58)\n---\nUSER: 禁止事項を確認して\n---\nASSISTANT: 了解です"
HOOK_SAVE_2 = HOOK_SAVE_1 + "\n---\nUSER: ok\n---\nASSISTANT: 木・金リリース禁止です"


@pytest.fixture()
def ui_db(tmp_path: Path) -> Path:
    path = tmp_path / "ui.db"
    con = sqlite3.connect(path)
    con.executescript(UI_SCHEMA)
    projects = str(Path.home() / ".claude" / "projects" / encode_cwd(str(Path.home() / "work" / "kioku")))
    drawers = [
        # 1 回目の保存を 2 chunk に分割（chunk 境界で発話が切れる）
        _drawer("h1_c0", SESSION_HOOK, "hook", HOOK_SAVE_1[:60], parent="h1", chunk=0),
        _drawer("h1_c1", SESSION_HOOK, "hook", HOOK_SAVE_1[60:], parent="h1", chunk=1),
        # 2 回目の保存は 1 回目の内容を含む（hook は会話を丸ごと保存し直す）
        _drawer("h2", SESSION_HOOK, "hook", HOOK_SAVE_2, filed="2026-10-01T11:00:00"),
        _drawer("e1", SESSION_EXPORT, "claude_ai_export", "> 埋め込みモデルとは？\n[web_search] {}\n埋め込みは文の数値表現です。",
                wing="conversations_export"),
        # claude_code の jsonl と同じセッション（jsonl を優先する）
        _drawer("c1", SESSION_CC, "cc_jsonl", "> 古い取り込み\n回答"),
        _drawer("d1_c0", None, "diary", "SESSION:2026-10-01|", parent="d1", wing="wing_claude-code", agent="claude-code"),
        _drawer("d1_c1", None, "diary", "learned:bigram", parent="d1", chunk=1, wing="wing_claude-code", agent="claude-code"),
    ]
    for d in drawers:
        con.execute(f"INSERT INTO drawer({','.join(d)}) VALUES ({','.join('?' * len(d))})", list(d.values()))
    for key, kind, src in [
        (SESSION_HOOK, "hook", f"{projects}/{SESSION_HOOK}.jsonl"),
        (SESSION_EXPORT, "claude_ai_export", f"/x/conversations-export/{SESSION_EXPORT}.json"),
        (SESSION_CC, "cc_jsonl", f"{projects}/{SESSION_CC}.jsonl"),
    ]:
        con.execute("INSERT INTO session(key, kind, title, wing, source_path) VALUES (?,?,?,?,?)",
                    (key, kind, f"title {kind}", "w", src))
    for eid, name in [("mempalace", "MemPalace"), ("fts5", "FTS5"), ("old_host", "old host"),
                      ("木・金リリース禁止", "木・金リリース禁止"), ("key", f"鍵 {FAKE_TOKEN}")]:
        con.execute("INSERT INTO entity VALUES (?,?,'unknown','{}',NULL)", (eid, name))
    for tid, subj, pred, obj, vf, vt, ref in [
        ("t1", "mempalace", "uses", "fts5", "2026-01-01", None, "h2"),
        ("t2", "mempalace", "stored_at", "old_host", "2026-01-01", "2026-06-30", "h1_c1"),
        ("t3", "mempalace", "constrained_by", "木・金リリース禁止", "2026-09-01", None, None),
        ("t4", "mempalace", "has_key", "key", None, None, "d1_c0"),
    ]:
        con.execute("INSERT INTO triple VALUES (?,?,?,?,?,?,1.0,NULL,?,?,'2026-10-01')", (tid, subj, pred, obj, vf, vt, ref, ref))
    con.commit()
    con.close()
    return path


@pytest.fixture()
def entity_dict(tmp_path: Path) -> Path:
    """mempalace-batch と同じ形の entity 辞書。別名の「共通」は 2 つの entity に付いている。"""
    path = tmp_path / "entity_dict.yaml"
    path.write_text(
        "entities:\n"
        "  - canonical: \"MemPalace\"\n    aliases: [\"メムパレス\", \"共通\"]\n"
        "  - canonical: \"FTS5\"\n    aliases: [\"全文検索\", \"共通\"]\n"
        "  - canonical: \"Unknown Thing\"\n    aliases: [\"記憶の外\"]\n"
        "predicates:\n  - canonical: \"uses\"\n    aliases: [\"adopts\"]\n",
        encoding="utf-8")
    return path


@pytest.fixture()
def kioku(tmp_path: Path):
    con = connect(tmp_path / "home" / "kioku.db")
    yield con, Archive(tmp_path / "home" / "archive")
    con.close()
