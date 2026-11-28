import json
import sqlite3
from pathlib import Path

import pytest
from conftest import SESSION_CC, SESSION_EXPORT, SESSION_HOOK

from kioku import evaluation as ev
from kioku.config import Settings
from kioku.ingest import ingest_claude_code, ingest_mempalace


@pytest.fixture()
def loaded(kioku, cc_file: Path, ui_db: Path):
    con, archive = kioku
    ingest_claude_code(con, archive, [cc_file])
    ingest_mempalace(con, archive, ui_db)
    return con


def test_load_cases_accepts_both_expectations_and_rejects_bad_lines(tmp_path: Path):
    f = tmp_path / "c.jsonl"
    f.write_text('# コメント\n{"query": "禁止", "expect_session": "a"}\n\n{"query": "認証", "expect_title": ["x", "y"], "project": "p"}\n')
    cases = ev.load_cases(f)
    assert cases[0].expect_sessions == {"a"} and cases[1].expect_titles == ["x", "y"] and cases[1].filters.project == "p"
    f.write_text('{"query": "x"}\n')
    with pytest.raises(ValueError, match="expect"):
        ev.load_cases(f)
    f.write_text("not json\n")
    with pytest.raises(ValueError, match="JSON"):
        ev.load_cases(f)


def test_expected_sessions_by_title(loaded):
    case = ev.Case("q", expect_titles=["認証基盤"])
    assert ev.expected_sessions(loaded, case) == {SESSION_CC}
    assert ev.expected_sessions(loaded, ev.Case("q", {"zzz"})) == {"zzz"}


def test_evaluate_computes_recall_and_mrr():
    cases = [ev.Case("a", {"s1"}), ev.Case("b", {"s2"}), ev.Case("c", {"s9"})]
    answers = {"a": ["s1", "x"], "b": ["x", "y", "s2"], "c": ["x"]}
    report = ev.evaluate({"sys": lambda c: answers[c.query]}, cases, lambda c: c.expect_sessions)
    r = report["sys"]
    assert (r["recall@1"], r["recall@5"], r["recall@10"]) == (0.333, 0.667, 0.667)
    assert r["mrr@10"] == round((1 + 1 / 3) / 3, 3) and r["ranks"] == [1, 3, None] and r["misses"] == ["c"]
    assert "| sys | 3 |" in ev.format_report(report)


def test_kioku_system_lexical(loaded):
    system = ev.kioku_system(loaded, Settings(), "lex")
    assert system(ev.Case("禁止")) == [SESSION_HOOK]
    report = ev.evaluate({"lex": system}, [ev.Case("禁止", {SESSION_HOOK}), ev.Case("認証", {SESSION_HOOK})], lambda c: c.expect_sessions)
    assert report["lex"]["recall@1"] == 0.5


def test_mempalace_system_maps_drawers_to_sessions(ui_db: Path):
    calls = []

    def post(tool, arguments):
        calls.append((tool, arguments))
        return {"results": [{"drawer_id": "h1_c1"}, {"drawer_id": "h2"}, {"drawer_id": "d1_c0"}, {"drawer_id": "unknown"}, {"drawer_id": "e1"}]}

    system = ev.mempalace_system(ui_db, post)
    # 同じセッションの drawer は 1 つにまとめ、diary は擬似セッション、ui.db に無い drawer は捨てる
    assert system(ev.Case("q")) == [SESSION_HOOK, "diary-d1", SESSION_EXPORT]
    assert calls[0][0] == "mempalace_search" and calls[0][1]["query"] == "q"


