"""kioku の Web UI（docs/design.md §6.7）。サーバーに /ui として組み込む。Starlette + Jinja2 + HTMX。

読み取りが中心で、書き込みは claude.ai のエクスポートの取り込み（/ui/import）だけ。
本文は表示前に伏せ字にし、エスケープする（render.py）。
"""
from __future__ import annotations

import hashlib
import hmac
import threading
import time
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from .. import daily, embed, episodes, jobs, notes, tools, usage
from ..config import Settings
from ..ingest import ExportError, ingest_claude_ai_export_zip
from ..archive import Archive
from ..search import Filters, hybrid_search, search, semantic_search
from ..store import connect
from ..textindex import query_terms
from . import views
from .auth import COOKIE_MAX_AGE, COOKIE_NAME, TS_LOGIN_HEADER, UiAuth, is_secure, session_cookie
from .render import claim_label, first_line, fmt_dt, label, render_text

PACKAGE_DIR = Path(__file__).parent
STATIC_HASH_CHARS = 10
SEARCH_LIMIT = 30
TOPICS_PAGE_LIMIT = 300  # 対象の一覧に出す数（会話の多い順）
MAX_EXPORT_BYTES = 1024 * 1024 * 1024
LAST_EXPORT_KEY = "last_claude_ai_export"
# ナビに出すジョブの警告は、ページごとに launchctl を呼ばないよう、この秒数だけ使い回す
JOB_ALERT_TTL_SECONDS = 60
# 状態の画面に出す MCP の使われ方の期間（日）
USAGE_DAYS = 7
HOME_NOTES = 8
HOME_DECISIONS = 5
HOME_SESSIONS = 8
HOME_OPEN_PROJECTS = 6
HOME_OPEN_ITEMS = 3
HOME_OPEN_DAYS = 14


# 記述を閉じた理由の表示（links の判定と、オーナーの訂正 corrections.py）
CLOSED_LABELS = {"resolve": "片付いた", "update": "自動で置き換えた", "owner_resolved": "オーナーが片付いたとした",
                 "owner_wrong": "オーナーが違うとした", "owner_proposal": "オーナーが提案だったとした", "owner_changed": "オーナーが書き直した",
                 "review_resolved": "整理で片付いたとした", "review_superseded": "整理で置き換わったとした",
                 "review_obsolete": "整理で前提が無くなったとした"}


def static_url(name: str) -> str:
    """静的ファイルの URL に中身のハッシュを付ける（ファイルが変わるとブラウザが古いものを使わずに読み直す）。"""
    path = PACKAGE_DIR / "static" / name
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:STATIC_HASH_CHARS]
    except OSError:
        return f"/ui/static/{name}"
    return f"/ui/static/{name}?v={digest}"


def closed_label(closed_as: str | None) -> str:
    return CLOSED_LABELS.get(closed_as or "", "置き換えられた")


