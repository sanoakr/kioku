import json
from pathlib import Path

from conftest import SESSION_CC, SESSION_EXPORT, SESSION_HOOK

from kioku.ingest import ingest_claude_code, ingest_mempalace
from kioku.models import Role
from kioku.search import Filters, search


def _turns(con, session_id):
    return [(r["role"], r["text"]) for r in con.execute(
        "SELECT role, text FROM turn WHERE session_id = ? ORDER BY seq", (session_id,))]


def test_claude_code_turns_and_metadata(kioku, cc_file: Path):
    con, archive = kioku
    stats = ingest_claude_code(con, archive, [cc_file])
    assert stats.turns_added == 5
    s = con.execute("SELECT * FROM session WHERE id = ?", (SESSION_CC,)).fetchone()
    assert (s["project"], s["title"], s["source"]) == ("work-kioku", "認証基盤の設計", "claude_code")
    assert s["started_at"] < s["ended_at"]
    roles = [r for r, _ in _turns(con, SESSION_CC)]
    assert roles == [Role.USER, Role.ASSISTANT, Role.TOOL_CALL, Role.TOOL_RESULT, Role.META]
    # thinking は索引しない（保管庫には残る）
    assert "秘密の思考" not in json.dumps(_turns(con, SESSION_CC), ensure_ascii=False)
    assert "秘密の思考" in archive.get(con.execute("SELECT blob FROM turn LIMIT 1").fetchone()[0]).decode()


def test_project_for_distinguishes_cowork_from_claude_code():
    from kioku.adapters.claude_code import COWORK_PROJECT, project_for
    cowork = Path("/Users/x/Library/Application Support/Claude/local-agent-mode-sessions/a/b/local_c/.claude/projects/-sessions-foo/1.jsonl")
    assert project_for(cowork) == COWORK_PROJECT == "claude-app/cowork"
    assert project_for(Path("/Users/x/.claude/projects/-Users-x-git-kioku/1.jsonl")) == "git-kioku"


def test_ingest_is_idempotent(kioku, cc_file: Path, ui_db: Path):
    con, archive = kioku
    ingest_claude_code(con, archive, [cc_file])
    ingest_mempalace(con, archive, ui_db)
    before = con.execute("SELECT count(*) FROM turn").fetchone()[0]
    again = ingest_claude_code(con, archive, [cc_file])
    again_mp = ingest_mempalace(con, archive, ui_db)
    assert again.unchanged == 1 and again_mp.turns_added == 0
    assert con.execute("SELECT count(*) FROM turn").fetchone()[0] == before


def test_hook_resaves_are_deduplicated(kioku, ui_db: Path):
    con, archive = kioku
    ingest_mempalace(con, archive, ui_db)
    assert _turns(con, SESSION_HOOK) == [
        (Role.META, f"SessionEnd 保存 (session={SESSION_HOOK}, time=2026-10-01 09:58)"),
        (Role.USER, "禁止事項を確認して"),
        (Role.ASSISTANT, "了解です"),
        (Role.USER, "ok"),
        (Role.ASSISTANT, "木・金リリース禁止です"),
    ]


def test_exchange_and_diary(kioku, ui_db: Path):
    con, archive = kioku
    ingest_mempalace(con, archive, ui_db)
    assert [r for r, _ in _turns(con, SESSION_EXPORT)] == [Role.USER, Role.TOOL_CALL, Role.ASSISTANT]
    s = con.execute("SELECT project FROM session WHERE id = ?", (SESSION_EXPORT,)).fetchone()
    assert s["project"] == "claude.ai"
    hook = con.execute("SELECT project FROM session WHERE id = ?", (SESSION_HOOK,)).fetchone()
    assert hook["project"] == "work-kioku"  # jsonl と同じ名前になる
    assert _turns(con, "diary-d1") == [(Role.TEXT, "SESSION:2026-10-01|learned:bigram")]


def test_raw_jsonl_takes_priority_over_mempalace(kioku, cc_file: Path, ui_db: Path):
    con, archive = kioku
    ingest_mempalace(con, archive, ui_db)
    assert ("user", "古い取り込み") in _turns(con, SESSION_CC)
    stats = ingest_claude_code(con, archive, [cc_file])
    assert stats.turns_replaced == 2
    assert ("user", "古い取り込み") not in _turns(con, SESSION_CC)
    # 後から mempalace を取り込み直しても jsonl のまま
    con.execute("DELETE FROM ingested WHERE uri LIKE 'mempalace:%'")
    assert ingest_mempalace(con, archive, ui_db).ignored_sessions == 1
    assert ("user", "古い取り込み") not in _turns(con, SESSION_CC)
    hits = search(con, "古い")
    assert hits == []


def test_search_two_char_japanese_groups_by_session(kioku, cc_file: Path, ui_db: Path):
    con, archive = kioku
    ingest_claude_code(con, archive, [cc_file])
    ingest_mempalace(con, archive, ui_db)
    hits = search(con, "禁止")
    assert [h.session_id for h in hits] == [SESSION_HOOK]
    assert hits[0].total_hits == 2 and "禁止" in hits[0].hits[0].snippet
    assert [h.session_id for h in search(con, "認証")] == [SESSION_CC]
    assert [h.session_id for h in search(con, "bearer トークン")] == [SESSION_CC]
    assert search(con, "認証", Filters(project="claude.ai")) == []
    assert [h.session_id for h in search(con, "埋め込み", Filters(source="mempalace"))] == [SESSION_EXPORT]
    # hook のヘッダ（META）は索引しない
    assert search(con, "SessionEnd") == []


def test_tool_output_ranks_below_conversation(kioku, cc_file: Path):
    con, archive = kioku
    ingest_claude_code(con, archive, [cc_file])
    hits = search(con, "README")
    assert hits[0].hits[0].role == "tool_result"  # 当たるのはツール出力だけ
    hits = search(con, "認証")
    assert hits[0].hits[0].role in ("user", "assistant")


def test_mempalace_archives_each_save_once(kioku, ui_db: Path):
    con, archive = kioku
    ingest_mempalace(con, archive, ui_db)
    blobs = {r[0] for r in con.execute("SELECT DISTINCT blob FROM turn WHERE session_id = ?", (SESSION_HOOK,))}
    # 2 回の保存がそれぞれ 1 つの blob になり、発話は自分の保存の blob を指す
    assert len(blobs) == 2
    first = con.execute("SELECT blob FROM turn WHERE session_id = ? ORDER BY seq LIMIT 1", (SESSION_HOOK,)).fetchone()[0]
    assert "禁止事項を確認して" in archive.get(first).decode()
    ledger = (archive.root / "sources.jsonl").read_text().splitlines()
    assert sum('"mempalace:h1"' in line for line in ledger) == 1


def test_sentence_query_finds_by_partial_overlap(kioku, cc_file: Path):
    con, archive = kioku
    ingest_claude_code(con, archive, [cc_file])
    # 会話の文そのものではない、うろ覚えの文でも当たる
    hits = search(con, "認証基盤の設計を相談したいのですが")
    assert [h.session_id for h in hits] == [SESSION_CC]
    assert "認証基盤" in hits[0].hits[0].snippet
    assert search(con, "全く関係のない天気の話題について") == []
