"""セッション開始時の引き継ぎ（docs/design.md §8.1）。

Claude Code の SessionStart hook が作業ディレクトリ（cwd）を送り、kioku がそのプロジェクトの
直近の会話の要約（決めたこと・未解決）、決定ノート、対象の現在（§5.9）、直近のセッションを短い Markdown にして返す。
エージェントがツールを呼ばなくても、前回の続きから始められるようにする。読み取りだけで、何も書かない。
"""
from __future__ import annotations

import sqlite3

from . import current, episodes, notes, topics
from .adapters.common import HOME_PROJECT, encode_cwd, project_from_encoded
from .mask import mask
from .store import empty_session_sql

# 文脈に入れる全体の上限（字数）。毎回のセッションに入るので短く保つ
CONTEXT_MAX_CHARS = 1500
DIARY_COUNT = 2
DECISION_COUNT = 3
TOPIC_ITEM_COUNT = 5  # 対象の現在に出す記述の数（制約 → 決定 → 状態の順）
TOPIC_TYPES = ("constraint", "decision", "state")
SESSION_COUNT = 3
ITEMS_PER_SECTION = 3
ITEM_MAX_CHARS = 120
# 引き継ぎに出す日誌の項目と、その見出し
DIARY_LABELS = {"decisions": "決めたこと", "open": "未解決"}


def project_for_cwd(cwd: str) -> str:
    """cwd を、Claude Code の会話ログから作るのと同じプロジェクト名にする（既存のセッション・日誌と一致させる）。"""
    return project_from_encoded(encode_cwd(cwd.rstrip("/") or "/"))


def _clip(text: str, limit: int = ITEM_MAX_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _project_topic(con: sqlite3.Connection, project: str, cwd: str) -> dict | None:
    """プロジェクトに当たる対象（§5.9）。プロジェクト名かディレクトリ名の、名前・別名の完全一致で探す。"""
    base = cwd.rstrip("/").rsplit("/", 1)[-1]
    for name in dict.fromkeys((project, base)):
        if not name or name == HOME_PROJECT:
            continue
        found = topics.find(con, name)
        if found:
            return found
    return None


def _topic_block(con: sqlite3.Connection, topic: dict) -> str:
    """対象の生きている記述（制約 → 決定 → 状態、新しい順）。"""
    live, _ = current.live_claims(con, topic["id"])
    items = sorted((c for c in live if c["type"] in TOPIC_TYPES), key=lambda c: TOPIC_TYPES.index(c["type"]))[:TOPIC_ITEM_COUNT]
    if not items:
        return ""
    labels = {"constraint": "制約", "decision": "決定", "state": "状態"}
    lines = [f"- {labels[c['type']]}: {_clip(mask(c['text']))}（{_date(c.get('observed_at'))}）" for c in items]
    return f"### 対象の現在（{topic['name']}）\n" + "\n".join(lines)


def _date(value: str | None) -> str:
    return (value or "")[:10]


def build(con: sqlite3.Connection, cwd: str) -> str:
    """cwd のプロジェクトの引き継ぎ。材料が何も無ければ空文字を返す（hook は何も入れない）。"""
    project = project_for_cwd(cwd)
    parts: list[str] = []

    # 会話ごとの自動の要約（§5.6）。無い期間の分は、前に書かれた日誌で補う
    recent = episodes.recent(con, project=project, limit=DIARY_COUNT)
    for e in recent:
        lines = [f"- {_date(e['last_ts'])} {_clip(e['title'] or '')}（{e['session_id']}）"]
        for key, label in DIARY_LABELS.items():
            for item in e.get(key, [])[:ITEMS_PER_SECTION]:
                lines.append(f"  - {label}: {_clip(item)}")
        parts.append("\n".join(lines))
    if len(recent) < DIARY_COUNT:
        for d in notes.recent_notes(con, kind="diary", project=project, limit=DIARY_COUNT - len(recent))["notes"]:
            lines = [f"- {_date(d['created_at'])} {_clip(d['title'])}"]
            sections = notes.diary_sections(d["body"])
            for key, label in DIARY_LABELS.items():
                for item in sections.get(key, [])[:ITEMS_PER_SECTION]:
                    lines.append(f"  - {label}: {_clip(item)}")
            parts.append("\n".join(lines))
    diary_block = ("### 直近の会話の要約\n" + "\n".join(parts)) if parts else ""

    decisions = notes.recent_notes(con, kind="decision", project=project, limit=DECISION_COUNT)["notes"]
    decision_block = ("### 決定\n" + "\n".join(f"- {_date(d['created_at'])} {_clip(d['title'])}" for d in decisions)) if decisions else ""

    fact_block = ""
    topic = _project_topic(con, project, cwd)
    if topic:
        fact_block = _topic_block(con, topic)
    # mempalace から移した KG は検証前のヒントなので、引き継ぎには入れない（§5.9、2026-11-28 に外した）

    rows = con.execute(
        # 題の無い会話（ボットや claude -p など）は、自動の要約の題で補う
        "SELECT s.id, coalesce(nullif(s.title, ''), e.title) AS title, s.started_at FROM session s"
        " LEFT JOIN episode e ON e.session_id = s.id WHERE s.project = ? AND s.source IN ('claude_code', 'claude_ai')"
        f" AND NOT {empty_session_sql('s')}"
        " ORDER BY s.started_at DESC LIMIT ?", (project, SESSION_COUNT)).fetchall()
    session_block = ("### 直近のセッション\n" + "\n".join(
        f"- {_date(r['started_at'])} {_clip(mask(r['title'] or '（無題）'))}（{r['id']}）" for r in rows)) if rows else ""

    blocks = [b for b in (diary_block, decision_block, fact_block, session_block) if b]
    if not blocks:
        return ""
    head = f"## kioku の引き継ぎ（プロジェクト: {project}）"
    foot = "詳しくは kioku_topic / kioku_search / kioku_get_session で読める。"
    text = "\n\n".join([head, *blocks, foot])
    if len(text) > CONTEXT_MAX_CHARS:
        # 優先度の低いものから削る（直近のセッション → 対象の現在 → 決定）。要約は残す
        for drop in (session_block, fact_block, decision_block):
            if drop in blocks and len(text) > CONTEXT_MAX_CHARS:
                blocks.remove(drop)
                text = "\n\n".join([head, *blocks, foot])
        text = text[:CONTEXT_MAX_CHARS]
    return text
