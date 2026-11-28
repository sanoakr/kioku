import gzip
import io
import json
import zipfile
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import kioku
from kioku.archive import Archive
from kioku.config import Settings
from kioku.ingest import ExportError, ingest_claude_ai_export_zip
from kioku.server import create_app
from kioku.store import connect

OWN = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER = "bbbbbbbb-0000-4000-8000-000000000002"
EMAIL = "me@example.org"
SECRET = "他のメンバーの秘密の相談"


def _conv(uuid: str, account: str | None, text: str) -> dict:
    return {"uuid": uuid, "name": f"題 {uuid}", "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z",
            "account": {"uuid": account} if account else None,
            "chat_messages": [{"uuid": f"m-{uuid}", "sender": "human", "text": "", "created_at": "2026-11-01T00:00:01Z",
                               "attachments": [], "content": [{"type": "text", "text": text}]}]}


def make_zip(conversations: list[dict] | None = None, users: list[dict] | None = None, names=("conversations.json", "users.json")) -> bytes:
    conversations = conversations if conversations is not None else [
        _conv("mine-1", OWN, "自分の相談その一"), _conv("mine-2", OWN, "自分の相談その二"),
        _conv("theirs-1", OTHER, SECRET), _conv("theirs-2", OTHER, SECRET + "その二"), _conv("nobody", None, "持ち主が分からない")]
    users = users if users is not None else [{"uuid": OWN, "email_address": EMAIL, "full_name": "me"},
                                              {"uuid": OTHER, "email_address": "other@example.org", "full_name": "x"}]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.writestr(f"export/{n}", json.dumps(conversations if n == "conversations.json" else users, ensure_ascii=False))
        z.writestr("export/projects.json", "[]")
    return buf.getvalue()


def _blob_text(archive: Archive) -> str:
    return b"".join(gzip.decompress(p.read_bytes()) for p in archive.root.rglob("*.gz")).decode()


def test_only_own_conversations_are_ingested_and_never_stored(kioku):
    con, archive = kioku
    out = ingest_claude_ai_export_zip(con, archive, make_zip(), EMAIL)  # メールアドレスは zip の users.json から引く
    assert (out["conversations_in_export"], out["own"], out["skipped_other_account"]) == (5, 2, 3) and out["sessions_added"] == 2
    assert [r[0] for r in con.execute("SELECT id FROM session ORDER BY id")] == ["mine-1", "mine-2"]
    # 他人の会話は、索引にも、保管庫の元データにも、台帳にも入っていない
    assert SECRET not in _blob_text(archive) and "持ち主が分からない" not in _blob_text(archive)
    assert "theirs" not in archive.ledger.read_text() and "nobody" not in archive.ledger.read_text()
    assert not any(SECRET in r[0] for r in con.execute("SELECT text FROM turn"))
    # zip 自体も保存されない（保管庫に zip は無い）
    assert not list(archive.root.rglob("*.zip"))
    again = ingest_claude_ai_export_zip(con, archive, make_zip(), EMAIL)
    assert again["sessions_added"] == 0 and again["unchanged"] == 2  # 何度流しても同じ


def test_accepts_uuid_and_zip_files_and_warns_when_nothing_matches(kioku, tmp_path: Path):
    con, archive = kioku
    f = tmp_path / "export.zip"
    f.write_bytes(make_zip())
    assert ingest_claude_ai_export_zip(con, archive, f, OWN)["own"] == 2
    only_others = make_zip([_conv("theirs-1", OTHER, SECRET)])
    out = ingest_claude_ai_export_zip(con, archive, only_others, OWN)
    assert out["own"] == 0 and "warning" in out and SECRET not in _blob_text(archive)


@pytest.mark.parametrize("data, match", [
    (b"not a zip", "zip として"),
    (make_zip(names=("users.json",)), "conversations.json もプロジェクトもメモリも"),
    (make_zip(users=[{"uuid": OTHER, "email_address": "other@example.org"}]), "users.json に見つからない"),
])
def test_bad_exports_are_rejected_without_ingesting(kioku, data, match):
    con, archive = kioku
    with pytest.raises(ExportError, match=match):
        ingest_claude_ai_export_zip(con, archive, data, EMAIL)
    assert con.execute("SELECT count(*) FROM session").fetchone()[0] == 0 and not list(archive.root.rglob("*.gz"))


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(home=tmp_path / "home")
    app = create_app(settings)
    return TestClient(app), settings, settings.token_path.read_text().strip()


