"""UI の認証（docs/design.md §6.7）。

ブラウザは Bearer トークンを送れないので、次の 2 つで通す。
  1. Tailscale のユーザー識別: tailscale serve が付ける `Tailscale-User-Login` ヘッダが、許可リストにあるユーザー。
     サーバーは 127.0.0.1 だけで待ち受けるので、ヘッダを付けられるのは tailscale serve（と、このマシンのプロセス）だけ。
  2. トークンでのログイン: kioku のトークンを入力すると、トークンから作った署名つきの Cookie（HttpOnly、SameSite=Strict）を出す。
トークンを替えると、Cookie は無効になる。状態を変える要求（POST）には、さらに CSRF の対策をかける。
"""
from __future__ import annotations

import hashlib
import hmac
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

COOKIE_NAME = "kioku_ui"
COOKIE_MAX_AGE = 30 * 24 * 3600
LOGIN_PATH = "/ui/login"
PUBLIC_PREFIXES = ("/ui/login", "/ui/static/")
# fetch から付ける目印。他のサイトのフォームやスクリプトは、これを付けて送れない（CORS の事前確認で止まる）
CSRF_HEADER = "x-kioku-ui"
TS_LOGIN_HEADER = "tailscale-user-login"
LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


def session_cookie(token: str) -> str:
    """トークンから作る Cookie の値。トークンそのものは Cookie に入れない。"""
    return hmac.new(token.encode(), b"kioku-ui-session-v1", hashlib.sha256).hexdigest()


def is_secure(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def same_origin(request: Request) -> bool:
    """Origin（無ければ Referer）のホストが、リクエスト先のホストと同じか。"""
    host = request.headers.get("host", "")
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return False
    return urlsplit(origin).netloc == host


class UiAuth:
    """/ui への要求を、Tailscale のユーザー識別か Cookie で認証する ASGI ミドルウェア。"""

    def __init__(self, app: ASGIApp, token: str, allowed_users: set[str]) -> None:
        self.app = app
        self.cookie = session_cookie(token)
        self.allowed = {u.lower() for u in allowed_users}

    def _authenticated(self, request: Request) -> bool:
        user = request.headers.get(TS_LOGIN_HEADER, "").strip().lower()
        if user and user in self.allowed and (request.client is None or request.client.host in LOOPBACK):
            return True
        given = request.cookies.get(COOKIE_NAME, "")
        return bool(given) and hmac.compare_digest(given, self.cookie)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        if request.method == "POST" and not path.startswith(LOGIN_PATH):
            # CSRF: 同じオリジンから、目印のヘッダ付きで送られた要求だけを通す
            if request.headers.get(CSRF_HEADER) != "1" or not same_origin(request):
                await JSONResponse({"error": "csrf"}, status_code=403)(scope, receive, send)
                return
        if path.startswith(PUBLIC_PREFIXES) or self._authenticated(request):
            await self.app(scope, receive, send)
            return
        if request.headers.get(CSRF_HEADER) == "1" or path.startswith("/ui/api/"):
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
        else:
            await RedirectResponse(f"{LOGIN_PATH}?next={path}", status_code=303)(scope, receive, send)
