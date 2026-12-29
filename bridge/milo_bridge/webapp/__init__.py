"""Milo web dashboard: aiohttp app factory.

Trust boundary: this serves plain HTTP, no TLS termination. The session
cookie is ``httponly`` + ``samesite=Strict`` but not ``Secure`` (there's no
HTTPS to require) -- login credentials and the session cookie itself are
readable by anything else on the same LAN segment. Same "trusted home
network" assumption as the robot<->brain link (see
common/milo_common/protocol.py); add TLS (e.g. a reverse proxy) if that
assumption stops holding.
"""
from __future__ import annotations

import logging
from pathlib import Path

from aiohttp import web

from .api import register_routes
from .api.auth import SESSION_COOKIE
from .deps import WebDeps
from .session_auth import LoginThrottle, SessionStore

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

_AUTH_ALLOWLIST_PATHS = {"/login", "/api/login"}
_JSON_401_PATHS_PREFIXES = ("/api/",)
_JSON_401_EXACT_PATHS = {"/ws", "/stream/camera"}


async def _index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def _login_page(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "login.html")


@web.middleware
async def _auth_middleware(request: web.Request, handler):
    path = request.path
    if path in _AUTH_ALLOWLIST_PATHS or path.startswith("/static/"):
        return await handler(request)
    token = request.cookies.get(SESSION_COOKIE)
    sessions: SessionStore = request.app["sessions"]
    if token and sessions.is_valid(token):
        return await handler(request)
    if path.startswith(_JSON_401_PATHS_PREFIXES) or path in _JSON_401_EXACT_PATHS:
        return web.json_response({"error": "unauthorized"}, status=401)
    raise web.HTTPSeeOther(location="/login")


_ALWAYS_REVALIDATE_PATHS = {"/", "/login"}


@web.middleware
async def _no_cache_static_middleware(request: web.Request, handler):
    """Force the HTML shell and every /static/ asset to revalidate with the
    server before reuse. aiohttp's static/FileResponse handlers already set
    ETag/Last-Modified, so a revalidation is a cheap 304 — but with no
    Cache-Control header at all, browsers apply their own heuristic
    freshness lifetime and can keep serving a fully stale JS module
    (importing a since-deleted panel file from a prior deploy) with no
    server round trip and no visible error, silently blanking the page.
    `no-cache` still lets the browser cache the body; it just can't skip
    asking first."""
    resp = await handler(request)
    if request.path in _ALWAYS_REVALIDATE_PATHS or request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@web.middleware
async def _json_error_middleware(request: web.Request, handler):
    """Return JSON errors for /api/* requests instead of aiohttp's HTML pages."""
    if not request.path.startswith("/api/"):
        return await handler(request)
    try:
        return await handler(request)
    except web.HTTPException as exc:
        return web.json_response({"error": exc.reason}, status=exc.status)
    except Exception:
        log.exception("unhandled error in %s %s", request.method, request.path)
        return web.json_response({"error": "internal error"}, status=500)


def _add_update_service(app: web.Application, deps: WebDeps) -> None:
    from ..update import UpdateService
    from .ws import _broadcast_owner

    service = UpdateService(deps, on_change=lambda: _broadcast_owner(app))
    service.host.discard_request()  # one from before this start is stale
    app["update"] = service

    async def close(_app: web.Application) -> None:
        await service.close()

    app.on_cleanup.append(close)


def create_app(deps: WebDeps) -> web.Application:
    app = web.Application(
        client_max_size=2 * 1024 * 1024,
        middlewares=[_auth_middleware, _no_cache_static_middleware, _json_error_middleware],
    )
    app["deps"] = deps
    app["ws_clients"] = set()
    app["sessions"] = SessionStore()
    app["login_throttle"] = LoginThrottle()
    register_routes(app)
    from .ws import register_ws
    register_ws(app)
    _add_update_service(app, deps)
    if deps.robot_server is not None:
        # Pairing also ends without a button press (paired, timed out, too
        # many wrong PINs); tell every open dashboard.
        from .ws import broadcast_json
        deps.robot_server.pairing.on_change = (
            lambda on: broadcast_json(app, {"t": "pairing", "on": on})
        )
    if deps.log_buffer is not None:
        from .ws import broadcast_json
        deps.log_buffer.on_line = lambda line: broadcast_json(app, {"t": "log", "line": line})
    app.router.add_get("/", _index)
    app.router.add_get("/login", _login_page)
    app.router.add_static("/static", STATIC_DIR)
    return app