def _post(c, token, body, **headers):
    h = {"Content-Type": "application/zip", **({"Authorization": f"Bearer {token}"} if token else {}), **headers}
    return c.post("/v1/claude-ai/export", content=body, headers=h)


def test_endpoint_requires_token_and_a_configured_account(client):
    c, settings, token = client
    assert _post(c, None, make_zip()).status_code == 401 and _post(c, "wrong", make_zip()).status_code == 401
    r = _post(c, token, make_zip())
    assert r.status_code == 503 and r.json()["error"] == "account-not-configured"  # 誰の会話か分からないので受け付けない
    assert not list(settings.archive_dir.rglob("*.gz"))


def test_endpoint_ingests_only_the_configured_account(client):
    c, settings, token = client
    settings.account_path.write_text(EMAIL + "\n")
    r = _post(c, token, make_zip())
    assert r.status_code == 200
    assert (r.json()["own"], r.json()["skipped_other_account"], r.json()["sessions_added"]) == (2, 3, 2)
    assert SECRET not in _blob_text(Archive(settings.archive_dir)) and SECRET not in r.text
    assert _post(c, token, b"junk").status_code == 400
    assert _post(c, token, make_zip(names=("users.json",))).json()["error"] == "bad-export"
    from kioku import tools

    assert tools.status(settings)["last_claude_ai_export"]
    con = connect(settings.db_path)
    assert [r[0] for r in con.execute("SELECT id FROM session ORDER BY id")] == ["mine-1", "mine-2"]


def test_cli_zip_source(tmp_path: Path, monkeypatch, capsys):
    f = tmp_path / "export.zip"
    f.write_bytes(make_zip())
    monkeypatch.setenv("KIOKU_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KIOKU_CLAUDE_ACCOUNT", raising=False)
    with pytest.raises(SystemExit, match="アカウント"):
        kioku.main(["ingest", "claude-ai-zip", str(f)])
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / "account").write_text(EMAIL)
    assert kioku.main(["ingest", "claude-ai-zip", str(f)]) == 0
    assert json.loads(capsys.readouterr().out)["own"] == 2


PROJECT_SECRET = "他のメンバーのプロジェクトの資料"


def _project(uuid: str, creator: str | None, doc: str) -> dict:
    return {"uuid": uuid, "name": f"案件 {uuid}", "description": "説明", "prompt_template": "", "is_private": True,
            "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-02T00:00:00Z",
            "creator": {"uuid": creator, "full_name": "x"} if creator else {},
            "docs": [{"uuid": f"d-{uuid}", "filename": "memo.md", "content": doc, "created_at": "2026-11-01T00:00:00Z"}]}


