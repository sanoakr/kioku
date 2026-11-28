import json
from pathlib import Path

import pytest
from conftest import FAKE_TOKEN, SESSION_CC, SESSION_HOOK
from starlette.testclient import TestClient

from kioku import tools
from kioku.config import Settings
from kioku.ingest import ingest_claude_code, ingest_kg, ingest_mempalace
from kioku.mask import MASK, mask
from kioku.server import create_app
from kioku.store import connect

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture()
def settings(tmp_path: Path, cc_file: Path, ui_db: Path, entity_dict: Path) -> Settings:
    # Ollama に届かない URL を明示する（実環境の Ollama に依存させない）
    s = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9")
    con = connect(s.db_path)
    from kioku.archive import Archive

    archive = Archive(s.archive_dir)
    ingest_claude_code(con, archive, [cc_file])
    ingest_mempalace(con, archive, ui_db)
    ingest_kg(con, archive, ui_db, [entity_dict])
    # 本文に秘密情報を含む発話
    con.execute("INSERT INTO turn(session_id, seq, role, text, source, key) VALUES (?,?,?,?,?,?)",
                (SESSION_HOOK, 99, "user", f"鍵は {FAKE_TOKEN} です", "mempalace", "k-secret"))
    con.execute("INSERT INTO turn_fts(rowid, body) SELECT id, '鍵 FAKE' FROM turn WHERE key = 'k-secret'")
    con.commit()
    con.close()
    return s


def test_mask_keeps_prefix_only():
    assert mask(f"x {FAKE_TOKEN} y") == f"x sk-ant-{MASK} y"
    assert mask(None) == "" and mask("普通の文") == "普通の文"
    # 見出しつきの値（日本語の見出し・小文字の token）も伏せる。短い値や見出しの無い説明文は触らない
    value = "RvZAoDwLhcGfI6ms_TEST_xPzv83kM8"
    assert mask(f"- **HTTP トークン**: `{value}`") == f"- **HTTP トークン**: `{MASK}`"
    assert mask(f"token: {value}") == f"token: {MASK}"
    assert mask("トークン: 未設定") == "トークン: 未設定" and mask("token の扱い: 伏せる") == "token の扱い: 伏せる"
    # 見出しの無い長い鍵（大文字・小文字・数字を含む 32 文字以上）も伏せる。16 進だけのハッシュは触らない
    bare = "Ab3" * 28
    assert mask(f"これが使えますか？\n{bare}\n") == f"これが使えますか？\n{MASK}\n"
    # JSON の形・fish の set の形・セッションの cookie も伏せる。名前の一部に SID を含むだけの語は触らない
    assert mask('"SCRAPBOX_CONNECT_SID":\n  "s%3Aabc123.def456"') == f'"SCRAPBOX_CONNECT_SID":\n  "{MASK}"'
    assert mask('set -Ux GITHUB_TOKEN "ghx123456789"') == f'set -Ux GITHUB_TOKEN "{MASK}"'
    assert mask("CONSIDER: something long") == "CONSIDER: something long"
    assert mask("KIOKU_SESSION_DIR: /Users/x/long/path") == "KIOKU_SESSION_DIR: /Users/x/long/path"
    sha = "3243e0c9f1a2b3c4d5e6f708192a3b4c5d6e7f80"
    assert mask(f"commit {sha}") == f"commit {sha}"


def test_cli_search_masks_output(settings: Settings, monkeypatch, capsys):
    import kioku

    monkeypatch.setenv("KIOKU_HOME", str(settings.home))
    monkeypatch.setenv("KIOKU_OLLAMA_URL", settings.ollama_url)
    for extra in ([], ["--json"]):
        assert kioku.main(["search", "FAKE", "--mode", "lex", *extra]) == 0
        out = capsys.readouterr().out
        assert f"sk-ant-{MASK}" in out and FAKE_TOKEN not in out


def test_search_tool_masks_and_filters(settings: Settings):
    out = tools.search_sessions(settings, "禁止")
    assert out["mode"] == "lex" and [s["session_id"] for s in out["sessions"]] == [SESSION_HOOK]
    assert tools.search_sessions(settings, "禁止", project="claude.ai")["count"] == 0
    assert tools.search_sessions(settings, "x", mode="bad")["error"]
    assert "届かない" in tools.search_sessions(settings, "禁止", mode="sem")["error"]  # 明示した mode ではエラーにする
    dumped = json.dumps(tools.search_sessions(settings, "FAKE"), ensure_ascii=False)
    assert FAKE_TOKEN not in dumped


def test_get_session_tool_pages_and_masks(settings: Settings):
    first = tools.get_session(settings, SESSION_HOOK, limit=2)
    assert len(first["turns"]) == 2 and first["next_seq"] is not None
    rest = tools.get_session(settings, SESSION_HOOK, from_seq=first["next_seq"], limit=50)
    text = json.dumps(rest, ensure_ascii=False)
    assert FAKE_TOKEN not in text and MASK in text and rest["next_seq"] is None
    assert tools.get_session(settings, SESSION_CC, roles=["user"])["turns"][0]["role"] == "user"
    assert tools.get_session(settings, "none")["error"] == "session-not-found"
    assert tools.status(settings)["turns"] > 0 and "kg" not in tools.status(settings)  # KG は移行の記録で、状態にも出さない


def _rpc(client, token, method, params=None, id_=1):
    headers = dict(HEADERS) | ({"Authorization": f"Bearer {token}"} if token else {})
    return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


def test_mcp_endpoint_requires_token_and_lists_tools(settings: Settings):
    with TestClient(create_app(settings)) as client:
        token = settings.token_path.read_text().strip()
        assert _rpc(client, None, "tools/list").status_code == 401
        assert _rpc(client, "wrong", "tools/list").status_code == 401
        init = _rpc(client, token, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        assert init.status_code == 200 and init.json()["result"]["serverInfo"]["name"] == "kioku"
        names = {t["name"] for t in _rpc(client, token, "tools/list").json()["result"]["tools"]}
        # リモートから使えるのは読み取りとノートの追記だけ（KG のツールは 2026-11-28 に外した）
        assert names == {"kioku_search", "kioku_get_session", "kioku_topic", "kioku_note", "kioku_recent_notes", "kioku_status"}
        call = _rpc(client, token, "tools/call", {"name": "kioku_search", "arguments": {"query": "禁止"}})
        assert call.status_code == 200
        content = call.json()["result"]
        assert SESSION_HOOK in json.dumps(content, ensure_ascii=False)
        assert client.get("/health").json() == {"ok": True}
