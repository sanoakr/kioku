"""kioku の HTTP サーバー（docs/design.md §6, §8）。

  POST /v1/claude-code/transcripts  各 PC の Claude Code の会話ログ（jsonl）を受け取る
  GET  /v1/daily                    日ごとのまとめ（daily.py）。用途を絞ったトークン（read）でも読める
  POST /v1/corrections              オーナーの訂正（corrections.py）。用途を絞ったトークン（correct）でも書ける
  /mcp                              読み取り専用の MCP（Streamable HTTP、ステートレス）
  GET  /health                      生存確認（認証なし）

127.0.0.1 で待ち受け、tailnet へは tailscale serve（HTTPS）で出す。/mcp と受け口は Bearer トークン必須。
"""
from __future__ import annotations

import gzip
import hmac
import json
import secrets
import threading
import zlib
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

import time

from . import context, corrections, daily, portal, tokens, tools, usage
from .archive import Archive
from .config import Settings
from .ingest import ExportError, ingest_claude_ai_export_zip, ingest_claude_code_file
from .mcp_server import build_mcp
from .store import connect
from .web import build_ui

# 1 ファイルの上限（展開後）。これを超える会話ログは受け取らない
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
TOKEN_BYTES = 32
PRIVATE_FILE_MODE = 0o600
HOST_MAX = 64
# 引き継ぎの問い合わせで受け付ける cwd の長さ
CWD_MAX = 1024
# 日ごとのまとめの問い合わせで、1 回に返す日数の上限
DAILY_DAYS_MAX = 14
# 訂正の要求の本文の上限
CORRECTION_BODY_MAX = 8 * 1024
# GET /v1/search の問いの長さの上限と、件数の既定
RELATED_QUERY_MAX = 200
RELATED_LIMIT_DEFAULT = 3
MCP_PATH = "/mcp"
# claude.ai のエクスポート（zip）の上限。組織のエクスポートは数百 MB になる
MAX_EXPORT_BYTES = 1024 * 1024 * 1024
LAST_EXPORT_KEY = "last_claude_ai_export"
LAST_UPLOAD_PREFIX = "last_upload:"


