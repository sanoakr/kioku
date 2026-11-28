from kioku.textindex import build_match, index_text, query_terms


def test_index_text_splits_japanese_runs_into_bigrams():
    assert index_text("認証基盤をFTS5で").split() == ["認証", "証基", "基盤", "盤を", "FTS5", "で"]


def test_index_text_normalizes_fullwidth():
    assert "FTS5" in index_text("ＦＴＳ５")


def test_build_match_handles_short_and_mixed_terms():
    assert build_match("認証") == '"認証"'
    assert build_match("認証基盤") == '"認証 証基 基盤"'
    assert build_match("禁 Bearer") == '"禁"* AND "bearer"'
    assert build_match("FTS5検索") == '"fts5" AND "検索"'
    assert build_match("  ") is None


def test_query_terms_keeps_quotes_safe():
    assert build_match('a"b') == '"a" AND "b"'
    assert query_terms("認証 x") == ["認証", "x"]


def test_project_names_drop_any_home():
    from kioku.adapters.common import project_from_encoded

    assert project_from_encoded("-Users-sano-mempalace-ui") == "mempalace-ui"
    assert project_from_encoded("-home-sano-git-kioku") == "git-kioku"
    assert project_from_encoded("-Users-sano") == "~"
    assert project_from_encoded("-opt-work") == "opt-work"


def test_sentence_queries_use_bigram_alternatives():
    # 4 文字までは句（全体が連続）、5 文字以上は句か 2 文字単位のどれか
    assert build_match("認証基盤") == '"認証 証基 基盤"'
    m = build_match("認証基盤が落ちた")
    assert m.startswith('("認証 証基 基盤 盤が が落 落ち ちた" OR "認証" OR "証基"') and m.endswith('"ちた")')
    assert build_match("認証基盤が落ちた FTS5") == m + ' AND "fts5"'
