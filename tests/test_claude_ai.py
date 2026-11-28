import gzip
import json
from pathlib import Path

import pytest

from conftest import SESSION_EXPORT

from kioku.ingest import ingest_claude_ai, ingest_mempalace
from kioku.search import search


OWN = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER = "bbbbbbbb-0000-4000-8000-000000000002"


def _conv(messages, updated="2026-10-01T00:00:00Z", account=OWN, uuid=SESSION_EXPORT) -> dict:
    return {"uuid": uuid, "name": "埋め込みの質問", "created_at": "2026-10-01T00:00:00Z",
            "updated_at": updated, "account": {"uuid": account} if account else None, "chat_messages": messages}


M1 = {"uuid": "m1", "sender": "human", "text": "", "created_at": "2026-10-01T00:00:01Z",
      "content": [{"type": "text", "text": "認証基盤とは何ですか"}], "attachments": [
          {"file_name": "memo.txt", "extracted_content": "添付の本文です"}]}
M2 = {"uuid": "m2", "sender": "assistant", "text": "", "created_at": "2026-10-01T00:00:05Z", "attachments": [],
      "content": [{"type": "thinking", "thinking": "秘密の思考"},
                  {"type": "tool_use", "name": "web_search", "input": {"query": "x"}},
                  {"type": "tool_result", "content": [{"type": "text", "text": "検索結果"}]},
                  {"type": "text", "text": "認証基盤は認証を担う仕組みです"}]}
M3_OLD = {"uuid": "m3", "sender": "human", "text": "古い形式の本文", "content": [], "attachments": [],
          "created_at": "2026-10-01T00:00:09Z"}


def _write(tmp_path: Path, name: str, data) -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def _turns(con):
    return [(r["role"], r["text"][:12]) for r in con.execute(
        "SELECT role, text FROM turn WHERE session_id = ? ORDER BY seq", (SESSION_EXPORT,))]


def test_parse_roles_attachments_and_old_format(kioku, tmp_path: Path):
    con, archive = kioku
    stats = ingest_claude_ai(con, archive, [_write(tmp_path, "c.json", [_conv([M1, M2, M3_OLD])])], OWN)
    assert stats.turns_added == 6
    assert _turns(con) == [
        ("user", "認証基盤とは何ですか"), ("text", "[添付: memo.tx"), ("tool_call", "[web_search]"),
        ("tool_result", "検索結果"), ("assistant", "認証基盤は認証を担う仕組"), ("user", "古い形式の本文"),
    ]
    s = con.execute("SELECT project, title, started_at FROM session WHERE id = ?", (SESSION_EXPORT,)).fetchone()
    assert (s["project"], s["title"]) == ("claude.ai", "埋め込みの質問") and s["started_at"]
    # thinking は索引しないが、保管庫の元データには残る
    assert "秘密の思考" not in " ".join(r["text"] for r in con.execute("SELECT text FROM turn"))
    blob = con.execute("SELECT blob FROM turn LIMIT 1").fetchone()[0]
    assert "秘密の思考" in archive.get(blob).decode()


def test_versions_are_merged_and_idempotent(kioku, tmp_path: Path):
    con, archive = kioku
    _write(tmp_path, "old.json", _conv([M1], "2026-10-01T00:00:00Z"))
    _write(tmp_path, "new.json", _conv([M1, M2], "2026-10-02T00:00:00Z"))
    first = ingest_claude_ai(con, archive, [tmp_path], OWN)
    assert first.turns_added == 5 and first.turns_skipped == 2  # 新しい版の M1 は重複
    n = con.execute("SELECT count(*) FROM turn").fetchone()[0]
    assert ingest_claude_ai(con, archive, [tmp_path], OWN).unchanged == 2
    assert con.execute("SELECT count(*) FROM turn").fetchone()[0] == n
    refs = [r[0] for r in con.execute("SELECT ref FROM turn WHERE session_id = ?", (SESSION_EXPORT,))]
    assert len(refs) == len(set(refs))


def test_replaces_mempalace_turns(kioku, ui_db: Path, tmp_path: Path):
    con, archive = kioku
    ingest_mempalace(con, archive, ui_db)
    before = con.execute("SELECT count(*) FROM turn WHERE session_id = ? AND source = 'mempalace'", (SESSION_EXPORT,)).fetchone()[0]
    stats = ingest_claude_ai(con, archive, [_write(tmp_path, "c.json", [_conv([M1, M2])])], OWN)
    assert stats.turns_replaced == before
    assert {r[0] for r in con.execute("SELECT source FROM turn WHERE session_id = ?", (SESSION_EXPORT,))} == {"claude_ai"}
    assert [h.session_id for h in search(con, "認証基盤")] == [SESSION_EXPORT]


def test_other_accounts_are_never_ingested_or_archived(kioku, tmp_path: Path):
    """組織のエクスポートには他のメンバーの会話が混ざる。自分のものだけを取り込み、他は保管庫にも入れない。"""
    con, archive = kioku
    mine = _conv([M1], uuid=SESSION_EXPORT)
    theirs = _conv([{**M1, "uuid": "x1", "content": [{"type": "text", "text": "他人の秘密の相談"}]}], account=OTHER, uuid="other-conv")
    nameless = _conv([M1], account=None, uuid="no-account")
    stats = ingest_claude_ai(con, archive, [_write(tmp_path, "org.json", [mine, theirs, nameless])], OWN)
    assert stats.skipped_other_account == 2 and stats.sources == 1
    assert [r[0] for r in con.execute("SELECT id FROM session")] == [SESSION_EXPORT]
    assert "他人の秘密の相談" not in " ".join(r[0] for r in con.execute("SELECT text FROM turn"))
    # 保管庫（台帳と元データ）にも入っていない
    ledger = archive.ledger.read_text() if archive.ledger.exists() else ""
    assert "other-conv" not in ledger and "no-account" not in ledger
    secret = "他人の秘密の相談".encode()
    assert not any(secret in gzip.decompress(p.read_bytes()) for p in archive.root.rglob("*.gz"))


def test_resolve_account_by_email_from_users_json(tmp_path: Path):
    from kioku.adapters.claude_ai import resolve_account

    (tmp_path / "users.json").write_text(json.dumps([
        {"uuid": OWN, "email_address": "Me@Example.org", "full_name": "me"},
        {"uuid": OTHER, "email_address": "other@example.org", "full_name": "x"}]))
    assert resolve_account(OWN, [tmp_path]) == OWN
    assert resolve_account("me@example.org", [tmp_path]) == OWN
    assert resolve_account("me@example.org", [tmp_path / "conversations.json"]) == OWN
    with pytest.raises(ValueError, match="users.json"):
        resolve_account("nobody@example.org", [tmp_path])


def test_cli_requires_an_account(tmp_path: Path, monkeypatch):
    import kioku

    monkeypatch.setenv("KIOKU_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KIOKU_CLAUDE_ACCOUNT", raising=False)
    f = _write(tmp_path, "c.json", [_conv([M1])])
    with pytest.raises(SystemExit, match="アカウント"):
        kioku.main(["ingest", "claude-ai", str(f)])
    monkeypatch.setenv("KIOKU_CLAUDE_ACCOUNT", OWN)
    assert kioku.main(["ingest", "claude-ai", str(f)]) == 0