def _add_session(con, sid: str, project: str, source: str = "claude_code", title: str | None = None, chars: int = 900) -> None:
    con.execute("INSERT INTO session(id, source, project, title, turn_count) VALUES (?,?,?,?,?)", (sid, source, project, title, 8))
    for i in range(8):
        con.execute("INSERT INTO turn(session_id, seq, role, text, source, key) VALUES (?,?,?,?,?,?)",
                    (sid, i, "user" if i % 2 == 0 else "assistant", "あ" * (chars // 8 + 10), source, f"{sid}-{i}"))


def test_generate_cases_samples_sessions_and_marks_generated(kioku):
    con, _ = kioku
    _add_session(con, "s1", "proj-a", title="認証基盤の設計")
    prompts = []

    def llm(prompt):
        prompts.append(prompt)
        return "「認証の仕組みを教えて」\n余計な行"

    cases = ev.generate_cases(con, llm, {"sentence": 3, "keyword": 0}, seed=1)
    assert cases == [{"query": "認証の仕組みを教えて", "expect_session": "s1", "style": "sentence", "title": "認証基盤の設計",
                      "source": "claude_code", "project": "proj-a", "generated": True}]
    assert "言い換える" in prompts[0] and "あ" in prompts[0]
    assert ev.generate_cases(con, lambda p: "", {"sentence": 1}) == []  # 空の応答は捨てる


def test_generate_cases_is_stratified_by_project_and_splits_styles(kioku):
    con, _ = kioku
    for i in range(6):
        _add_session(con, f"a{i}", "proj-a")
    for i in range(2):
        _add_session(con, f"b{i}", "proj-b")
    n = iter(range(100))

    def llm(prompt):
        kind = "kw" if "キーワードを" in prompt else "sentence"
        return f"{kind}-{next(n)}-の問い"

    cases = ev.generate_cases(con, llm, {"sentence": 2, "keyword": 2}, seed=3)
    assert [c["style"] for c in cases].count("sentence") == 2 and [c["style"] for c in cases].count("keyword") == 2
    # 会話の多いプロジェクトに偏らず、2 つのプロジェクトから同数ずつ取る
    assert sorted(c["project"] for c in cases) == ["proj-a", "proj-a", "proj-b", "proj-b"]
    assert len({c["expect_session"] for c in cases}) == 4  # 1 つの会話からは 1 問
    assert all(c["query"].startswith(("kw-", "sentence-")) for c in cases)
    again = ev.generate_cases(con, llm, {"sentence": 2, "keyword": 2}, seed=3)
    assert [c["expect_session"] for c in again] == [c["expect_session"] for c in cases]  # 同じ種で同じ標本


def test_generate_cases_balances_sources(kioku):
    con, _ = kioku
    for i in range(6):
        _add_session(con, f"ai{i}", "claude.ai", source="claude_ai")  # プロジェクトは 1 つだけ
    for p in ("x", "y", "z"):
        for i in range(2):
            _add_session(con, f"{p}{i}", p)  # Claude Code は 3 プロジェクト
    counter = iter(range(100))
    cases = ev.generate_cases(con, lambda prompt: f"問いその{next(counter)}", {"sentence": 6}, seed=2)
    by_source = [c["source"] for c in cases]
    # プロジェクトの数に引きずられず、2 つのソースから同数ずつ取る
    assert by_source.count("claude_ai") == 3 and by_source.count("claude_code") == 3


def test_generate_cases_styles_are_independent_of_source(kioku):
    """ソースを交互に取っても、問いの種類がソースと連動しない（キーワードが片方のソースだけにならない）。"""
    con, _ = kioku
    for i in range(20):
        _add_session(con, f"ai{i}", "claude.ai", source="claude_ai")
        _add_session(con, f"cc{i}", "proj", source="claude_code")
    counter = iter(range(1000))
    cases = ev.generate_cases(con, lambda prompt: f"問いその{next(counter)}", {"sentence": 12, "keyword": 8}, seed=1)
    cell = {(c["style"], c["source"]) for c in cases}
    assert cell == {("sentence", "claude_ai"), ("sentence", "claude_code"), ("keyword", "claude_ai"), ("keyword", "claude_code")}
    assert [c["style"] for c in cases].count("keyword") == 8


def test_generate_cases_drops_bad_queries(kioku):
    con, _ = kioku
    for i in range(5):
        _add_session(con, f"t{i}", "p", title="題と同じ")  # どの会話にどの答えが当たっても、題と同じ答えは捨てられる
    answers = iter(["題と同じ", "短", "同じ問い", "同じ問い", "別の問い"])
    cases = ev.generate_cases(con, lambda p: next(answers), {"sentence": 2}, seed=1)
    # 題と同じ・短すぎる・重複は捨て、残った 2 問になるまで次の会話で作る
    assert [c["query"] for c in cases] == ["同じ問い", "別の問い"] and len({c["expect_session"] for c in cases}) == 2


def test_report_breaks_down_by_style():
    cases = [ev.Case("a", {"s1"}, style="sentence"), ev.Case("b", {"s2"}, style="keyword"), ev.Case("c", {"s3"}, style="keyword")]
    answers = {"a": ["s1"], "b": ["x", "s2"], "c": ["x"]}
    report = ev.evaluate({"sys": lambda c: answers[c.query]}, cases, lambda c: c.expect_sessions)
    by = report["sys"]["by_style"]
    assert by["sentence"]["recall@1"] == 1.0 and by["keyword"]["n"] == 2 and by["keyword"]["recall@1"] == 0.0
    assert by["keyword"]["recall@5"] == 0.5
    assert "sys / keyword" in ev.format_report(report)
    # 種類の指定が無い問いだけなら、種類別の行は出さない
    plain = ev.evaluate({"sys": lambda c: ["s1"]}, [ev.Case("a", {"s1"})], lambda c: c.expect_sessions)
    assert plain["sys"]["by_style"] == {}


def test_evaluate_skips_cases_a_system_cannot_find():
    cases = [ev.Case("a", {"s1"}), ev.Case("b", {"only-kioku"})]
    only_known = {"mp": lambda want: bool(want & {"s1"})}
    report = ev.evaluate({"mp": lambda c: ["s1"], "kioku": lambda c: ["s1"]}, cases, lambda c: c.expect_sessions, only_known)
    assert (report["mp"]["n"], report["mp"]["skipped"], report["mp"]["recall@1"]) == (1, 1, 1.0)
    assert (report["kioku"]["n"], report["kioku"]["recall@1"]) == (2, 0.5)
    assert "（除外 1）" in ev.format_report(report)
    empty = ev.evaluate({"mp": lambda c: []}, cases, lambda c: c.expect_sessions, {"mp": lambda want: False})
    assert empty["mp"]["n"] == 0 and empty["mp"]["skipped"] == 2


def test_mempalace_sessions_lists_sessions_and_diaries(ui_db: Path):
    ids = ev.mempalace_sessions(ui_db)
    assert {SESSION_HOOK, SESSION_EXPORT, SESSION_CC, "diary-d1"} <= ids


def test_mempalace_system_resolves_parent_drawer_ids(ui_db: Path):
    """mempalace は、分割された保存を親の ID で返すことがある。親の ID（parent_id）からもセッションを引く。"""
    system = ev.mempalace_system(ui_db, lambda tool, args: {"results": [{"drawer_id": "h1"}, {"drawer_id": "d1"}]})
    assert system(ev.Case("q")) == [SESSION_HOOK, "diary-d1"]
