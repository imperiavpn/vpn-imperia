"""Local administration of subscription billing. No provider actions."""
import asyncio
from base64 import b64encode
from datetime import UTC, datetime
import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.admin._common import _is_authed, _need_login_json
from core.admin_access import READ_ONLY
from core.billing import Promo, Rules, integer, normalize_code
from core.draw_export import export_pair
from core.draws import Policy
from core.simulation import Simulator
from stores import draws
from stores import subscription_billing as billing

router = APIRouter(prefix="/admin/api/config", tags=["admin"])


@router.get("/billing")
async def overview(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn, conn.transaction():
        settings = await billing.rules(conn, lock=True)
        campaigns = await draws.campaigns(conn)
        return {"rules": settings, "draws": campaigns,
                "promos": await billing.promos(conn)}


@router.get("/payments")
async def payments(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    rows = await request.app.state.db.fetch(
        """SELECT p.payment_id, p.received_at, p.order_id, p.result, c.operation,
                  imperia_account(c.user_id)::text AS user_id, p.amount_kopecks::text, c.discount_kopecks::text,
                  c.referral_kopecks::text
           FROM subscription_payments p JOIN subscription_checkouts c USING(order_id)
           ORDER BY p.received_at DESC, p.payment_id LIMIT 100"""
    )
    if request.state.admin.role == READ_ONLY:
        fields = ("received_at", "result", "user_id", "amount_kopecks")
        return {"items": [{key: row[key] for key in fields} for row in rows]}
    return {"items": [dict(row) for row in rows]}


@router.post("/billing")
async def configure(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json()
        policy = None
        if isinstance(data, dict) and "tickets" in data:
            options = data.pop("tickets")
            if (not data.get("active_draw") or not isinstance(options, dict)
                    or set(options) != {"extra_enabled", "step_kopecks"}):
                raise ValueError("Invalid policy")
            policy = Policy(**options)
        if not isinstance(data, dict) or set(data) != {
            "threshold_kopecks", "bonus_kopecks", "rate_bps", "active_draw", "allow_referral",
        }:
            raise ValueError("Missing or unexpected fields")
        settings = Rules(**data)
    except ValueError:
        return JSONResponse({"msg": "Проверьте суммы, процент и код розыгрыша."}, status_code=422)
    async with request.app.state.db.acquire() as conn:
        if policy:
            await billing.save_rules(conn, settings, policy)
        else:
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


async def _campaign(request: Request) -> str:
    data = await request.json()
    if not isinstance(data, dict) or set(data) != {"code"}:
        raise ValueError("Invalid campaign")
    return normalize_code(data["code"])


@router.post("/draw-export")
async def export_draw(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        code = await _campaign(request)
        batches = await draws.snapshot(request.app.state.db, code)
        csv_bytes, xlsx = await asyncio.to_thread(export_pair, batches)
    except ValueError:
        return JSONResponse({"msg": "Нужно от 1 до 1 048 576 билетов у участников с телефоном."}, status_code=422)
    return JSONResponse({"code": code, "tickets": sum(b.count for b in batches),
                         "csv": b64encode(csv_bytes).decode(), "xlsx": b64encode(xlsx).decode()},
                        headers={"Cache-Control": "private, no-store"})


@router.post("/draw-remind")
async def remind_draw(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        code = await _campaign(request)
        async with request.app.state.db.acquire() as conn:
            result = await draws.remind(conn, code, Simulator().telegram)
    except ValueError:
        return JSONResponse({"msg": "Розыгрыш не активен. Обновите страницу."}, status_code=422)
    return {"simulated": True, **result}


@router.post("/draw-phone")
async def support_phone(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json()
        if (not isinstance(data, dict) or set(data) != {"user_id", "case", "phone"}
                or not all(isinstance(data[k], str) and re.fullmatch("[1-9][0-9]{0,18}", data[k])
                           for k in ("user_id", "case")) or max(int(data["user_id"]), int(data["case"])) >= 2**63):
            raise ValueError("Invalid request")
        async with request.app.state.db.acquire() as conn, conn.transaction():
            if not await conn.fetchval(
                """SELECT true FROM support_sessions s JOIN support_threads t ON t.id=s.thread_id
                   WHERE s.id=$1 AND t.user_id=$2 AND t.status='open'
                   AND s.status IN ('unassigned','assigned') FOR UPDATE OF t""",
                int(data["case"]), int(data["user_id"]),
            ):
                raise ValueError("Invalid case")
            await draws.save_phone(conn, int(data["user_id"]), data["phone"], support_case=int(data["case"]))
    except ValueError:
        return JSONResponse({"msg": "Проверьте ID аккаунта, номер обращения и телефон."}, status_code=422)
    return {"status": "ok"}


@router.get("/tariff-tickets")
async def tariff_tickets(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    items = await request.app.state.db.fetch(
        """SELECT id::text, name, duration_days, is_active, base_tickets
           FROM tariffs WHERE NOT is_trial AND NOT superseded ORDER BY is_active DESC, duration_days, tariffs.id"""
    )
    return {"items": [dict(row) for row in items]}


@router.post("/tariff-tickets")
async def change_tickets(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json()
        if (not isinstance(data, dict) or set(data) != {"id", "base_tickets"}
                or not isinstance(data["id"], str) or not re.fullmatch("[1-9][0-9]{0,18}", data["id"])):
            raise ValueError("Invalid tariff")
        tariff_id = int(data["id"])
        integer(tariff_id, 1, 2**63 - 1)
        integer(data["base_tickets"], 0, 2**31 - 1)
        if not await request.app.state.db.fetchval(
            "UPDATE tariffs SET base_tickets=$2 WHERE id=$1 AND NOT is_trial AND NOT superseded RETURNING true",
            tariff_id, data["base_tickets"],
        ):
            raise ValueError("Unknown tariff")
    except ValueError:
        return JSONResponse({"msg": "Проверьте тариф и число билетов."}, status_code=422)
    return {"status": "ok"}
