import hashlib
import math
from pathlib import Path

import pytest
from conftest import SESSION_CC, SESSION_EXPORT, SESSION_HOOK

from kioku import embed
from kioku.ingest import ingest_claude_code, ingest_mempalace
from kioku.search import Filters, hybrid_search, search, semantic_search
from kioku.windows import MAX_PART_CHARS, MAX_PARTS_PER_TURN, build_windows

DIM = 64


class FakeEmbedder:
    """文字 2 つ組をハッシュして次元に振り分けるだけの決定的な埋め込み。重なる語が多いほど近い。"""

    model = "fake-1"

    def __init__(self) -> None:
        self.calls = 0

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * DIM
        for i in range(len(text) - 1):
            v[int(hashlib.md5(text[i:i + 2].encode()).hexdigest(), 16) % DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts):
        self.calls += 1
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


@pytest.fixture()
def loaded(kioku, cc_file: Path, ui_db: Path):
    con, archive = kioku
    ingest_claude_code(con, archive, [cc_file])
    ingest_mempalace(con, archive, ui_db)
    return con


def test_windows_split_and_cap():
    turns = [(1, "user", "質問です。" * 5), (2, "assistant", "回答。" * 400), (3, "tool_call", "[Bash] ls"), (4, "user", "ok")]
    ws = build_windows("題", turns)
    assert all(w.text.startswith("[題]\n") for w in ws)
    # 1 つの断片は窓の目安（1,000 字）を超えて 1,200 字まで入る。見出しとラベルの分だけ余裕を見る
    assert all(len(w.text) <= MAX_PART_CHARS + 50 for w in ws)
    assert "[Bash]" not in "".join(w.text for w in ws)
    assert ws[0].first_turn == 1 and ws[-1].last_turn == 4
    huge = build_windows(None, [(1, "assistant", "あ" * 100_000)])
    assert len(huge) <= MAX_PARTS_PER_TURN


def test_embed_pending_is_incremental(loaded):
    e = FakeEmbedder()
    first = embed.embed_pending(loaded, e)
    assert first["added"] > 0 and first["removed"] == 0
    assert embed.has_vectors(loaded)
    calls = e.calls
    again = embed.embed_pending(loaded, e)
    assert again["added"] == 0 and e.calls == calls  # 何も変わらなければ埋め込まない
    n = loaded.execute("SELECT count(*) FROM chunk").fetchone()[0]
    assert loaded.execute("SELECT count(*) FROM chunk_vec").fetchone()[0] == n


def test_embed_pending_replaces_only_changed_windows(loaded):
    e = FakeEmbedder()
    embed.embed_pending(loaded, e)
    hashes = lambda: {r[0] for r in loaded.execute("SELECT text_hash FROM chunk WHERE session_id = ?", (SESSION_HOOK,))}
    before = hashes()
    # 会話が増えた（hook が末尾に発話を足した）
    seq = loaded.execute("SELECT max(seq) FROM turn WHERE session_id = ?", (SESSION_HOOK,)).fetchone()[0]
    loaded.execute("INSERT INTO turn(session_id, seq, role, text, source, key) VALUES (?,?,?,?,?,?)",
                   (SESSION_HOOK, seq + 1, "user", "追加の質問です", "mempalace", "k-new"))
    stats = embed.embed_pending(loaded, e)
    after = hashes()
    assert stats["added"] >= 1 and stats["removed"] >= 1
    assert after != before


def test_model_mismatch_requires_rebuild(loaded):
    embed.embed_pending(loaded, FakeEmbedder())

    class Other(FakeEmbedder):
        model = "other"

    with pytest.raises(embed.ModelMismatch):
        embed.embed_pending(loaded, Other())
    embed.reset(loaded)
    assert not embed.has_vectors(loaded)
    assert embed.embed_pending(loaded, Other())["added"] > 0


def test_semantic_and_hybrid_search(loaded):
    e = FakeEmbedder()
    embed.embed_pending(loaded, e)
    sem = semantic_search(loaded, e, "木・金リリース禁止")
    assert sem[0].session_id == SESSION_HOOK and sem[0].hits[0].via == "sem"
    # 絞り込み：プロジェクトが合わなければ結果に出ない
    assert all(r.project == "claude.ai" for r in semantic_search(loaded, e, "埋め込み", Filters(project="claude.ai")))
    hyb = hybrid_search(loaded, e, "禁止")
    assert hyb[0].session_id == SESSION_HOOK
    assert {h.via for h in hyb[0].hits} == {"lex", "sem"}
    assert hyb[0].score < 0
    # 絞り込みは意味検索にも効く
    assert all(r.source == "mempalace" for r in semantic_search(loaded, e, "認証", Filters(source="mempalace")))
    assert semantic_search(loaded, e, "  ") == [] and search(loaded, "認証") != []


def test_semantic_search_without_index_is_empty(loaded):
    assert semantic_search(loaded, FakeEmbedder(), "禁止") == []
    assert [h.session_id for h in hybrid_search(loaded, FakeEmbedder(), "禁止")] == [SESSION_HOOK]  # 語彙検索の分は返る
