import re
import json
from pathlib import Path

import pytest
from conftest import FAKE_TOKEN, SESSION_CC, SESSION_EXPORT, SESSION_HOOK
from starlette.testclient import TestClient
from test_claude_export import EMAIL, OTHER, SECRET, make_zip

from kioku.archive import Archive
from kioku.config import Settings
from kioku.ingest import ingest_claude_code, ingest_kg, ingest_mempalace
from kioku.server import create_app
from kioku.store import connect

USER = "me@example.org"


@pytest.fixture()
def settings(tmp_path: Path, cc_file: Path, ui_db: Path, entity_dict: Path, monkeypatch) -> Settings:
    monkeypatch.setenv("KIOKU_UI_USERS", USER)
    s = Settings(home=tmp_path / "home", ollama_url="http://127.0.0.1:9", log_dir=tmp_path / "logs")  # Ollama に届かない URL（実環境に依存させない）
    con = connect(s.db_path)
    archive = Archive(s.archive_dir)
    ingest_claude_code(con, archive, [cc_file])
    ingest_mempalace(con, archive, ui_db)
    ingest_kg(con, archive, ui_db, [entity_dict])
    con.execute("INSERT INTO turn(session_id, seq, role, text, source, key) VALUES (?,?,?,?,?,?)",
                (SESSION_HOOK, 99, "user", f"鍵は {FAKE_TOKEN} です", "mempalace", "k-secret"))
    con.execute("INSERT INTO turn_fts(rowid, body) SELECT id, '鍵 FAKE' FROM turn WHERE key = 'k-secret'")
    con.commit()
    con.close()
    return s


