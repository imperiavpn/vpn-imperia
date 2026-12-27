"""Local administration of subscription billing. No provider actions."""
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.admin._common import _is_authed, _need_login_json
from core.billing import Promo, Rules
from stores import subscription_billing as billing

router = APIRouter(prefix="/admin/api/config", tags=["admin"])


@router.get("/billing")
async def overview(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn, conn.transaction():
        settings = await billing.rules(conn, lock=True)
        draws = await conn.fetch("SELECT code, allow_referral FROM draw_policies ORDER BY code")
        return {"rules": settings, "draws": [dict(row) for row in draws],
                "promos": await billing.promos(conn)}


@router.get("/payments")
async def payments(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    rows = await request.app.state.db.fetch(
        """SELECT p.payment_id, p.received_at, p.order_id, p.result, c.operation,
                  c.user_id::text, p.amount_kopecks::text, c.discount_kopecks::text,
                  c.referral_kopecks::text
           FROM subscription_payments p JOIN subscription_checkouts c USING(order_id)
           ORDER BY p.received_at DESC, p.payment_id LIMIT 100"""
    )
    return {"items": [dict(row) for row in rows]}


@router.post("/billing")
async def configure(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {
            "threshold_kopecks", "bonus_kopecks", "rate_bps", "active_draw", "allow_referral",
        }:
            raise ValueError("Missing or unexpected fields")
        settings = Rules(**data)
    except ValueError:
        return JSONResponse({"msg": "Проверьте суммы, процент и код розыгрыша."}, status_code=422)
    async with request.app.state.db.acquire() as conn:
        await billing.save_rules(conn, settings)
    return {"rules": settings}


@router.post("/promos")
async def change_promo(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("Expected promo")
        if set(data) == {"disable"}:
            await billing.disable_promo(request.app.state.db, data["disable"])
        else:
            if (set(data) != {"code", "kind", "value", "max_uses", "expires_at"}
                    or not isinstance(data["expires_at"], str)):
                raise ValueError("Missing or unexpected fields")
            data["expires_at"] = datetime.fromisoformat(data["expires_at"])
            await billing.issue_promo(request.app.state.db, Promo(**data), datetime.now(UTC))
    except ValueError:
        return JSONResponse({"msg": "Проверьте код, срок, скидку и лимит. Код должен быть уникальным."},
                            status_code=422)
    return {"status": "ok"}
