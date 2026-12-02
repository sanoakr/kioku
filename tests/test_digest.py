"""Claude で要約と記述を作る（kioku.digest、§5.6）の試験。Claude は偽物。"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime

import pytest

from kioku import claims, digest, episodes
from kioku.models import Role, Session, Source, Turn
from kioku.store import connect, ingest_session

NOW = datetime(2026, 11, 22, 12, 0).astimezone()
T = ["2026-11-20T10:00:00", "2026-11-20T10:01:00", "2026-11-20T10:02:00", "2026-11-20T10:03:00"]
TEXTS = ["要約のモデルはどれがいい？", "qwen3.8:27b と Sonnet 5.5 があります。Sonnet 5.5 は有用 82% でした",
         "Sonnet 5.5 にします", f"{digest.COMPACTION_MARK}. 自動の要約"]


class FakeBackend:
    model = "claude-test"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    def complete(self, system, user):
        self.calls.append((system, user))
        r = self.replies.pop(0)
        return (r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)), {"input_tokens": 10, "output_tokens": 5}


def reply(claim_list):
    return {"summary": {"title": "モデルを決めた", "one_line": "要約のモデルを Sonnet 5.5 に決めた", "done": [], "decisions": ["Sonnet 5.5 にした"],
                        "learned": [], "open": []}, "claims": claim_list}


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "kioku.db")
    turns = [Turn(Role.USER if i % 2 == 0 else Role.ASSISTANT, t, T[i], f"L{i}") for i, t in enumerate(TEXTS)]
    ingest_session(c, Session(id="s1", source=Source.CLAUDE_CODE, project="git-kioku", title="題", turns=turns), "blob")
    c.commit()
    yield c
    c.close()


def test_digest_writes_summary_and_claims_from_one_call(con, tmp_path):
    good = {"type": "decision", "text": "要約のモデルを Sonnet 5.5 にした", "quote": "Sonnet 5.5 は有用 82% でした", "seq": 1, "owner_seq": 2}
    not_owner = {"type": "decision", "text": "qwen3.8:27b にした", "quote": "qwen3.8:27b と Sonnet 5.5", "seq": 1, "owner_seq": 1}
    no_quote = {"type": "state", "text": "作り話", "quote": "どこにも無い", "seq": 0}
    cache = episodes.StepCache(tmp_path / "d.jsonl")
    backend = FakeBackend(["壊れた", reply([good, not_owner, no_quote])])  # 形が崩れたら 1 回だけやり直す
    stats = digest.run(con, backend, cache, now=lambda: NOW)
    assert (stats.written, stats.calls, stats.errors) == (1, 2, 0)
    system, user = backend.calls[0]
    assert "[3 auto-summary]" in user and "[2 user] Sonnet 5.5 にします" in user  # 自動の要約には印を付ける
    e = episodes.for_sessions(con, ["s1"])["s1"]
    assert e["title"] == "モデルを決めた" and e["generator"] == "digest-v1/claude-test" and e["parts"] == 1
    cstats = claims.Stats()
    claims.build(con, cstats, cache)
    got = claims.for_session(con, "s1")
    assert [c["text"] for c in got] == ["要約のモデルを Sonnet 5.5 にした"]
    assert got[0]["seq"] == 1 and got[0]["observed_at"] == T[2]  # 引用は中身の発話、時刻はオーナーが決めた発話
    assert (cstats.dropped_no_quote, cstats.dropped_not_owner) == (1, 1)
    # 2 回目は呼ばない。表はキャッシュから戻せる
    assert digest.run(con, FakeBackend([]), cache, now=lambda: NOW).sessions == 0
    con.execute("DELETE FROM episode")
    assert digest.restore(con, episodes.StepCache(tmp_path / "d.jsonl"), "claude-test") == 1


def test_errors_are_counted_and_other_sessions_continue(con, tmp_path):
    backend = FakeBackend(["x", "y"])
    stats = digest.run(con, backend, episodes.StepCache(tmp_path / "d.jsonl"), now=lambda: NOW)
    assert stats.errors == 1 and stats.failed_sessions == ["s1"] and stats.written == 0
    assert "出力の形が崩れた" in stats.failure_reasons["s1"]  # 失敗の理由が残る


def test_failure_reason_is_clipped(con, tmp_path):
    class Failing:
        model = "claude-test"

        def complete(self, system, user):
            raise digest.LLMError("cli: 時間切れ " + "x" * 1000)

    stats = digest.run(con, Failing(), episodes.StepCache(tmp_path / "d.jsonl"), now=lambda: NOW)
    reason = stats.failure_reasons["s1"]
    assert reason.startswith("cli: 時間切れ") and len(reason) <= digest.MAX_REASON_CHARS


def test_cli_backend_runs_claude_without_api_keys_or_user_settings(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("tok\n")
    seen = {}

    def fake_run(cmd, input, capture_output, text, env, timeout, cwd):
        seen.update(cmd=cmd, env=env, input=input)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "{}", "is_error": False, "usage": {"input_tokens": 3}}), "")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-pass")
    monkeypatch.setattr(digest.subprocess, "run", fake_run)
    backend = digest.CliBackend(token, tmp_path / "cfg", "claude-test", claude="claude")
    assert backend.complete("系", "本文") == ("{}", {"input_tokens": 3, "output_tokens": None, "cost_usd": None})
    assert "ANTHROPIC_API_KEY" not in seen["env"] and seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg") and seen["input"] == "本文"
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == "" and cmd[cmd.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in cmd


def test_cli_backend_does_not_pass_at_mentions_as_file_references(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("tok\n")
    seen = {}

    def fake_run(cmd, input, capture_output, text, env, timeout, cwd):
        seen["input"] = input
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "{}", "is_error": False}), "")

    monkeypatch.setattr(digest.subprocess, "run", fake_run)
    backend = digest.CliBackend(token, tmp_path / "cfg", "claude-test", claude="claude")
    backend.complete("系", "[0 user] @/Users/x/Downloads/r.pdf と @~/a.md、(@./b) 宛先 a@example.com")
    assert seen["input"] == "[0 user] ＠/Users/x/Downloads/r.pdf と ＠~/a.md、(＠./b) 宛先 a@example.com"


def test_defused_mentions_still_match_quotes():
    from kioku.claims import quote_in

    assert quote_in(digest.defuse_mentions("@/Users/x/r.pdf を読んだ"), "@/Users/x/r.pdf を読んだ")


def test_normalize_drops_bad_claims_and_requires_a_summary():
    out = digest.normalize(reply([{"type": "変", "text": "x"}, {"type": "open", "text": " 直す ", "quote": "q", "seq": "3"}]))
    assert out["claims"] == [{"type": "open", "text": "直す", "topics": [], "quote": "q", "seq": None, "owner_seq": None}]
    assert digest.normalize({"claims": []}) is None


def _add_mempalace(c, sid, project, turns):
    ingest_session(c, Session(id=sid, source=Source.MEMPALACE, project=project, title=None, turns=turns), f"blob-{sid}")


def test_mempalace_sessions_and_diaries_are_digested_only_when_asked(con, tmp_path):
    convo = [Turn(Role.USER, "gpu-box に CUDA 13 を入れて", T[0], "M0"), Turn(Role.ASSISTANT, "gpu-box に CUDA 13 を入れました", T[1], "M1")]
    _add_mempalace(con, "mp-convo", "gpu-box", convo)
    _add_mempalace(con, "mp-diary", "diary:claude-code", [Turn(Role.TEXT, "オーナーは gpu-box2 の電源を常時入れることにした", T[2], "D0")])
    _add_mempalace(con, "mp-batch", "diary:mempalace-batch", [Turn(Role.TEXT, "夜間の日誌", T[2], "B0")])
    # claude.ai のメモリのように text だけの会話でも、mempalace でなければ日誌にしない
    ingest_session(con, Session(id="ai-mem", source=Source.CLAUDE_AI, project="claude.ai", title="メモリ",
                                turns=[Turn(Role.TEXT, "メモ 1", T[0], "A0"), Turn(Role.TEXT, "メモ 2", T[1], "A1")]), "blob-ai")
    con.commit()
    cache = episodes.StepCache(tmp_path / "d.jsonl")

    normal = FakeBackend([reply([])] * 2)
    digest.run(con, normal, cache, now=lambda: NOW)
    assert {c[1].split("\n")[0] for c in normal.calls} == {"会話の題: 題", "会話の題: メモリ"}  # mempalace は既定では対象外
    assert all(system == digest.SYSTEM for system, _ in normal.calls)

    diary_claim = {"type": "decision", "text": "gpu-box2 の電源を常時入れる", "quote": "gpu-box2 の電源を常時入れることにした", "seq": 0, "owner_seq": 0}
    backfill = FakeBackend([reply([diary_claim]), reply([])])  # 新しい順（日誌が先）
    stats = digest.run(con, backfill, cache, now=lambda: NOW, mempalace=True)
    assert stats.written == 2  # mempalace-batch の日誌は外す
    systems = {u.split("会話ログ:\n")[1].split("\n")[0]: s for s, u in backfill.calls}
    assert systems["[0 text] オーナーは gpu-box2 の電源を常時入れることにした"] == digest.DIARY_SYSTEM  # 1 発話の日誌も読む
    gens = {sid: e["generator"] for sid, e in episodes.for_sessions(con, ["mp-convo", "mp-diary", "ai-mem"]).items()}
    assert gens == {"mp-convo": "digest-v1/claude-test", "mp-diary": "digest-diary-v1/claude-test", "ai-mem": "digest-v1/claude-test"}
    assert digest.run(con, FakeBackend([]), cache, now=lambda: NOW, mempalace=True).sessions == 0  # 作り終えた会話は呼ばない

    claims.build(con, claims.Stats(), cache)
    origin = con.execute("SELECT origin, type FROM claim WHERE session_id = 'mp-diary'").fetchone()
    assert tuple(origin) == ("imported", "decision")  # 日誌からの記述は権限が最低

    # キャッシュから作り直すと、日誌の要約も戻る
    con.execute("DELETE FROM episode")
    assert digest.restore(con, cache, "claude-test") == 4


def test_digest_stops_starting_calls_after_until(con, tmp_path):
    cache = episodes.StepCache(tmp_path / "d.jsonl")
    stats = digest.run(con, FakeBackend([]), cache, now=lambda: NOW, until=NOW)
    assert (stats.sessions, stats.written, stats.stopped_early) == (1, 0, True)


def test_cli_backend_falls_over_to_the_next_token_on_limit(tmp_path, monkeypatch, capsys):
    team, pro = tmp_path / "claude-token", tmp_path / "claude-token-pro"
    team.write_text("tok-team\n")
    pro.write_text("tok-pro\n")
    used = []
    limited = {"tok-team"}

    def fake_run(cmd, input, capture_output, text, env, timeout, cwd):
        tok = env["CLAUDE_CODE_OAUTH_TOKEN"]
        used.append(tok)
        if tok in limited:
            out = {"result": "You've hit your weekly limit · resets 5pm (Asia/Tokyo) · out of usage credits", "is_error": True}
            return subprocess.CompletedProcess(cmd, 1, json.dumps(out), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": tok, "is_error": False}), "")

    monkeypatch.setattr(digest.subprocess, "run", fake_run)
    backend = digest.CliBackend([team, pro], tmp_path / "cfg", "claude-test", claude="claude")
    assert backend.complete("系", "本文")[0] == "tok-pro"
    assert backend.complete("系", "本文")[0] == "tok-pro"  # 止まったトークンは同じプロセスでは使わない
    assert used == ["tok-team", "tok-pro", "tok-pro"]
    err = capsys.readouterr().err
    assert "claude-token " in err and "tok-team" not in err
    limited.add("tok-pro")
    with pytest.raises(digest.LLMError, match="weekly limit"):
        backend.complete("系", "本文")
    with pytest.raises(digest.LLMError, match="どのトークンも"):
        backend.complete("系", "本文")


def test_cli_backend_other_errors_keep_the_token(tmp_path, monkeypatch):
    token = tmp_path / "claude-token"
    token.write_text("tok\n")

    def fake_run(cmd, input, capture_output, text, env, timeout, cwd):
        return subprocess.CompletedProcess(cmd, 1, json.dumps({"result": "prompt is too long", "is_error": True}), "")

    monkeypatch.setattr(digest.subprocess, "run", fake_run)
    backend = digest.CliBackend([token, tmp_path / "unused"], tmp_path / "cfg", "claude-test", claude="claude")
    with pytest.raises(digest.LLMError, match="too long"):
        backend.complete("系", "本文")
    assert backend.dead == set()


def test_claude_token_files_add_spares_from_the_same_folder(tmp_path, monkeypatch):
    from kioku.config import Settings

    primary = tmp_path / "claude-token"
    for name in ("claude-token", "claude-token-pro", "claude-token-b", "other"):
        (tmp_path / name).write_text("x")
    monkeypatch.setenv("KIOKU_CLAUDE_TOKEN_FILE", str(primary))
    assert [p.name for p in Settings().claude_token_files] == ["claude-token", "claude-token-b", "claude-token-pro"]