def _zip_with_projects(projects: list[dict]) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(make_zip()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in src.namelist():
            if not n.endswith("projects.json"):
                z.writestr(n, src.read(n))
        for p in projects:
            z.writestr(f"export/projects/{p['uuid']}.json", json.dumps(p, ensure_ascii=False))
    return buf.getvalue()


def test_only_own_projects_are_ingested_and_never_stored(kioku):
    con, archive = kioku
    data = _zip_with_projects([_project("p-mine", OWN, "自分の知識ドキュメント"), _project("p-theirs", OTHER, PROJECT_SECRET),
                               _project("p-nobody", None, "作成者が不明")])
    out = ingest_claude_ai_export_zip(con, archive, data, EMAIL)
    assert (out["projects_in_export"], out["projects_own"], out["project_sessions_added"]) == (3, 1, 1)
    row = con.execute("SELECT id, source, title FROM session WHERE id LIKE 'claude-project-%'").fetchall()
    assert [tuple(r) for r in row] == [("claude-project-p-mine", "claude_ai", "案件 p-mine")]
    assert PROJECT_SECRET not in _blob_text(archive) and "作成者が不明" not in _blob_text(archive)
    assert "p-theirs" not in archive.ledger.read_text() and "p-nobody" not in archive.ledger.read_text()
    assert con.execute("SELECT count(*) FROM turn WHERE text LIKE '%自分の知識ドキュメント%'").fetchone()[0] == 1
    again = ingest_claude_ai_export_zip(con, archive, data, EMAIL)
    assert again["project_sessions_added"] == 0 and again["project_turns_added"] == 0


def test_updated_project_keeps_both_versions_and_rebuild_matches(kioku, tmp_path: Path):
    from kioku.rebuild import rebuild

    con, archive = kioku
    ingest_claude_ai_export_zip(con, archive, _zip_with_projects([_project("p-mine", OWN, "初版の本文")]), EMAIL)
    ingest_claude_ai_export_zip(con, archive, _zip_with_projects([_project("p-mine", OWN, "改訂版の本文")]), EMAIL)
    assert "初版の本文" in _blob_text(archive) and "改訂版の本文" in _blob_text(archive)  # 古い版も残る
    target = connect(tmp_path / "rebuilt.db")
    rebuild(archive, target)
    q = "SELECT session_id, seq, text FROM turn ORDER BY session_id, seq"
    assert [tuple(r) for r in target.execute(q)] == [tuple(r) for r in con.execute(q)]


def test_projects_only_zip_is_accepted_with_a_uuid_account(kioku):
    # 会話とプロジェクトが別の zip に分かれて届く（conversations.json も users.json も無い）。account は uuid で渡す
    con, archive = kioku
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for p in (_project("p-mine", OWN, "自分の知識ドキュメント"), _project("p-theirs", OTHER, PROJECT_SECRET)):
            z.writestr(f"projects/{p['uuid']}.json", json.dumps(p, ensure_ascii=False))
    out = ingest_claude_ai_export_zip(con, archive, buf.getvalue(), OWN)
    assert (out["conversations_in_export"], out["projects_in_export"], out["projects_own"]) == (0, 2, 1)
    assert "warning" not in out and PROJECT_SECRET not in _blob_text(archive)
    assert con.execute("SELECT id FROM session").fetchall()[0][0] == "claude-project-p-mine"


MEMORY_SECRET = "他のメンバーのメモリの中身"


def _memory(account: str, summary: str) -> dict:
    return {"account_uuid": account, "conversations_memory": summary, "project_memories": {"p-1": "案件のメモ"},
            "memory_files": [{"path": "/memory/a.md", "content": "ファイルの本文", "updated_at": "2026-11-01T00:00:00Z"}]}


def _memories_zip(mems: dict[str, dict]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, m in mems.items():
            z.writestr(f"memories/{name}.json", json.dumps(m, ensure_ascii=False))
    return buf.getvalue()


def test_only_own_memory_is_ingested_and_others_are_never_stored(kioku):
    con, archive = kioku
    data = _memories_zip({OWN: _memory(OWN, "自分のメモリの要約"), OTHER: _memory(OTHER, MEMORY_SECRET),
                          "forged": _memory(OTHER, MEMORY_SECRET)})
    out = ingest_claude_ai_export_zip(con, archive, data, OWN)
    assert (out["memories_in_export"], out["memories_own"], out["memory_sessions_added"], out["memory_turns_added"]) == (3, 1, 1, 3)
    assert "warning" not in out and MEMORY_SECRET not in _blob_text(archive)
    assert [tuple(r) for r in con.execute("SELECT id, project FROM session")] == [(f"claude-memory-{OWN}", "claude.ai/memory")]
    assert con.execute("SELECT count(*) FROM turn WHERE text LIKE '%自分のメモリの要約%'").fetchone()[0] == 1
    again = ingest_claude_ai_export_zip(con, archive, data, OWN)
    assert again["memory_sessions_added"] == 0 and again["memory_turns_added"] == 0


def test_memory_file_must_match_its_account_uuid(kioku):
    # ファイル名は自分でも、中身の account_uuid が違うものは取り込まない
    con, archive = kioku
    out = ingest_claude_ai_export_zip(con, archive, _memories_zip({OWN: _memory(OTHER, MEMORY_SECRET)}), OWN)
    assert out["memories_own"] == 0 and MEMORY_SECRET not in _blob_text(archive)


def test_updated_memory_keeps_both_versions_and_rebuild_matches(kioku, tmp_path: Path):
    from kioku.rebuild import rebuild

    con, archive = kioku
    ingest_claude_ai_export_zip(con, archive, _memories_zip({OWN: _memory(OWN, "初版のメモリ")}), OWN)
    ingest_claude_ai_export_zip(con, archive, _memories_zip({OWN: _memory(OWN, "改訂版のメモリ")}), OWN)
    assert "初版のメモリ" in _blob_text(archive) and "改訂版のメモリ" in _blob_text(archive)
    target = connect(tmp_path / "rebuilt.db")
    rebuild(archive, target)
    q = "SELECT session_id, seq, text FROM turn ORDER BY session_id, seq"
    assert [tuple(r) for r in target.execute(q)] == [tuple(r) for r in con.execute(q)]