@pytest.fixture()
def client(settings):
    with TestClient(create_app(settings), follow_redirects=False) as c:
        token = settings.token_path.read_text().strip()
        r = c.post("/ui/login", content=f"token={token}", headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert r.status_code == 303
        yield c


# ---- 認証


def test_unauthenticated_requests_are_redirected_or_rejected(settings):
    with TestClient(create_app(settings), follow_redirects=False) as c:
        r = c.get("/ui/sessions")
        assert r.status_code == 303 and r.headers["location"] == "/ui/login?next=/ui/sessions"
        assert c.get("/ui/api/graph/kg/mempalace").status_code == 401
        assert c.get("/ui/static/style.css").status_code == 200  # 認証前の画面でも使う静的ファイル
        icon = c.get("/ui/static/favicon.svg")  # ログイン画面のタブにも出す
        assert icon.status_code == 200 and "svg" in icon.headers["content-type"]
        assert 'rel="icon"' in c.get("/ui/login").text and "/ui/static/favicon.svg" in c.get("/ui/login").text
        assert c.get("/", follow_redirects=False).headers["location"] == "/ui/"  # portal-links が無ければ kioku の UI へ


def test_portal_lists_links_from_the_file(settings):
    settings.portal_links_path.parent.mkdir(parents=True, exist_ok=True)
    settings.portal_links_path.write_text("# コメント\nkioku /ui/ 会話の記憶\nhibi /hibi/ タスクと予定\nbad javascript:alert(1)\n<x> http://evil\n")
    with TestClient(create_app(settings), follow_redirects=False) as c:
        r = c.get("/")
        assert r.status_code == 200
        assert 'href="/ui/"' in r.text and 'href="/hibi/"' in r.text and "タスクと予定" in r.text
        assert "javascript:" not in r.text and "evil" not in r.text
        assert 'rel="icon" type="image/svg+xml" href="/ui/static/favicon.svg"' in r.text  # 入口のページのタブにも出す


def test_login_with_token_sets_a_strict_httponly_cookie(settings):
    with TestClient(create_app(settings), follow_redirects=False) as c:
        wrong = c.post("/ui/login", content="token=wrong", headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert wrong.status_code == 401 and "kioku_ui" not in wrong.headers.get("set-cookie", "")
        token = settings.token_path.read_text().strip()
        r = c.post("/ui/login?next=//evil.example/x", content=f"token={token}", headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert r.status_code == 303 and r.headers["location"] == "/ui/"  # 外部へは飛ばさない
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and token not in r.headers["set-cookie"]  # トークンそのものは入れない
        page = c.get("/ui/")
        assert page.status_code == 200
        assert 'href="https://github.com/sanoakr/kioku/blob/main/README.ja.md"' in page.text and 'rel="noopener"' in page.text
        assert 'href="/hibi/"' in page.text  # 同じホストの hibi へ
        assert c.get("/ui/logout").status_code == 303
        assert c.get("/ui/").status_code == 303


def test_tailscale_identity_header_works_only_for_allowed_users(settings):
    with TestClient(create_app(settings), follow_redirects=False) as c:
        assert c.get("/ui/", headers={"Tailscale-User-Login": USER}).status_code == 200
        assert c.get("/ui/", headers={"Tailscale-User-Login": USER.upper()}).status_code == 200
        assert c.get("/ui/", headers={"Tailscale-User-Login": "intruder@example.org"}).status_code == 303
        assert c.get("/ui/").status_code == 303


def test_state_changing_requests_need_csrf_protection(client):
    body = make_zip()
    assert client.post("/ui/import/claude-ai", content=body).status_code == 403  # 目印のヘッダが無い
    h = {"X-Kioku-UI": "1", "Origin": "https://evil.example", "Host": "homesrv.example"}
    assert client.post("/ui/import/claude-ai", content=body, headers=h).status_code == 403  # 別のオリジン
    h = {"X-Kioku-UI": "1", "Origin": "http://testserver", "Host": "testserver"}
    assert client.post("/ui/import/claude-ai", content=body, headers=h).status_code == 503  # 通る（アカウント未設定で 503）


# ---- 画面


def test_home_is_a_workbench_and_hosts_moved_to_health(client):
    r = client.get("/ui/")
    assert r.status_code == 200 and "最近の会話の要約" in r.text and "未解決" in r.text and "最近の決定" in r.text
    assert "最近のセッション" in r.text and 'name="q"' in r.text
    assert "会話ログを送ってきたマシン" in client.get("/ui/health").text


def test_sessions_list_filters_and_session_page(client):
    r = client.get("/ui/sessions")
    assert r.status_code == 200 and SESSION_CC in r.text
    only = client.get("/ui/sessions", params={"source": "claude_code"})
    assert SESSION_CC in only.text and SESSION_HOOK not in only.text
    assert client.get("/ui/sessions", params={"project": "no-such"}).text.count("/ui/sessions/") == 0 or "該当するセッションがありません" in client.get("/ui/sessions", params={"project": "no-such"}).text
    page = client.get(f"/ui/sessions/{SESSION_CC}", params={"q": "認証"})
    assert page.status_code == 200 and "認証基盤の設計" in page.text and "<mark>認証</mark>" in page.text
    assert "ツール呼び出し" in page.text and "<details" in page.text  # ツールの入出力は折りたたむ
    assert client.get("/ui/sessions/none").status_code == 404


def test_secrets_are_masked_everywhere(client):
    page = client.get(f"/ui/sessions/{SESSION_HOOK}")
    assert FAKE_TOKEN not in page.text and "sk-ant-••••••" in page.text
    assert FAKE_TOKEN not in client.get("/ui/search", params={"q": "FAKE", "mode": "lex"}).text


def test_search_modes_and_htmx_fragment(client):
    r = client.get("/ui/search", params={"q": "禁止", "mode": "lex"})
    assert r.status_code == 200 and SESSION_HOOK in r.text and "<mark>禁止</mark>" in r.text
    frag = client.get("/ui/search", params={"q": "禁止", "mode": "lex"}, headers={"HX-Request": "true"})
    assert "<!doctype" not in frag.text.lower() and SESSION_HOOK in frag.text
    # 意味検索に届かないときは、語彙検索で返し、そのことを伝える
    sem = client.get("/ui/search", params={"q": "禁止", "mode": "sem"})
    assert sem.status_code == 200 and "語彙検索だけで返しました" in sem.text and SESSION_HOOK in sem.text
    assert "見つかりませんでした" in client.get("/ui/search", params={"q": "存在しない言葉", "mode": "lex"}).text


def test_hybrid_search_runs_in_worker_thread(client):
    # hybrid は語彙検索を先に走らせる。ワーカースレッドで接続を使い回すと sqlite3.ProgrammingError になる
    r = client.get("/ui/search", params={"q": "禁止", "mode": "hybrid"})
    assert r.status_code == 200 and SESSION_HOOK in r.text


def test_kg_is_not_shown_in_the_ui(client):
    """mempalace から移した KG は移行の記録として保管庫に残すだけで、画面には出さない（design §5.4）。"""
    assert client.get("/ui/kg").status_code == 404
    assert client.get("/ui/api/graph/kg/mempalace").status_code == 404
    for path in ("/ui/", f"/ui/sessions/{SESSION_HOOK}", "/ui/health"):  # 全体の画面は test_overview_page_... で確かめる
        assert "KG" not in client.get(path).text, path

def test_health_page(client, settings, monkeypatch):
    from kioku import jobs

    # launchd に問い合わせず、バックアップだけ失敗したことにする
    monkeypatch.setattr(jobs, "launchctl_last_exit", lambda label: 2 if label == "org.kioku.backup" else 0)
    settings.log_dir.mkdir()
    (settings.log_dir / "backup.err.log").write_text("warning: ミラーに失敗\n")
    (settings.log_dir / "embed.out.log").write_text("{}\n")
    r = client.get("/ui/health")
    assert r.status_code == 200 and "保管庫" in r.text and "意味検索の窓" in r.text
    assert "定期ジョブ" in r.text and "ミラーに失敗" in r.text and "記録なし" in r.text


# ---- 取り込み（アップロード）


def _upload(client, body, name="export.zip"):
    from urllib.parse import quote

    h = {"X-Kioku-UI": "1", "Origin": "http://testserver", "Host": "testserver", "X-Filename": quote(name), "Content-Type": "application/zip"}
    return client.post("/ui/import/claude-ai", content=body, headers=h)


def test_import_page_warns_when_the_account_is_not_configured(client):
    r = client.get("/ui/import")
    assert r.status_code == 200 and "設定されていません" in r.text
    assert _upload(client, make_zip()).status_code == 503


def test_import_keeps_only_the_configured_account_and_logs_counts_only(client, settings):
    settings.account_path.write_text(EMAIL + "\n")
    page = client.get("/ui/import")
    assert "設定されていません" not in page.text and "me…@example.org" in page.text and EMAIL not in page.text  # 表示は伏せる
    r = _upload(client, make_zip(), name="日本語 export.zip")
    assert r.status_code == 200 and (r.json()["own"], r.json()["skipped_other_account"]) == (2, 3)
    assert SECRET not in r.text
    con = connect(settings.db_path)
    ids = {x[0] for x in con.execute("SELECT id FROM session")}
    assert {"mine-1", "mine-2"} <= ids and "theirs-1" not in ids
    blobs = b"".join(__import__("gzip").decompress(p.read_bytes()) for p in settings.archive_dir.rglob("*.gz")).decode()
    assert SECRET not in blobs
    log = (settings.archive_dir / "claude-ai-imports.jsonl").read_text()
    assert SECRET not in log and "theirs" not in log and json.loads(log.splitlines()[-1])["own"] == 2
    after = client.get("/ui/import").text
    assert "日本語 export.zip" in after and "捨てた他人の会話" in after
    assert _upload(client, b"junk").status_code == 400
    assert "最後の取り込み" in client.get("/ui/health").text


def test_import_log_counts_projects_and_memories(client, settings):
    import io
    import zipfile

    from test_claude_export import OWN, _memory, _project

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"memories/{OWN}.json", json.dumps(_memory(OWN, "要約"), ensure_ascii=False))
        z.writestr("projects/p1.json", json.dumps(_project("p1", OWN, "資料"), ensure_ascii=False))
    settings.account_path.write_text(OWN)
    r = _upload(client, buf.getvalue(), name="mix.zip")
    assert r.status_code == 200 and (r.json()["memories_own"], r.json()["projects_own"]) == (1, 1)
    last = json.loads((settings.archive_dir / "claude-ai-imports.jsonl").read_text().splitlines()[-1])
    assert (last["memories_own"], last["memory_sessions_added"], last["projects_own"], last["project_sessions_added"]) == (1, 1, 1, 1)
    page = client.get("/ui/import").text
    assert "mix.zip" in page and "2 セッション / 5 発話" in page


# ---- 対象（§5.6・段階 R2）


def test_topic_list_and_page_show_the_timeline(settings, client):
    import json as _json

    from kioku import episodes, topics

    con = connect(settings.db_path)
    episodes.ensure_schema(con)
    con.execute("INSERT INTO episode VALUES (?, 'g', 'k', 'kioku の要約', '要約を作った', ?, '2026-11-20T10:00:00',"
                " '2026-11-20T11:00:00', 1, 1, 'now')", (SESSION_CC, _json.dumps({"done": [], "decisions": [], "learned": [], "open": ["評価する"]})))
    cache = episodes.StepCache(settings.derived_dir / topics.CACHE_FILE)

    class LLM:
        model = "m"

        def chat_json(self, system, user, schema):
            return {"topics": [{"name": "kioku", "kind": "project"}, {"name": "qwen3.8:27b", "kind": "software"}]}

    topics.run(con, LLM(), None, cache)
    from kioku import claims

    claims.ensure_schema(con)
    con.execute("INSERT INTO claim(session_id, origin, type, text, quote, turn_id, seq, speaker, observed_at, names, generator)"
                " VALUES (?, 'extracted', 'event', '要約を全件に付けた。', '付けた', NULL, 0, 'user', '2026-11-20T10:00:00', '[\"kioku\"]', 'g')",
                (SESSION_CC,))
    con.execute("INSERT INTO claim(session_id, origin, type, text, quote, turn_id, seq, speaker, observed_at, names, generator, valid_to, closed_as)"
                " VALUES (?, 'extracted', 'state', '要約は qwen3.8 で作る。', 'q', NULL, 0, 'user', '2026-11-19T10:00:00', '[\"kioku\"]', 'g',"
                " '2026-11-20T10:00:00', 'update')", (SESSION_CC,))
    claims.relink(con)
    con.close()
    page = client.get("/ui/topics").text
    assert "kioku" in page and "プロジェクト" in page and "/ui/topics/qwen3.8%3A27b" in page
    r = client.get("/ui/topics/qwen3.8:27b")
    assert r.status_code == 200 and "kioku の要約" in r.text and "評価する" in r.text and "一緒に出てくる対象" in r.text
    assert client.get("/ui/topics/無い対象").status_code == 404
    session_page = client.get(f"/ui/sessions/{SESSION_CC}").text
    assert "/ui/topics/kioku" in session_page and "要約を全件に付けた。" in session_page and "出来事" in session_page
    topic_page = client.get("/ui/topics/kioku").text
    assert "要約を全件に付けた。" in topic_page and "現在の状態" in topic_page
    assert "履歴（置き換えられた記述 1）" in topic_page and "自動で置き換えた" in topic_page


def test_sessions_list_hides_corrections_and_routine_runs_and_fills_titles(settings, client):
    from kioku.models import Role, Session, Source, Turn
    from kioku.store import ingest_session

    con = connect(settings.db_path)
    turn = [Turn(Role.USER, "巡回", "2026-11-27T08:00:00", "L0"), Turn(Role.ASSISTANT, "はい", "2026-11-27T08:00:01", "L1")]
    clear_only = [Turn(Role.USER, "<command-name>/clear</command-name>", "2026-11-27T09:00:00", "L0")]
    ingest_session(con, Session(id="bot-1", source=Source.CLAUDE_CODE, project="-orca-bots-bot", title=None, turns=turn), "b1")
    ingest_session(con, Session(id="untitled-1", source=Source.CLAUDE_CODE, project="git-kioku", title=None, turns=turn), "b2")
    ingest_session(con, Session(id="empty-1", source=Source.CLAUDE_CODE, project="git-kioku", title=None, turns=clear_only), "b4")
    ingest_session(con, Session(id="fix-1", source=Source.NOTE, project=None, title="訂正（済んだ）: 何か", turns=turn), "b3")
    con.execute("INSERT INTO note(id, kind, created_at) VALUES ('fix-1', 'correction', '2026-11-27T08:00:00')")
    con.execute("INSERT INTO episode VALUES ('untitled-1', 'g', 'k', '要約の題', '一行', '{}', NULL, NULL, NULL, 1, '2026-11-27')")
    con.commit()
    con.close()
    settings.daily_exclude_path.write_text("# 定時巡回\n-orca-bots-*\n", encoding="utf-8")

    page = client.get("/ui/sessions").text
    assert "fix-1" not in page  # 訂正のノートは出さない
    assert "bot-1" not in page  # 自動実行は既定で隠す
    assert 'class="auto-title"' in page and "要約の題" in page  # 題の無い会話は要約の題で補う
    assert "bot-1" in client.get("/ui/sessions", params={"routine": "1"}).text
    assert "bot-1" in client.get("/ui/sessions", params={"project": "-orca-bots-bot"}).text  # プロジェクトを選べば出す
    assert "fix-1" not in client.get("/ui/sessions", params={"routine": "1"}).text
    assert "empty-1" not in page and "empty-1" not in client.get("/ui/sessions", params={"project": "git-kioku"}).text
    assert "empty-1" in client.get("/ui/sessions", params={"routine": "1"}).text  # 中身の無い会話は切り替えで出す
    assert "bot-1" not in client.get("/ui/").text
    assert "要約の題" in client.get("/ui/sessions/untitled-1").text


def test_overview_page_lists_projects_and_serves_the_topic_graph(settings, client):
    from kioku import claims, topics

    con = connect(settings.db_path)
    topics.ensure_schema(con)
    claims.ensure_schema(con)
    con.executemany("INSERT INTO topic(id, name, key, kind, sessions, first_ts, last_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(1, "hibi", "hibi", "project", 3, "2026-11-01", "2026-11-27"), (2, "home-server", "home-server", "machine", 3, "2026-11-01", "2026-11-27"),
                     (3, "once", "once", "project", 1, "2026-11-01", "2026-11-01")])
    for i in range(3):
        con.execute("INSERT INTO episode(session_id, generator, input_key, title, one_line, sections, first_ts, last_ts, parts, created_at)"
                    " VALUES (?, 'g', 'k', 't', 'o', '{}', '2026-11-27', '2026-11-27', 1, '2026-11-27')", (f"s{i}",))
        con.executemany("INSERT INTO episode_topic VALUES (?, ?)", [(f"s{i}", 1), (f"s{i}", 2)])
    cur = con.execute("INSERT INTO claim(session_id, origin, type, text, observed_at, names, generator, key)"
                      " VALUES ('s0', 'extracted', 'state', 'hibi は home-server で動く', '2026-11-27', '[]', 'g', 'k1')")
    con.executemany("INSERT INTO claim_topic VALUES (?, ?)", [(cur.lastrowid, 1), (cur.lastrowid, 2)])
    con.commit()
    con.close()
    page = client.get("/ui/overview")
    assert page.status_code == 200 and "/ui/topics/hibi" in page.text and "/ui/topics/once" not in page.text
    assert 'href="/ui/overview"' in page.text and 'href="/ui/kg"' not in page.text  # ナビは全体、KG は画面の中のリンクだけ
    els = client.get("/ui/api/graph/overview").json()["elements"]
    edge = next(e["data"] for e in els if e["data"].get("source"))
    assert edge["count"] == 3 and ["2026-11-27", "hibi は home-server で動く"] in edge["detail"]


def test_static_assets_carry_a_content_hash(client):
    """CSS と JS の URL に中身のハッシュを付け、変えたあとに古いファイルが使われないようにする。"""
    page = client.get("/ui/").text
    assert re.search(r'href="/ui/static/style\.css\?v=[0-9a-f]{10}"', page)
    assert client.get(re.search(r'href="(/ui/static/style\.css\?v=[0-9a-f]+)"', page).group(1)).status_code == 200
