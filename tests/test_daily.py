"""日ごとのまとめ（kioku.daily、§5.7）と、用途を絞ったトークン（kioku.tokens、§8.2）の試験。Claude は偽物。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from kioku import claims, daily, episodes, tokens
from kioku.config import Settings
from kioku.models import Role, Session, Source, Turn
from kioku.server import create_app
from kioku.store import connect, ingest_session

DAY = "2026-11-25"


class FakeBackend:
    model = "claude-test"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    def complete(self, system, user):
        self.calls.append((system, user))
        r = self.replies.pop(0)
        return (r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)), {"input_tokens": 10, "output_tokens": 5}


def _session(con, sid: str, project: str, title: str, day: str = DAY) -> None:
    ts = [f"{day}T10:00:00", f"{day}T10:30:00"]
    turns = [Turn(Role.USER, "依頼", ts[0], "L0"), Turn(Role.ASSISTANT, "対応", ts[1], "L1")]
    ingest_session(con, Session(id=sid, source=Source.CLAUDE_CODE, project=project, title=title, turns=turns), "blob")
    sections = {"done": [f"{title}を進めた"], "decisions": [], "learned": [], "open": []}
    con.execute("INSERT INTO episode VALUES (?, 'digest-v1/x', 'k', ?, ?, ?, ?, ?, 1, 1, ?)",
                (sid, title, f"{title}の会話", json.dumps(sections, ensure_ascii=False), ts[0], ts[1], ts[1]))


def _claim(con, sid: str, kind: str, text: str, key: str, observed: str = f"{DAY}T10:30:00", flags=None, valid_to=None) -> None:
    con.execute("INSERT INTO claim (session_id, origin, type, text, observed_at, names, generator, key, valid_to, flags)"
                " VALUES (?, 'extracted', ?, ?, ?, '[]', 'g', ?, ?, ?)",
                (sid, kind, text, observed, key, valid_to, json.dumps(flags) if flags else None))


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "kioku.db")
    episodes.ensure_schema(c)
    claims.ensure_schema(c)
    _session(c, "s1", "workspace-math", "Drive の整理")
    _session(c, "s2", "workspace-slab", "卒論アーカイブ")
    _session(c, "bot1", "-orca-bots-hibi", "巡回")
    c.execute("INSERT INTO topic VALUES (1, 'Google Drive', 'google drive', 'service', 1, NULL, NULL)")
    c.execute("INSERT INTO episode_topic VALUES ('s1', 1)")
    _claim(c, "s1", "decision", "gws は npm 版で導入する", "kd1", flags=["conflict:kx"])
    _claim(c, "s1", "open", "空フォルダの削除方法を承認するか", "ko1")
    _claim(c, "s1", "open", "空フォルダ取得の完了を確認する", "ko2")
    _claim(c, "s2", "open", "PDF を削除するかの判断", "ko3")
    _claim(c, "s2", "open", "閉じた未解決", "ko4", valid_to=f"{DAY}T12:00:00")
    _claim(c, "bot1", "open", "bot の未解決", "kb1")
    c.commit()
    yield c
    c.close()


def reply(**over):
    out = {"done": [{"theme": "Drive", "text": "Drive の整理を進めた", "sessions": [1]},
                    {"theme": "slab", "text": "卒論アーカイブを作った", "sessions": [2, 99]}],
           "kinds": {"O1": "reply", "O2": "check", "O3": "reply", "O9": "reply"},
           "pending": [{"item": "O1", "theme": "Drive", "text": "空フォルダの削除方法の承認"},
                       {"item": "O2", "theme": "Drive", "text": "確認（check なので落ちる）"},
                       {"item": "D1", "theme": "Drive", "text": "決定は返事待ちにならない"},
                       {"item": "O9", "theme": "x", "text": "入力に無い番号"},
                       {"item": "O3", "theme": "slab", "text": "PDF を消すか"}],
           "decisions": [{"item": "D1", "theme": "Drive", "text": "gws は npm 版"}]}
    out.update(over)
    return out


def test_input_excludes_bots_and_closed_claims_and_notes_flags(con):
    inp = daily.build_input(con, DAY, "g", ["-orca-bots-*"])
    assert [s["id"] for s in inp.sessions] == ["s1", "s2"] and inp.excluded == 1
    assert [(i.ref, i.key) for i in inp.items] == [("D1", "kd1"), ("O1", "ko1"), ("O2", "ko2"), ("O3", "ko3")]
    assert "決定 D1: gws は npm 版で導入する（注記: 食い違いの可能性）" in inp.text
    assert "閉じた未解決" not in inp.text and "bot の未解決" not in inp.text
    assert "対象: Google Drive" in inp.text


def test_run_maps_refs_to_claim_keys_and_enforces_rules(con, tmp_path):
    backend = FakeBackend([reply()])
    cache = episodes.StepCache(tmp_path / "d.jsonl")
    stats = daily.run(con, backend, cache, [DAY], ["-orca-bots-*"])
    assert (stats.days, stats.written, stats.calls, stats.errors) == (1, 1, 1, 0)
    got = daily.get(con, DAY, ["-orca-bots-*"])
    # 入力に無い番号・決定・check の未解決は返事待ちに入らない
    assert [p["key"] for p in got["pending"]] == ["ko1", "ko3"]
    assert got["decisions"][0]["key"] == "kd1" and got["decisions"][0]["flags"] == ["conflict:kx"]
    assert got["kinds"] == {"ko1": "reply", "ko2": "check", "ko3": "reply"}
    assert got["done"][1]["sessions"] == ["s2"]  # 範囲外の会話番号は捨てる
    assert (got["sessions"], got["excluded"]) == (2, 1)
    assert got["backlog"]["open"] == 3  # 閉じたものと、除外した会話の未解決は数えない
    # 入力が同じなら呼ばない
    assert daily.run(con, FakeBackend([]), cache, [DAY], ["-orca-bots-*"]).cached == 1


def test_pending_is_capped_per_theme_and_in_total(con, tmp_path):
    for i in range(4, 10):
        _claim(con, "s1", "open", f"承認待ち {i}", f"kx{i}")
    con.commit()
    items = [{"item": f"O{i}", "theme": "Drive" if i < 6 else f"t{i}", "text": "x"} for i in range(1, 12)]
    kinds = {f"O{i}": "reply" for i in range(1, 12)}
    stats = daily.run(con, FakeBackend([reply(pending=items, kinds=kinds)]), episodes.StepCache(tmp_path / "d.jsonl"), [DAY], [])
    assert stats.written == 1
    got = daily.get(con, DAY)
    themes = [p["theme"] for p in got["pending"]]
    assert len(got["pending"]) == daily.PENDING_MAX and themes.count("Drive") == daily.PENDING_PER_THEME_MAX


def test_closed_claims_are_hidden_on_read_and_input_change_reruns(con, tmp_path):
    cache, bots = episodes.StepCache(tmp_path / "d.jsonl"), ["-orca-bots-*"]
    daily.run(con, FakeBackend([reply()]), cache, [DAY], bots)
    con.execute("UPDATE claim SET valid_to = ? WHERE key = 'ko1'", (f"{DAY}T23:00:00",))
    con.commit()
    assert [p["key"] for p in daily.get(con, DAY, bots)["pending"]] == ["ko3"]  # 作ったあとで閉じた記述は外す
    # 入力が変わったので作り直す（次の晩）
    again = FakeBackend([reply(pending=[{"item": "O2", "theme": "slab", "text": "PDF"}], kinds={"O1": "check", "O2": "reply"})])
    assert daily.run(con, again, cache, [DAY], bots).written == 1 and len(again.calls) == 1


def test_bad_output_is_retried_once_then_reported(con, tmp_path):
    stats = daily.run(con, FakeBackend(["not json", "[1]"]), episodes.StepCache(tmp_path / "d.jsonl"), [DAY], [])
    assert (stats.errors, stats.written, stats.calls) == (1, 0, 2) and "形が崩れた" in stats.failure_reasons[DAY]
    assert daily.get(con, DAY) is None


def test_days_without_sessions_are_skipped_and_default_days(con, tmp_path):
    stats = daily.run(con, FakeBackend([]), episodes.StepCache(tmp_path / "d.jsonl"), ["2026-11-20"], [])
    assert (stats.days, stats.empty) == (0, 1)
    assert daily.default_days(date(2026, 11, 26), 3) == ["2026-11-25", "2026-11-24", "2026-11-23"]


def test_restore_uses_newest_row_even_after_claims_close(con, tmp_path):
    cache = episodes.StepCache(tmp_path / "d.jsonl")
    daily.run(con, FakeBackend([reply()]), cache, [DAY], [], now=lambda: _dt("2026-11-26T03:30:00"))
    con.execute("UPDATE claim SET valid_to = ? WHERE key = 'ko3'", (f"{DAY}T23:00:00",))
    con.commit()
    daily.run(con, FakeBackend([reply(pending=[])]), cache, [DAY], [], now=lambda: _dt("2026-11-27T03:30:00"))
    con.execute("DELETE FROM daily")
    assert daily.restore(con, episodes.StepCache(tmp_path / "d.jsonl"), [], model="claude-test") == 1
    assert daily.get(con, DAY)["pending"] == []  # 新しい方


def _dt(s: str):
    from datetime import datetime

    return datetime.fromisoformat(s).astimezone()


def test_exclude_file(tmp_path):
    p = tmp_path / "daily-exclude"
    assert daily.read_excludes(p) == []
    p.write_text("# bot\n-orca-bots-*\n\n")
    assert daily.read_excludes(p) == ["-orca-bots-*"]


def test_token_create_list_revoke(tmp_path):
    d, out = tmp_path / "tokens", tmp_path / "secret" / "kioku-token"
    meta = tokens.create(d, "hibi", ["read", "correct"], out)
    assert meta["scopes"] == ["correct", "read"] and "sha256" not in meta
    token = out.read_text().strip()
    assert out.stat().st_mode & 0o077 == 0 and (d / "hibi.json").stat().st_mode & 0o077 == 0
    assert token not in (d / "hibi.json").read_text()  # トークンそのものは保存しない
    assert tokens.scopes_for(f"Bearer {token}", "main", d) == {"read", "correct"}
    assert tokens.scopes_for("Bearer main", "main", d) == {tokens.FULL}
    assert tokens.scopes_for("Bearer nope", "main", d) == set() and tokens.scopes_for("", "main", d) == set()
    with pytest.raises(tokens.TokenError):
        tokens.create(d, "hibi", ["read"], tmp_path / "other")  # 同じ名前
    with pytest.raises(tokens.TokenError):
        tokens.create(d, "x", ["write"], tmp_path / "x")  # 不正な権限
    with pytest.raises(tokens.TokenError):
        tokens.create(d, "Bad/Name", ["read"], tmp_path / "y")
    assert [t["name"] for t in tokens.list_tokens(d)] == ["hibi"]
    assert tokens.revoke(d, "hibi") and tokens.scopes_for(f"Bearer {token}", "main", d) == set()


def test_daily_endpoint_accepts_main_and_read_tokens_only(tmp_path):
    settings = Settings(home=tmp_path / "home")
    client = TestClient(create_app(settings))
    main = settings.token_path.read_text().strip()
    con = connect(settings.db_path)
    episodes.ensure_schema(con)
    claims.ensure_schema(con)
    _session(con, "s1", "workspace-math", "Drive の整理")
    _claim(con, "s1", "open", "承認するか", "ko1")
    con.commit()
    daily.run(con, FakeBackend([{"done": [], "kinds": {"O1": "reply"}, "pending": [{"item": "O1", "theme": "Drive", "text": "承認"}],
                                 "decisions": []}]), episodes.StepCache(settings.derived_dir / daily.CACHE_FILE), [DAY], [])
    con.close()
    tokens.create(settings.tokens_dir, "hibi", ["read"], tmp_path / "hibi-token")
    tokens.create(settings.tokens_dir, "other", ["correct"], tmp_path / "other-token")
    read_token = (tmp_path / "hibi-token").read_text().strip()
    url = f"/v1/daily?date={DAY}&days=2"
    for t in (main, read_token):
        r = client.get(url, headers={"Authorization": f"Bearer {t}"})
        assert r.status_code == 200 and [d["day"] for d in r.json()["days"]] == [DAY]
        assert r.json()["days"][0]["pending"][0]["key"] == "ko1"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"Authorization": f"Bearer {(tmp_path / 'other-token').read_text().strip()}"}).status_code == 401
    assert client.get(f"/v1/daily?date=bad", headers={"Authorization": f"Bearer {main}"}).status_code == 400
    assert client.get(f"/v1/daily?days=99", headers={"Authorization": f"Bearer {main}"}).status_code == 400
    # 用途を絞ったトークンでは MCP に入れない
    r = client.post("/mcp", headers={"Authorization": f"Bearer {read_token}"}, json={})
    assert r.status_code == 401