def ensure_token(path: Path) -> str:
    """トークンファイルが無ければ作る。値は表示しない。"""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=PRIVATE_FILE_MODE)
        path.write_text(secrets.token_urlsafe(TOKEN_BYTES), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def _decompress(body: bytes, encoding: str) -> bytes:
    if encoding != "gzip":
        return body
    # 展開後の大きさを制限する（gzip 爆弾対策）
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(body, MAX_UPLOAD_BYTES + 1)
    if len(out) > MAX_UPLOAD_BYTES or d.unconsumed_tail:
        raise ValueError("too-large")
    return out


class BearerGuard:
    """MCP のパスに Bearer トークンを要求する ASGI ミドルウェア。"""

    def __init__(self, app, token: str, prefix: str = MCP_PATH) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()
        self.prefix = prefix

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(self.prefix):
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or Settings.from_env()
    token = ensure_token(settings.token_path)
    # 書き込みは 1 本に絞る（SQLite の単一 writer）
    write_lock = threading.Lock()
    mcp = build_mcp(settings)

    def authorized(request: Request) -> bool:
        given = request.headers.get("authorization", "")
        return hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    @mcp.custom_route("/v1/claude-code/transcripts", methods=["POST"])
    async def upload_transcript(request: Request) -> JSONResponse:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        host = request.headers.get("x-kioku-host", "").strip()
        path = PurePosixPath(unquote(request.headers.get("x-kioku-path", "")))
        if not host or len(host) > HOST_MAX or not path.is_absolute() or path.suffix != ".jsonl":
            return JSONResponse({"error": "bad-request"}, status_code=400)
        body = await request.body()
        if len(body) > MAX_UPLOAD_BYTES:
            return JSONResponse({"error": "too-large"}, status_code=413)
        try:
            data = _decompress(body, request.headers.get("content-encoding", ""))
        except (ValueError, zlib.error, gzip.BadGzipFile):
            return JSONResponse({"error": "bad-body"}, status_code=400)

        def work() -> dict:
            with write_lock:
                con = connect(settings.db_path)
                try:
                    stats = ingest_claude_code_file(con, Archive(settings.archive_dir), data, Path(path), host)
                    # マシン別の最終受信時刻（kioku_status で、各マシンが送れているかを確かめるため）
                    con.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                                (f"{LAST_UPLOAD_PREFIX}{host}", datetime.now().astimezone().isoformat(timespec="seconds")))
                    con.commit()
                finally:
                    con.close()
            return stats.__dict__

        return JSONResponse(await run_in_threadpool(work))

    @mcp.custom_route("/v1/context", methods=["GET"])
    async def session_context(request: Request) -> Response:
        """セッション開始時の引き継ぎ（context.py）。cwd のプロジェクトの日誌・決定・事実を Markdown で返す。読み取りだけ。"""
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        cwd = request.query_params.get("cwd", "").strip()
        if not cwd.startswith("/") or len(cwd) > CWD_MAX:
            return JSONResponse({"error": "bad-request"}, status_code=400)

        def work() -> str:
            # sqlite3 の接続は作ったスレッドでしか使えないので、ワーカースレッドで開く
            con = connect(settings.db_path)
            try:
                return context.build(con, cwd)
            finally:
                con.close()

        start = time.perf_counter()
        text = await run_in_threadpool(work)
        usage.record(settings, "context", {"project": context.project_for_cwd(cwd)}, text, (time.perf_counter() - start) * 1000)
        return PlainTextResponse(text)

    @mcp.custom_route("/v1/daily", methods=["GET"])
    async def daily_digest(request: Request) -> JSONResponse:
        """日ごとのまとめ（daily.py）。?date=YYYY-MM-DD（既定は昨日）から ?days=N 日遡る。読み取りだけ。"""
        scopes = tokens.scopes_for(request.headers.get("authorization", ""), token, settings.tokens_dir)
        if not tokens.allows(scopes, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            end = date.fromisoformat(request.query_params["date"]) if "date" in request.query_params \
                else datetime.now().astimezone().date() - timedelta(days=1)
            n = int(request.query_params.get("days", "1"))
        except ValueError:
            return JSONResponse({"error": "bad-request"}, status_code=400)
        if not 1 <= n <= DAILY_DAYS_MAX:
            return JSONResponse({"error": "bad-request"}, status_code=400)
        excludes = daily.read_excludes(settings.daily_exclude_path)

        def work() -> list[dict]:
            con = connect(settings.db_path)
            try:
                days = [(end - timedelta(days=i)).isoformat() for i in range(n)]
                return [d for d in (daily.get(con, day, excludes) for day in days) if d is not None]
            finally:
                con.close()

        start = time.perf_counter()
        out = await run_in_threadpool(work)
        usage.record(settings, "daily", {"date": end.isoformat(), "days": n}, {"days": out}, (time.perf_counter() - start) * 1000)
        return JSONResponse({"days": out})

    @mcp.custom_route("/v1/search", methods=["GET"])
    async def related_search(request: Request) -> JSONResponse:
        """関連する会話（tools.related_sessions）。?q=語（空白で区切ると AND）&limit=N。読み取りだけ。

        hibi がタスクの題から作った語で引く。問いは他人の事柄を含みうるので、使われ方の記録（mcp-usage.jsonl）には問いを残さず、件数と時間だけを残す。
        """
        scopes = tokens.scopes_for(request.headers.get("authorization", ""), token, settings.tokens_dir)
        if not tokens.allows(scopes, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        query = request.query_params.get("q", "").strip()
        try:
            limit = int(request.query_params.get("limit", str(RELATED_LIMIT_DEFAULT)))
        except ValueError:
            return JSONResponse({"error": "bad-request"}, status_code=400)
        if not query or len(query) > RELATED_QUERY_MAX or not 1 <= limit <= tools.RELATED_LIMIT_MAX:
            return JSONResponse({"error": "bad-request"}, status_code=400)
        excludes = daily.read_excludes(settings.daily_exclude_path)
        start = time.perf_counter()
        out = await run_in_threadpool(tools.related_sessions, settings, query, limit, excludes)
        usage.record(settings, "search_api", {}, out, (time.perf_counter() - start) * 1000)
        return JSONResponse(out)

    @mcp.custom_route("/v1/corrections", methods=["POST"])
    async def correct(request: Request) -> JSONResponse:
        """オーナーの訂正（corrections.py）。JSON: {key, action, text?, reason?, actor?}。正本に訂正のノートを追記し、すぐ記述に当てる。"""
        scopes = tokens.scopes_for(request.headers.get("authorization", ""), token, settings.tokens_dir)
        if not tokens.allows(scopes, "correct"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        body = await request.body()
        if len(body) > CORRECTION_BODY_MAX:
            return JSONResponse({"error": "too-large"}, status_code=413)
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return JSONResponse({"error": "bad-request"}, status_code=400)
        if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in ("key", "action", "text", "reason", "actor")):
            return JSONResponse({"error": "bad-request"}, status_code=400)

        def work() -> dict:
            with write_lock:
                con = connect(settings.db_path)
                try:
                    return corrections.add_correction(con, Archive(settings.archive_dir), data.get("key", ""), data.get("action", ""),
                                                      data.get("text"), data.get("reason"), data.get("actor"))
                finally:
                    con.close()

        out = await run_in_threadpool(work)
        return JSONResponse(out, status_code=400 if "error" in out else 200)

    @mcp.custom_route("/v1/claude-ai/export", methods=["POST"])
    async def upload_claude_ai_export(request: Request) -> JSONResponse:
        """claude.ai のエクスポート（zip）から、自分のアカウントの会話だけを取り込む。他のアカウントの会話は、
        メモリ上で読んで捨て、ディスクにも保管庫にも書かない。zip も保存しない。"""
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        account = settings.claude_account_value()
        if not account:
            return JSONResponse({"error": "account-not-configured",
                                 "hint": "サーバーの ~/.kioku/account に、自分のメールアドレスか uuid を書く"}, status_code=503)
        body = await request.body()
        if len(body) > MAX_EXPORT_BYTES:
            return JSONResponse({"error": "too-large"}, status_code=413)

        def work() -> dict:
            with write_lock:
                con = connect(settings.db_path)
                try:
                    out = ingest_claude_ai_export_zip(con, Archive(settings.archive_dir), body, account)
                    con.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                                (LAST_EXPORT_KEY, datetime.now().astimezone().isoformat(timespec="seconds")))
                    con.commit()
                finally:
                    con.close()
            return out

        try:
            return JSONResponse(await run_in_threadpool(work))
        except ExportError as exc:
            return JSONResponse({"error": "bad-export", "detail": str(exc)}, status_code=400)

    @mcp.custom_route("/", methods=["GET"])
    async def root(request: Request) -> Response:
        # 入口のページ。~/.kioku/portal-links があれば、同じホストに置いた UI へのリンクを並べる（無ければ kioku の UI へ）
        links = portal.read_links(settings.portal_links_path)
        if not links:
            return RedirectResponse("/ui/", status_code=303)
        return HTMLResponse(portal.render(links))

    # tailscale serve を挟むので Host は 127.0.0.1 にならない。認証は Bearer で行う
    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH, json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.add_middleware(BearerGuard, token=token)
    # Web UI（/ui）。認証は Tailscale のユーザー識別かトークンでのログイン（web/auth.py）。書き込みは取り込みだけ
    app.mount("/ui", build_ui(settings, token, write_lock))
    return app
