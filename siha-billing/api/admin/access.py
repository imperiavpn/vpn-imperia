"""Login and full-access management for a Telegram Mini App."""
from pathlib import Path
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from api.admin._common import COOKIE_NAME
from core import admin_access as identity
from stores import admin_access as access

router = APIRouter(prefix="/admin", tags=["admin"])
FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


@router.get("/mini")
async def launch_page():
    return HTMLResponse((FRONTEND / "admin_mini.html").read_text(encoding="utf-8"))


@router.post("/api/telegram")
async def login(request: Request):
    try:
        bot_id = identity.admin_bot_id()
    except (OSError, ValueError):
        bot_id = None
    if not bot_id:
        return JSONResponse({"msg": "Вход через Telegram ещё не настроен."}, status_code=503)
    try:
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"initData"}:
            raise ValueError
        user, digest = identity.verify_launch(body["initData"], bot_id, int(time.time()))
    except (ValueError, RecursionError):
        return JSONResponse({"msg": "Откройте Mini App заново в Telegram."}, status_code=401)
    async with request.app.state.db.acquire() as conn:
        session = await access.open_session(conn, user, digest)
    if not session:
        return JSONResponse({"msg": "Нет доступа или вход уже использован."}, status_code=403)
    token, role = session
    response = JSONResponse({"status": "ok", "role": role})
    response.set_cookie(COOKIE_NAME, token, max_age=8 * 3600, httponly=True,
                        secure=True, samesite="strict", path="/admin")
    return response


@router.get("/access")
async def access_page():
    return HTMLResponse((FRONTEND / "admin_access.html").read_text(encoding="utf-8"))


@router.get("/api/access")
async def list_access(request: Request):
    actor = request.state.admin
    return {"self": str(actor.telegram_id) if actor.telegram_id else None,
            "items": await access.members(request.app.state.db)}


@router.post("/api/access")
async def edit_access(request: Request):
    try:
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"telegram_id", "old_role", "role"}:
            raise ValueError
        target = identity.telegram_id(body["telegram_id"])
        async with request.app.state.db.acquire() as conn:
            await access.change(conn, request.state.admin, target, body["old_role"], body["role"])
    except PermissionError:
        return JSONResponse({"msg": "Недостаточно прав или выбран собственный ID."}, status_code=403)
    except ValueError:
        return JSONResponse({"msg": "Проверьте ID и роль. Если доступ менялся, обновите список."}, status_code=422)
    return {"status": "ok"}
