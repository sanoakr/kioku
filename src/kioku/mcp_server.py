"""kioku の MCP サーバー（docs/design.md §8）。読み取りのツールと、追記だけの kioku_note。

リモートに出す権限は「追記」だけ。記述の訂正は、訂正のノートか、オーナーの訂正の API（§5.8）で行う。
mempalace から移した KG のツール（kioku_kg_query・kioku_kg_add）は 2026-11-28 に外した（§5.4）。
会話ログの取り込みは HTTP の受け口（server.py）が担う。
"""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from starlette.concurrency import run_in_threadpool

import time
from collections.abc import Awaitable

from . import tools, usage
from .config import Settings

INSTRUCTIONS = (
    "kioku は AI エージェントとの過去の会話（Claude Code・claude.ai など）を原文のまま保管した記憶。"
    "過去の件・人・設計判断に触れる前に kioku_search で確認し、プロジェクト・機材・ツールなどのいまの状態は kioku_topic で引く。当たったセッションは kioku_get_session で前後を読む。"
    "日本語の 2 文字の語（例：認証）も引ける。"
    "セッションの終わりの要点や、決めたことは kioku_note で書き残し、次の始まりに kioku_recent_notes で読む。"
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)


def build_mcp(settings: Settings) -> MCPServer:
    mcp = MCPServer("kioku", instructions=INSTRUCTIONS)

    async def logged(tool: str, args: dict, call: Awaitable) -> object:
        """呼び出しを実行し、使われ方を記録する（usage.py。問い・件数・応答時間だけで、本文は残さない）。"""
        start = time.perf_counter()
        out = await call
        usage.record(settings, tool, args, out, (time.perf_counter() - start) * 1000)
        return out

    @mcp.tool(annotations=READ_ONLY)
    async def kioku_search(
        query: str, mode: str = "auto", project: str | None = None, source: str | None = None,
        since: str | None = None, until: str | None = None, limit: int = 10,
    ) -> dict:
        """過去の会話を検索し、セッション単位で返す（当たった発話の抜粋つき）。

        要約のある会話には summary（題・一行・やったこと・決めたこと・未解決）と topics（対象の名前）が付く（自動の要約。誤りのこともある）。原文を読む前の判断に使う。

        mode: auto（意味検索の索引があれば hybrid、無ければ lex）/ lex（語彙）/ sem（意味）/ hybrid。
        project・source（claude_code / claude_ai / mempalace）・since / until（YYYY-MM-DD）で絞り込める。
        """
        return await logged("kioku_search", locals(), run_in_threadpool(tools.search_sessions, settings, query, mode, project, source, since, until, limit))

    @mcp.tool(annotations=READ_ONLY)
    async def kioku_get_session(
        session_id: str, from_seq: int = 0, limit: int = 40, roles: list[str] | None = None
    ) -> dict:
        """セッションの発話を順に読む。next_seq が返ったら、それを from_seq に渡すと続きが読める。

        roles で user / assistant / tool_call / tool_result / text / meta に絞れる。
        """
        return await logged("kioku_get_session", locals(), run_in_threadpool(tools.get_session, settings, session_id, from_seq, limit, roles))

    @mcp.tool(annotations=READ_ONLY)
    async def kioku_topic(name: str, include_old: bool = False) -> dict:
        """対象（プロジェクト・マシン・ツール・サービス・人など）のいまを返す。会話から自動で作った要約と記述に基づく。

        name は対象の名前か別名。完全に一致しなければ candidates（候補）を返すので、選んで引き直す。
        返すもの：topic（種類・別名・会話の数と最初と最後の日付）、current（現在の制約・決定・状態・好み）、open（片付いていない未解決）、
        recent_sessions（直近の会話の題と一行）、related（一緒に出る対象）。各記述の session_id は kioku_get_session で原文を読める。
        既定では、30 日より古く直近の会話にも無い記述は出さず hidden_old に数だけを返す（制約と好みは古くても出す）。include_old=true で全部。
        """
        return await logged("kioku_topic", locals(), run_in_threadpool(tools.topic_view, settings, name, include_old))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
    async def kioku_note(
        title: str, body: str, kind: str = "memo", tags: list[str] | None = None, project: str | None = None,
        supersedes: str | None = None, actor: str | None = None,
    ) -> dict:
        """日誌・決定・メモを 1 件追記する。追記だけができ、既存のノートは書き換わらない。

        kind: diary（セッションの終わりの要点：何をした・何を学んだ・未解決は何か）/ decision（決めたことと理由）/ memo（それ以外）。
        訂正は、新しいノートを supersedes=<訂正する側のノートの id> を付けて書く（旧ノートは残り、kioku_recent_notes では隠れる）。
        書いたノートは kioku_search（source=note）でも探せる。秘密情報（トークン・パスワード）は書かない。
        """
        return await logged("kioku_note", locals(), run_in_threadpool(tools.note_add, settings, title, body, kind, tags, project, supersedes, actor))

    @mcp.tool(annotations=READ_ONLY)
    async def kioku_recent_notes(
        kind: str | None = None, project: str | None = None, since: str | None = None, limit: int = 10,
        include_superseded: bool = False,
    ) -> dict:
        """新しい順にノートを返す。セッションの始めに、前回までの状況（diary）や決定（decision）を読むために使う。

        kind・project・since（YYYY-MM-DD）で絞れる。訂正済みの旧ノートは、include_superseded=true のときだけ出る。
        """
        return await logged("kioku_recent_notes", locals(), run_in_threadpool(tools.recent_notes, settings, kind, project, since, limit, include_superseded))

    @mcp.tool(annotations=READ_ONLY)
    async def kioku_status() -> dict:
        """保管している会話の件数、プロジェクト別の件数、最新の会話の時刻、意味検索の索引の窓数。"""
        return await logged("kioku_status", locals(), run_in_threadpool(tools.status, settings))

    return mcp