def build_ui(settings: Settings, token: str, write_lock: threading.Lock, allowed_users: set[str] | None = None) -> Starlette:
    templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
    templates.env.filters.update(text=render_text, dt=fmt_dt, label=label, claim_label=claim_label, first_line=first_line)
    templates.env.globals["closed_label"] = closed_label
    templates.env.globals["asset"] = static_url
    users = allowed_users if allowed_users is not None else settings.ui_users()

    def db():
        return connect(settings.db_path)

    def routine_patterns() -> list[str]:
        """一覧で既定で隠す自動実行の project のパターン。日ごとのまとめの除外（daily-exclude）と同じものを使う。"""
        return daily.read_excludes(settings.daily_exclude_path)

    alert_cache: dict = {"at": 0.0, "jobs": []}

    def job_alerts() -> list[dict]:
        """失敗・遅れているジョブ（ナビの印に使う）。"""
        now = time.monotonic()
        if now - alert_cache["at"] > JOB_ALERT_TTL_SECONDS:
            alert_cache["jobs"] = [j for j in jobs.job_status(settings.log_dir) if j["status"] in ("failed", "stale")]
            alert_cache["at"] = now
        return alert_cache["jobs"]

    def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, {"job_alerts": job_alerts(), **ctx}, status_code=status_code)

    def ui_user(request: Request) -> str:
        return request.headers.get(TS_LOGIN_HEADER, "").strip().lower() or "token"

    def error(request: Request, status: int, detail: str) -> HTMLResponse:
        return render(request, "error.html", status_code=status, status=status, detail=detail)

    async def login(request: Request) -> Response:
        nxt = request.query_params.get("next", "/ui/")
        nxt = nxt if nxt.startswith("/ui/") and not nxt.startswith("//") else "/ui/"
        if request.method == "POST":
            form = parse_qs((await request.body()).decode("utf-8", "replace"))
            given = (form.get("token") or [""])[0].strip()
            if given and hmac.compare_digest(given.encode(), token.encode()):
                resp = RedirectResponse(nxt, status_code=303)
                resp.set_cookie(COOKIE_NAME, session_cookie(token), max_age=COOKIE_MAX_AGE, httponly=True,
                                samesite="strict", secure=is_secure(request))
                return resp
            return render(request, "login.html", status_code=401, next=nxt, failed=True)
        return render(request, "login.html", next=nxt, failed=False)

    async def logout(request: Request) -> Response:
        resp = RedirectResponse("/ui/login", status_code=303)
        resp.delete_cookie(COOKIE_NAME)
        return resp

    async def home(request: Request) -> Response:
        """作業台: 最近の会話の要約・プロジェクト別の未解決・決定・セッション。件数などの状態は /ui/health。"""
        con = db()
        try:
            recent, _ = views.list_sessions(con, hide_projects=routine_patterns(), hide_empty=True)
            recent_episodes = episodes.recent(con, limit=HOME_NOTES)
            decisions, _ = notes.list_notes(con, kind="decision")
            stats = {"sessions": con.execute("SELECT count(*) FROM session").fetchone()[0],
                     "notes": con.execute("SELECT count(*) FROM note").fetchone()[0]}
            return render(
                request, "home.html", recent=recent[:HOME_SESSIONS], episodes=recent_episodes, decisions=decisions[:HOME_DECISIONS],
                open_items=views.open_items_by_project(con, HOME_OPEN_DAYS, HOME_OPEN_PROJECTS, HOME_OPEN_ITEMS), stats=stats)
        finally:
            con.close()

    async def calendar_page(request: Request) -> Response:
        month = request.query_params.get("month", "")
        try:
            first = date.fromisoformat(f"{month}-01") if month else date.today().replace(day=1)
        except ValueError:
            first = date.today().replace(day=1)
        con = db()
        try:
            return render(request, "calendar.html", cal=views.month_calendar(con, first))
        finally:
            con.close()

    async def sessions(request: Request) -> Response:
        q = request.query_params
        con = db()
        try:
            page = max(1, int(q.get("page", "1") or 1)) if q.get("page", "1").isdigit() else 1
            f = {k: q.get(k) or None for k in ("source", "project", "host", "since", "until", "routine")}
            # 定時巡回などの自動実行（daily-exclude の project）と中身の無い会話は既定で隠す。
            # 自動実行は、プロジェクトを選んだときも出す
            hide = None if f["routine"] or f["project"] else routine_patterns()
            rows, total = views.list_sessions(con, page=page, hide_projects=hide, hide_empty=not f["routine"],
                                              **{k: v for k, v in f.items() if k != "routine"})
            return render(request, "sessions.html", rows=rows, total=total, page=page, page_size=views.SESSIONS_PAGE_SIZE,
                          f=f, facets=views.facets(con))
        finally:
            con.close()

    async def session_detail(request: Request) -> Response:
        sid = request.path_params["session_id"]
        q = request.query_params.get("q", "")
        start = int(request.query_params["from"]) if request.query_params.get("from", "").isdigit() else 0
        con = db()
        try:
            v = views.get_session(con, sid, start)
            if v is None:
                return error(request, 404, "セッションが見つかりません")
            return render(request, "session.html", v=v, q=q, terms=query_terms(q))
        finally:
            con.close()

    async def topics_page(request: Request) -> Response:
        from .. import topics

        q = request.query_params
        kind = q.get("kind") if q.get("kind") in topics.KINDS else None
        query = (q.get("q") or "").strip() or None
        con = db()
        try:
            rows = topics.list_topics(con, kind=kind, query=query, limit=TOPICS_PAGE_LIMIT)
            return render(request, "topics.html", rows=rows, kind=kind, tq=query or "", kinds=topics.KINDS, counts=topics.counts(con))
        finally:
            con.close()

    async def topic_page(request: Request) -> Response:
        from .. import topics

        con = db()
        try:
            v = topics.page(con, request.path_params["name"])
            if v is None:
                return error(request, 404, "対象が見つかりません")
            from .. import current

            return render(request, "topic.html", v=v, ego_neighbors=current.EGO_NEIGHBORS,
                          timeline=current.change_chains(con, v["topic"]["id"]), chains_max=current.CHAINS_MAX)
        finally:
            con.close()

    async def search_page(request: Request) -> Response:
        p = request.query_params
        q = (p.get("q") or "").strip()
        mode = p.get("mode") if p.get("mode") in ("auto", "lex", "sem", "hybrid") else "auto"
        filters = Filters(p.get("project") or None, p.get("source") or None, None, p.get("since") or None, p.get("until") or None)
        note, results, used = None, [], mode
        con = db()
        try:
            if q:
                if mode == "auto":
                    used = "hybrid" if embed.has_vectors(con) else "lex"
                try:
                    if used == "lex":
                        results = search(con, q, filters, SEARCH_LIMIT)
                    else:
                        embedder = embed.OllamaEmbedder(settings.ollama_url, settings.embed_model)
                        fn = semantic_search if used == "sem" else hybrid_search

                        def work():
                            # sqlite3 の接続は作ったスレッドでしか使えないので、ワーカースレッドで開き直す
                            worker_con = db()
                            try:
                                return fn(worker_con, embedder, q, filters, SEARCH_LIMIT)
                            finally:
                                worker_con.close()

                        results = await run_in_threadpool(work)
                except embed.EmbedError as exc:
                    used, note = "lex", f"意味検索に届かないので、語彙検索だけで返しました（{exc}）"
                    results = search(con, q, filters, SEARCH_LIMIT)
            summaries = notes.session_summaries(con, [r.session_id for r in results])
            ctx = dict(q=q, mode=mode, used=used, note=note, results=results, summaries=summaries, terms=query_terms(q), f=p,
                       facets=views.facets(con))
            template = "_results.html" if request.headers.get("HX-Request") == "true" else "search.html"
            return render(request, template, **ctx)
        finally:
            con.close()

    async def notes_page(request: Request) -> Response:
        q = request.query_params
        kind = q.get("kind") if q.get("kind") in ("diary", "decision", "memo") else None
        project = q.get("project") or None
        page = int(q["page"]) if q.get("page", "").isdigit() and int(q["page"]) > 0 else 1
        con = db()
        try:
            rows, total = notes.list_notes(con, kind, project, page)
            projects = con.execute(
                "SELECT s.project, count(*) FROM note n JOIN session s ON s.id = n.id WHERE s.project IS NOT NULL"
                " GROUP BY 1 ORDER BY 2 DESC").fetchall()
            return render(request, "notes.html", rows=rows, total=total, page=page, page_size=notes.NOTES_PAGE_SIZE,
                          kind=kind, project=project, projects=[tuple(r) for r in projects])
        finally:
            con.close()

    async def api_topic_graph(request: Request) -> Response:
        """対象のページの関係図（その対象と、一緒に出る対象）。"""
        from .. import current

        con = db()
        try:
            elements = current.topic_graph(con, request.path_params["name"])
            if elements is None:
                return JSONResponse({"error": "topic-not-found"}, status_code=404)
            return JSONResponse({"elements": elements})
        finally:
            con.close()

    async def overview_page(request: Request) -> Response:
        """全体（§5.9 の R6）：プロジェクトと機材の状態、対象の関係図。"""
        from .. import current

        con = db()
        try:
            return render(request, "overview.html", rows=current.status_rows(con), live_days=current.LIVE_DAYS,
                          active_days=current.ACTIVE_DAYS, stalled_days=current.STALLED_DAYS,
                          min_sessions=current.GRAPH_MIN_SESSIONS, min_together=current.GRAPH_MIN_TOGETHER)
        finally:
            con.close()

    async def api_overview(request: Request) -> Response:
        from .. import current

        con = db()
        try:
            return JSONResponse({"elements": current.graph_elements(con), "truncated": False})
        finally:
            con.close()

    async def import_page(request: Request) -> Response:
        account = settings.claude_account_value()
        return render(request, "import.html", account=views.mask_account(account), configured=bool(account),
                      imports=views.recent_imports(settings))

    async def import_upload(request: Request) -> Response:
        """エクスポートの zip を受け取り、自分のアカウントの会話だけを取り込む。他のアカウントの会話は書き出さない。"""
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
                                (LAST_EXPORT_KEY, __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds")))
                    con.commit()
                finally:
                    con.close()
            return out

        try:
            result = await run_in_threadpool(work)
        except ExportError as exc:
            return JSONResponse({"error": "bad-export", "detail": str(exc)}, status_code=400)
        from urllib.parse import unquote

        views.log_import(settings, unquote(request.headers.get("x-filename") or ""), result)
        return JSONResponse(result)

    async def health_page(request: Request) -> Response:
        con = db()
        try:
            return render(request, "health.html", h=views.health(settings, con), hosts=tools._hosts(con),
                          usage=usage.summarize(usage.load(settings, USAGE_DAYS)), usage_days=USAGE_DAYS,
                          last_export=(con.execute("SELECT value FROM meta WHERE key = ?", (LAST_EXPORT_KEY,)).fetchone() or [None])[0])
        finally:
            con.close()

    async def not_found(request: Request, exc: HTTPException) -> Response:
        return error(request, exc.status_code, "ページが見つかりません" if exc.status_code == 404 else str(exc.detail))

    app = Starlette(
        routes=[
            Route("/", home), Route("/login", login, methods=["GET", "POST"]), Route("/logout", logout),
            Route("/sessions", sessions), Route("/sessions/{session_id:path}", session_detail),
            Route("/search", search_page), Route("/topics", topics_page), Route("/topics/{name:path}", topic_page), Route("/notes", notes_page), Route("/calendar", calendar_page),
            Route("/overview", overview_page), Route("/api/graph/overview", api_overview),
            Route("/api/graph/topic/{name:path}", api_topic_graph),
            Route("/import", import_page), Route("/import/claude-ai", import_upload, methods=["POST"]),
            Route("/health", health_page),
            Mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static"),
        ],
        exception_handlers={HTTPException: not_found},
    )
    app.add_middleware(UiAuth, token=token, allowed_users=users)
    return app
