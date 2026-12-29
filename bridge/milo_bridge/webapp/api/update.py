"""The Update button: what is installed, what is newest, and starting it."""
from __future__ import annotations

from aiohttp import web


async def get_update(request: web.Request) -> web.Response:
    return web.json_response(await request.app["update"].info())


async def post_start(request: web.Request) -> web.Response:
    body = await request.json()
    # Only who is asking and that they confirmed: the updater picks the version.
    result = await request.app["update"].start(
        str(body.get("client", "")), confirm=body.get("confirm") is True)
    return web.json_response(result)


def register(app: web.Application) -> None:
    app.router.add_get("/api/update", get_update)
    app.router.add_post("/api/update/start", post_start)
