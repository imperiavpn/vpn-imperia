"""Private draw profile for an existing VPN Imperia session."""
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from core import auth
from stores import cabinet

router = APIRouter()
PRIVATE = {"Cache-Control": "private, no-store"}
PAGE = Path(__file__).resolve().parents[1] / "frontend" / "draw_profile.html"


@router.get("/draw")
async def page(request: Request):
    if not await auth.read_session(request):
        return HTMLResponse("Войдите в аккаунт VPN Imperia.", status_code=401, headers=PRIVATE)
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers=PRIVATE)


@router.get("/api/draw")
@router.post("/api/draw")
async def account(request: Request):
    user_id = await auth.read_session(request)
    if not user_id:
        return JSONResponse({"msg": "Войдите в аккаунт."}, status_code=401, headers=PRIVATE)
    try:
        if request.method == "POST":
            data = await request.json()
            if not isinstance(data, dict) or set(data) != {"phone"}:
                raise ValueError("Unexpected fields")
        async with request.app.state.db.acquire() as conn:
            customer = await cabinet.account(conn, user_id)
            result = await customer.phone(data["phone"]) if request.method == "POST" else await customer.draw()
    except PermissionError:
        return JSONResponse({"msg": "Доступ закрыт."}, status_code=403, headers=PRIVATE)
    except ValueError:
        return JSONResponse({"msg": "Проверьте номер телефона и аккаунт."}, status_code=422, headers=PRIVATE)
    return JSONResponse(result, headers=PRIVATE)
