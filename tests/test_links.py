"""記述の置き換え（kioku.links、§5.6・段階 R4）の試験。LLM と埋め込みは偽物。"""
from __future__ import annotations

import json

import pytest

from kioku import claims, episodes, links
from kioku.store import connect


def C(session, kind, text, when, origin="extracted"):
    return {"session_id": session, "origin": origin, "type": kind, "text": text, "observed_at": when}


CLAIMS = [
    C("s1", "state", "kioku の要約は qwen3.8:27b で作る", "2026-11-20T10:00:00"),
    C("s2", "state", "kioku の要約は Claude Sonnet 5.5 で作る", "2026-11-22T10:00:00"),
    C("s1", "open", "R4 の置き換えを作る", "2026-11-20T11:00:00"),
    C("s3", "event", "R4 の置き換えを作った", "2026-11-23T10:00:00"),
    C("s1", "decision", "検索は語彙と意味の両方を使う", "2026-11-20T12:00:00"),
    C("s3", "decision", "検索は語彙と意味の両方を使う（RRF でまとめる）", "2026-11-23T11:00:00"),
    C("s1", "state", "homesrv は Mac Studio である", "2026-11-20T13:00:00", origin="explicit"),
    C("s3", "state", "homesrv は Mac mini である", "2026-11-23T12:00:00"),
    C("s1", "learned", "分かったことは対象にしない", "2026-11-20T14:00:00"),
]
# 偽の埋め込み：同じ群の文は近く、別の群は遠い
GROUPS = {"要約は": [1, 0, 0, 0], "R4": [0, 1, 0, 0], "検索は": [0, 0, 1, 0], "homesrv": [0, 0, 0, 1], "分かった": [0.5, 0.5, 0.5, 0.5]}
REPLIES = {("要約は", "要約は"): ("update", 0.9), ("R4", "R4"): ("resolve", 0.95), ("検索は", "検索は"): ("duplicate", 0.9),
           ("homesrv", "homesrv"): ("update", 0.9)}


def group(text):
    return next(g for g in GROUPS if g in text)


class FakeEmbedder:
    def embed_documents(self, texts):
        return [GROUPS[group(t)] for t in texts]


class FakeBackend:
    """まとめた判定の偽物。本文の各組の「記述:」の行から群を見て答える。"""
    model = "fake"

    def __init__(self, broken_first: bool = False):
        self.calls = 0
        self.users: list[str] = []
        self.broken_first = broken_first

    def complete(self, system, user):
        self.calls += 1
        self.users.append(user)
        if self.broken_first and self.calls == 1:
            return "壊れた", {}
        out = []
        for block in user.split("\n\n"):
            ident = block.splitlines()[0].strip("[]")
            old, new = (line.split("記述: ", 1)[1] for line in block.splitlines() if "記述: " in line)
            rel, conf = REPLIES.get((group(old), group(new)), ("unrelated", 0.9))
            out.append({"id": ident, "relation": rel, "confidence": conf, "reason": "テスト"})
        return json.dumps(out, ensure_ascii=False), {}


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "kioku.db")
    claims.ensure_schema(c)
    for i, x in enumerate(CLAIMS):
        c.execute("INSERT INTO claim(session_id, origin, type, text, observed_at, names, generator, key) VALUES (?, ?, ?, ?, ?, '[]', 'g', ?)",
                  (x["session_id"], x["origin"], x["type"], x["text"], x["observed_at"], claims.claim_key(x["session_id"], x["type"], x["text"])))
    c.commit()
    yield c
    c.close()


def by_text(con, text):
    return dict(con.execute("SELECT * FROM claim WHERE text = ?", (text,)).fetchone())


def test_candidates_pair_older_claims_from_other_sessions_only(con):
    pairs = links.candidates(con, FakeEmbedder())
    texts = {(by_key(con, o), by_key(con, n)) for o, n in pairs}
    assert ("kioku の要約は qwen3.8:27b で作る", "kioku の要約は Claude Sonnet 5.5 で作る") in texts
    assert ("R4 の置き換えを作る", "R4 の置き換えを作った") in texts
    assert not any("分かったこと" in o or "分かったこと" in n for o, n in texts)  # learned は入れない
    assert not any(o.endswith("作った") for o, _ in texts)  # 出来事は閉じられる側にならない


def by_key(con, key):
    return con.execute("SELECT text FROM claim WHERE key = ?", (key,)).fetchone()[0]


def test_run_closes_updated_and_resolved_claims_and_respects_authority(con, tmp_path):
    cache = episodes.StepCache(tmp_path / "l.jsonl")
    llm = FakeBackend(broken_first=True)
    stats = links.run(con, llm, FakeEmbedder(), cache)
    assert stats.errors == 0 and stats.judged == stats.candidates and llm.calls == 2  # 1 回にまとめ、崩れたら 1 回やり直す
    assert "会話: " in llm.users[0] and "出どころの抜粋: " in llm.users[0]
    old = by_text(con, "kioku の要約は qwen3.8:27b で作る")
    assert old["valid_to"] == "2026-11-22T10:00:00" and old["closed_as"] == "update"
    assert by_text(con, "R4 の置き換えを作る")["closed_as"] == "resolve"
    # 重複は閉じずに裏付けの注記
    dup = by_text(con, "検索は語彙と意味の両方を使う")
    assert dup["valid_to"] is None and json.loads(dup["flags"])[0].startswith("supported_by:")
    # 権限が下（抽出）の新しい記述は、明示の記述を閉じない。置き換えの可能性だけを注記する
    explicit = by_text(con, "homesrv は Mac Studio である")
    assert explicit["valid_to"] is None and claims.flag_labels(json.loads(explicit["flags"])) == ["置き換えの可能性"]
    # 2 回目は呼ばない。記述の表を作り直しても、キャッシュから当て直せる
    again = FakeBackend()
    assert links.run(con, again, FakeEmbedder(), cache).judged == 0 and again.calls == 0
    con.execute("UPDATE claim SET valid_to = NULL, closed_by = NULL, closed_as = NULL, flags = NULL")
    assert links.apply(con, episodes.StepCache(tmp_path / "l.jsonl"), "fake").closed == 2


def test_low_confidence_updates_are_flagged_not_closed(con, tmp_path):
    REPLIES[("要約は", "要約は")] = ("update", 0.5)
    try:
        links.run(con, FakeBackend(), FakeEmbedder(), episodes.StepCache(tmp_path / "l.jsonl"))
    finally:
        REPLIES[("要約は", "要約は")] = ("update", 0.9)
    old = by_text(con, "kioku の要約は qwen3.8:27b で作る")
    assert old["valid_to"] is None and "置き換えの可能性" in claims.flag_labels(json.loads(old["flags"]))


def test_normalize_clamps_confidence_and_rejects_unknown_relations():
    assert links.normalize({"relation": "update", "confidence": 3}) == {"relation": "update", "confidence": 1.0, "reason": ""}
    assert links.normalize({"relation": "update", "confidence": "x"})["confidence"] == 0.5
    assert links.normalize({"relation": "maybe"}) is None


def test_parse_batch_maps_ids_and_drops_bad_answers():
    text = '[{"id": "p1", "relation": "update", "confidence": 0.9}, {"id": "[p2]", "relation": "maybe"}, {"id": "p9", "relation": "duplicate"}, {"id": "3", "relation": "resolve"}]'
    got = links.parse_batch(text, 3)
    assert sorted(got) == [1, 3] and got[1]["relation"] == "update" and got[3]["confidence"] == 0.5
    assert links.parse_batch('{"results": [{"id": "p1", "relation": "unrelated"}]}', 1)[1]["relation"] == "unrelated"
