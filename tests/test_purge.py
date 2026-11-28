import gzip
import json
from pathlib import Path

import pytest
from test_semantic import FakeEmbedder

from kioku import embed, purge
from kioku.ingest import Stats, ingest_claude_ai_conversation
from kioku.rebuild import rebuild
from kioku.search import search
from kioku.store import connect

OWN = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER = "bbbbbbbb-0000-4000-8000-000000000002"
SECRET = "他人の秘密の相談"


def _conv(uuid: str, account: str, text: str, updated="2026-10-01T00:00:00Z") -> dict:
    return {"uuid": uuid, "name": f"題 {uuid}", "created_at": updated, "updated_at": updated, "account": {"uuid": account},
            "chat_messages": [{"uuid": f"m-{uuid}", "sender": "human", "text": "", "created_at": updated, "attachments": [],
                               "content": [{"type": "text", "text": text}]}]}


@pytest.fixture()
def contaminated(kioku):
    """他人の会話が、取り込みの不備で保管庫と索引に入ってしまった状態（取り込みの絞り込みを通さずに作る）。"""
    con, archive = kioku
    stats = Stats()
    for conv in (_conv("mine-1", OWN, "自分の相談"), _conv("mine-2", OWN, "自分の別の相談"),
                 _conv("theirs-1", OTHER, SECRET), _conv("theirs-2", OTHER, SECRET + "その二"),
                 _conv("theirs-2", OTHER, SECRET + "その二（更新版）", "2026-10-02T00:00:00Z")):
        ingest_claude_ai_conversation(con, archive, conv, stats)
    embed.embed_pending(con, FakeEmbedder())
    con.commit()
    return con, archive


def _all_blob_text(archive) -> str:
    return b"".join(gzip.decompress(p.read_bytes()) for p in archive.root.rglob("*.gz")).decode()


def test_plan_counts_without_changing_anything(contaminated):
    con, archive = contaminated
    before = (archive.ledger.read_bytes(), con.execute("SELECT count(*) FROM turn").fetchone()[0])
    p = purge.plan(archive, con, OWN)
    assert p.conversations == {"theirs-1", "theirs-2"} and len(p.entries) == 3 and p.kept == 2  # 版は 3 つ
    assert p.db["sessions"] == 2 and p.db["turns"] == 3 and p.db["embedded_windows"] >= 2 and p.bytes > 0
    assert (archive.ledger.read_bytes(), con.execute("SELECT count(*) FROM turn").fetchone()[0]) == before
    assert SECRET in _all_blob_text(archive)  # dry-run では消えていない


def test_apply_removes_only_the_other_accounts_and_leaves_an_audit_record(contaminated):
    con, archive = contaminated
    p = purge.plan(archive, con, OWN)
    record = purge.apply(archive, con, p, "テスト")
    # 他人の会話は、索引・意味検索・元データ・台帳のどこにも残らない
    assert [r[0] for r in con.execute("SELECT id FROM session ORDER BY id")] == ["mine-1", "mine-2"]
    assert con.execute("SELECT count(*) FROM chunk WHERE session_id LIKE 'theirs%'").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM chunk_vec").fetchone()[0] == con.execute("SELECT count(*) FROM chunk").fetchone()[0]
    assert search(con, "他人の秘密") == []
    assert SECRET not in _all_blob_text(archive) and "theirs" not in archive.ledger.read_text()
    assert con.execute("SELECT count(*) FROM ingested WHERE uri LIKE 'claude_ai:theirs%'").fetchone()[0] == 0
    # 自分の会話は無傷
    assert {h.session_id for h in search(con, "自分の相談")} == {"mine-1", "mine-2"}
    assert "自分の相談" in _all_blob_text(archive)
    # 記録には件数だけで、会話の内容は入らない
    log = (archive.root / purge.PURGE_LOG).read_text()
    assert record["conversations"] == 2 and record["blobs_removed"] == 3 and SECRET not in log and "theirs" not in log


def test_rebuild_after_purge_matches_the_live_index(contaminated, tmp_path: Path):
    con, archive = contaminated
    purge.apply(archive, con, purge.plan(archive, con, OWN), "テスト")
    target = connect(tmp_path / "rebuilt.db")
    rebuild(archive, target)
    q = "SELECT session_id, seq, role, text, key FROM turn ORDER BY session_id, seq"
    assert [tuple(r) for r in target.execute(q)] == [tuple(r) for r in con.execute(q)]


def test_cli_dry_run_by_default_and_refuses_while_the_server_runs(contaminated, tmp_path: Path, monkeypatch, capsys):
    import kioku

    con, archive = contaminated
    monkeypatch.setenv("KIOKU_HOME", str(archive.root.parent))
    assert kioku.main(["purge", "--keep-account", OWN]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["applied"] is False and out["remove"]["conversations"] == 2 and out["keep_ledger_rows"] == 2
    assert SECRET in _all_blob_text(archive)
    monkeypatch.setattr(purge, "server_is_running", lambda port: True)
    with pytest.raises(SystemExit, match="サーバー"):
        kioku.main(["purge", "--keep-account", OWN, "--apply"])
    assert SECRET in _all_blob_text(archive)  # 拒否されたので何も消えていない
    with pytest.raises(SystemExit, match="uuid"):
        kioku.main(["purge", "--keep-account", "someone@example.org"])
    monkeypatch.setattr(purge, "server_is_running", lambda port: False)
    assert kioku.main(["purge", "--keep-account", OWN, "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["applied"]["blobs_removed"] == 3
    assert SECRET not in _all_blob_text(archive)
