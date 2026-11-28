import gzip
from pathlib import Path
from urllib.parse import quote

import pytest
from conftest import SESSION_CC
from starlette.testclient import TestClient

from kioku.config import Settings
from kioku.server import create_app
from kioku.store import connect


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(home=tmp_path / "home")
    app = create_app(settings)
    return TestClient(app), settings, (settings.token_path).read_text().strip()


def _post(client, token, body, path, host="host-a", gz=True, **headers):
    h = {"Authorization": f"Bearer {token}", "X-Kioku-Host": host, "X-Kioku-Path": quote(path), **headers}
    if gz:
        body = gzip.compress(body)
        h["Content-Encoding"] = "gzip"
    return client.post("/v1/claude-code/transcripts", content=body, headers=h)


def test_upload_ingests_and_is_idempotent(client, cc_file: Path):
    c, settings, token = client
    data = cc_file.read_bytes()
    remote = f"/Users/someone/.claude/projects/{cc_file.parent.name}/日本語/{cc_file.name}"
    r = _post(c, token, data, remote)
    assert r.status_code == 200 and r.json()["turns_added"] == 5
    assert _post(c, token, data, remote).json()["unchanged"] == 1
    con = connect(settings.db_path)
    s = con.execute("SELECT host FROM session WHERE id = ?", (SESSION_CC,)).fetchone()
    assert s["host"] == "host-a"
    assert settings.token_path.stat().st_mode & 0o077 == 0


def test_upload_from_cowork_goes_to_one_fixed_project(client, cc_file: Path):
    # Claude.app の Cowork のログ。cwd も親ディレクトリ名も会話ごとに変わるが、プロジェクトは 1 つにまとめる
    c, settings, token = client
    remote = ("/Users/someone/Library/Application Support/Claude/local-agent-mode-sessions/a/b/local_c/"
              f".claude/projects/-sessions-nifty-happy-cerf/{cc_file.name}")
    r = _post(c, token, cc_file.read_bytes(), remote)
    assert r.status_code == 200 and r.json()["turns_added"] == 5
    con = connect(settings.db_path)
    s = con.execute("SELECT project, source FROM session WHERE id = ?", (SESSION_CC,)).fetchone()
    assert (s["project"], s["source"]) == ("claude-app/cowork", "claude_code")


def test_upload_rejects_bad_requests(client, cc_file: Path):
    c, _, token = client
    data = cc_file.read_bytes()
    assert _post(c, "wrong", data, "/x/a.jsonl").status_code == 401
    assert _post(c, token, data, "relative/a.jsonl").status_code == 400
    assert _post(c, token, data, "/x/a.txt").status_code == 400
    assert _post(c, token, data, "/x/a.jsonl", host="").status_code == 400
    assert _post(c, token, b"not gzip", "/x/a.jsonl", gz=False, **{"Content-Encoding": "gzip"}).status_code == 400
    assert c.get("/health").json() == {"ok": True}


def test_status_lists_hosts_with_last_received(client, cc_file: Path):
    from conftest import SESSION_CC

    c, settings, token = client
    other_id = "44444444-4444-4444-4444-444444444444"
    data = cc_file.read_bytes()
    assert _post(c, token, data, f"/Users/x/.claude/projects/p/{SESSION_CC}.jsonl", host="host-a").status_code == 200
    assert _post(c, token, data.replace(SESSION_CC.encode(), other_id.encode()),
                 f"/Users/x/.claude/projects/p/{other_id}.jsonl", host="host-b").status_code == 200
    from kioku import tools

    hosts = {h["host"]: h for h in tools.status(settings)["hosts"]}
    assert set(hosts) == {"host-a", "host-b"}
    assert hosts["host-a"]["sessions"] == 1 and hosts["host-a"]["last_received"] and hosts["host-a"]["latest_session"]


def test_related_search_returns_sessions_and_does_not_log_the_query(client, cc_file: Path):
    from kioku import tokens, usage

    c, settings, token = client
    _post(c, token, cc_file.read_bytes(), f"/Users/someone/.claude/projects/{cc_file.parent.name}/{cc_file.name}")
    tokens.create(settings.tokens_dir, "hibi", ["read"], settings.home / "hibi-token")
    tokens.create(settings.tokens_dir, "fixer", ["correct"], settings.home / "fixer-token")
    read = {"Authorization": f"Bearer {(settings.home / 'hibi-token').read_text().strip()}"}
    r = c.get("/v1/search", params={"q": "認証基盤"}, headers=read)
    assert r.status_code == 200
    [s] = r.json()["sessions"]
    assert s["session_id"] == SESSION_CC and s["title"] == "認証基盤の設計" and "認証基盤" in s["snippet"]
    assert c.get("/v1/search", params={"q": "存在しない語"}, headers=read).json() == {"sessions": []}
    # ツールの結果だけに当たる会話は返さない
    assert c.get("/v1/search", params={"q": "README"}, headers=read).json() == {"sessions": []}
    # 権限と入力の検査
    assert c.get("/v1/search", params={"q": "認証基盤"}).status_code == 401
    fixer = {"Authorization": f"Bearer {(settings.home / 'fixer-token').read_text().strip()}"}
    assert c.get("/v1/search", params={"q": "認証基盤"}, headers=fixer).status_code == 401
    for params in ({"q": ""}, {"q": "x" * 201}, {"q": "認証", "limit": "0"}, {"q": "認証", "limit": "11"}, {"q": "認証", "limit": "a"}):
        assert c.get("/v1/search", params=params, headers=read).status_code == 400
    # 日ごとのまとめと同じ除外（bot の巡回など）に当たる会話は返さない
    settings.daily_exclude_path.write_text("*\n", encoding="utf-8")
    assert c.get("/v1/search", params={"q": "認証基盤"}, headers=read).json() == {"sessions": []}
    # 使われ方の記録には問いも結果のセッションも残さない
    rows = [x for x in usage.load(settings) if x["tool"] == "search_api"]
    assert rows and all(x["args"] == {} and "result_ids" not in x for x in rows)
    assert "認証基盤" not in usage.usage_path(settings).read_text(encoding="utf-8")
