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
from api import admin_app, web
from api.admin import auth as admin_auth
from check_package import check_text


async def render():
    pages = []
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = AsyncMock()
    web.app.state.db = pool
    admin = f"http://{imperia.HOST}:{imperia.WEB_PORT + 1}"
    for app, origin, path in [(web.app, imperia.SITE, "/"),
                              (web.app, imperia.SITE, "/draw"),
                              (admin_app.app, admin, "/admin/login"),
                              (admin_app.app, admin, "/admin")]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=origin) as client:
            with patch.object(web.auth, "read_session", AsyncMock(return_value=1 if path == "/draw" else None)), \
                    patch.object(admin_auth, "_is_authed", return_value=path == "/admin"), \
                    patch.object(admin_auth, "_admin_pwd_hash", "fixture"), \
                    patch.object(web.subscriptions, "catalogue", AsyncMock(return_value=[])):
                response = await client.get(path)
            response.raise_for_status()
            check_text(path, response.text)
            pages.append({"url": origin + path, "html": response.text,
                          "csp": response.headers["content-security-policy"]})
    if offline.denied:
        raise RuntimeError(f"Unexpected attempts while rendering: {dict(offline.denied)}")
    print(json.dumps(pages, ensure_ascii=True))


if __name__ == "__main__":
    asyncio.run(render())
