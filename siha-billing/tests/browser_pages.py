"""Render synthetic ASGI responses for the browser check. No listening socket."""
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.update(IMPERIA_PROFILE="test", IMPERIA_PROCESS="simulate")
from core import imperia, offline

offline.install(isolated=True)
import httpx
from api import admin_app, public, web
from core.admin_access import FULL, READ_ONLY, Principal
from check_package import check_text


async def render():
    pages = []
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = AsyncMock()
    web.app.state.db = pool
    admin = f"http://{imperia.HOST}:{imperia.WEB_PORT + 1}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=imperia.SITE) as client:
        assets = {}
        for file in public.ASSETS:
            response = await client.get("/assets/" + file)
            response.raise_for_status()
            assets["/assets/" + file] = {"contentType": response.headers["content-type"], "body": response.text}
    public_pages = [(web.app, imperia.SITE, "/" + key) for key in public.PAGES]
    public_pages.append((web.app, imperia.SITE, "/login?mini"))
    public_pages.extend((web.app, imperia.SITE, path) for path in (
        "/login?settings", "/login?settings&tariff=demo-90&devices=5", "/cabinet?guest",
        "/login?ref=bbbb0000-0000-4000-8000-000000000001", "/cabinet?ref=bbbb0000-0000-4000-8000-000000000001", "/cabinet?locked",
        "/cabinet?new", "/cabinet?paid", "/cabinet?covered", "/cabinet?tariff=12&devices=5", "/cabinet?expired",
    ))
    public_pages.append((web.app, imperia.SITE, "/pricing?tariff=demo-90&devices=5"))
    for app, origin, path in [*public_pages,
                              (web.app, imperia.SITE, "/draw"),
                              (admin_app.app, admin, "/admin/login"),
                              (admin_app.app, admin, "/admin/mini"),
                              (admin_app.app, admin, "/admin/mini?viewer"),
                              (admin_app.app, admin, "/admin/access"),
                              (admin_app.app, admin, "/admin?viewer"),
                              (admin_app.app, admin, "/admin")]:
        actor = Principal(123, READ_ONLY if path == "/admin?viewer" else FULL)
        if path == "/admin/login":
            actor = None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=origin) as client:
            with patch.object(web.auth, "read_session", AsyncMock(return_value=1 if path == "/draw" else None)), \
                    patch.object(admin_app, "principal", AsyncMock(return_value=actor)), \
                    patch.object(public.subscriptions, "catalogue", AsyncMock(return_value=[])):
                response = await client.get(path)
            response.raise_for_status()
            check_text(path, response.text)
            pages.append({"url": origin + path, "html": response.text,
                          "csp": response.headers["content-security-policy"]})
    if offline.denied:
        raise RuntimeError(f"Unexpected attempts while rendering: {dict(offline.denied)}")
    print(json.dumps({"pages": pages, "assets": assets}, ensure_ascii=True))


if __name__ == "__main__":
    asyncio.run(render())
