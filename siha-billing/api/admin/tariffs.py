"""Клиенты → Тарифы. Все изменения условий и связей выполняются атомарно."""
import asyncio
import logging
from uuid import UUID
from typing import Literal

import asyncpg
from pydantic import Field, model_validator
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from api.admin._common import _is_authed, _need_login_json, audit_log
from stores import tariffs, subscriptions

log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/api/plans", tags=["plans"])

FIELDS = {
    "name": "Укажите название тарифа до 100 символов.",
    "description": "Укажите описание до 10 000 символов.",
    "base_tickets": "Количество билетов должно быть целым числом от нуля.",
    "sort_order": "Порядок сортировки должен быть целым числом.",
    "duration_days": "Укажите срок от одного дня.",
    "data_quota_gb": "Укажите лимит от 0 до 2 147 483 647 ГБ с точностью до сотых.",
    "device_limit": "Укажите лимит от одного устройства.",
    "devices": "Количество устройств должно быть целым числом от одного.",
    "price": "Укажите цену от 0 до 9 999 999 999,99 ₽ с точностью до копейки.",
    "pool_ids": "Проверьте выбранные пулы.",
    "upgrade_proration_unit": "Выберите расчёт по часам, дням или секундам.",
    "upgrade_proration_rounding": "Выберите правило округления доплаты.",
    "order_ttl_minutes": "Срок заказа задаётся целым числом минут больше нуля.",
    "referral_percent": "Укажите процент от 0 до 100 с точностью до сотых.",
    "ticket_step": "Шаг билетов должен быть больше нуля.",
    "hwid_delete_cooldown_minutes": "Блокировка после удаления задаётся в минутах от 0 до 525600.",
    "promo_cooldown_seconds": "Интервал промокодов задаётся в секундах от нуля.",
    "tiers": "Укажите хотя бы один вариант цены.",
}


def error(message, status=400):
    return JSONResponse({"status": "error", "msg": message}, status_code=status)


@router.get("")
async def list_plans(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            return {"status": "ok", **await tariffs.catalog(conn)}


async def change(request, data, model, operation, action):
    if not _is_authed(request):
        return _need_login_json()
    try:
        value = model.model_validate(data)
    except ValidationError as exc:
        issue = exc.errors(include_input=False)[0]
        if issue["type"] == "value_error":
            return error(str(issue["ctx"]["error"]))
        field = next((part for part in reversed(issue["loc"]) if part in FIELDS), None)
        return error(FIELDS.get(field, "Проверьте поля формы и обновите страницу."))
    try:
        async with asyncio.timeout(10), request.app.state.db.acquire() as conn:
            async with conn.transaction():
                result = await operation(conn, value)
                target = f"plan_id={result['id']}" if "id" in result else (
                    "billing_settings" if "settings" in result else "trial")
                await subscriptions.audit(conn,audit_log.admin_who(request),action,target,result)
        return {"status": "ok", **result}
    except tariffs.Conflict as exc:
        return error(str(exc), 409)
    except asyncpg.UniqueViolationError:
        return error("Тариф с таким названием уже есть.", 409)
    except asyncpg.ForeignKeyViolationError:
        return error("Есть связанные записи или пул удалён. Обновите список.", 409)
    except Exception as exc:
        log.error("settings action=%s cause=%s",action,type(exc).__name__)
        return error("Сохранение не подтверждено. Обновите страницу.",503)


@router.post("/save")
async def save_plan(request: Request, data: dict):
    return await change(request, data, tariffs.Plan, tariffs.save,
                        "plan.update" if data.get("id") is not None else "plan.add")


@router.post("/toggle")
async def toggle_plan(request: Request, data: dict):
    return await change(request, data, tariffs.PlanID, tariffs.toggle, "plan.toggle")


@router.post("/delete")
async def delete_plan(request: Request, data: dict):
    return await change(request, data, tariffs.PlanID, tariffs.delete, "plan.delete")


@router.post("/trial")
async def save_trial(request: Request, data: dict):
    return await change(request, data, tariffs.Trial, tariffs.save_trial, "plan.trial")


@router.post("/settings")
async def save_settings(request: Request, data: dict):
    return await change(request,data,tariffs.Settings,tariffs.save_settings,"billing.settings")


class Action(tariffs.Input):
    uid: int = Field(strict=True,gt=0,le=9223372036854775807)
    operation: Literal["grant","renew","trial","quote","upgrade","down","cancel_down"]
    request_id: UUID
    sid: tariffs.Positive | None = None
    plan_id: tariffs.Positive | None = None
    tier: tariffs.Positive | None = None
    revision: tariffs.Positive | None = None
    keep: list[str] | None = None

    @model_validator(mode="after")
    def check_request(self):
        if self.operation in ("grant","trial"):
            if self.sid or (self.operation=="grant" and not self.plan_id):
                raise ValueError("Неверный тариф")
        elif not self.sid or not self.revision:
            raise ValueError("Выберите подписку")
        if self.operation in ("upgrade","down","quote","grant") and not self.tier:
            raise ValueError("Укажите лимит")
        return self


@router.get("/subscriptions/{uid}")
async def subscriptions_for_user(request: Request, uid: int):
    if not _is_authed(request):
        return _need_login_json()
    try:
        async with asyncio.timeout(8),request.app.state.db.acquire() as conn:
            return {"status":"ok",**await subscriptions.overview(conn,uid)}
    except subscriptions.Invalid as exc:
        return error(str(exc),404)
    except Exception as exc:
        log.error("subscription list failed cause=%s",type(exc).__name__)
        return error("Не удалось загрузить подписки.",503)


@router.post("/subscriptions")
async def subscription_action(request: Request, data: dict):
    if not _is_authed(request):
        return _need_login_json()
    try:
        action = Action.model_validate(data)
    except ValidationError:
        return error("Проверьте пользователя, тариф, тир и подписку.")
    try:
        async with asyncio.timeout(12),request.app.state.db.acquire() as conn:
            if action.operation == "quote":
                result = await subscriptions.quote(conn,action.uid,action.sid,action.tier)
            else:
                result = await subscriptions.execute(conn,actor=audit_log.admin_who(request),
                                                     **action.model_dump())
        return {"status":"ok","result":result}
    except subscriptions.Invalid as exc:
        return error(str(exc),409)
    except (asyncpg.UniqueViolationError,asyncpg.ForeignKeyViolationError):
        log.warning("subscription conflict uid=%s op=%s",action.uid,action.operation)
        return error("Данные изменились. Обновите список подписок.",409)
    except Exception as exc:
        log.error("subscription request=%s op=%s cause=%s",action.request_id,action.operation,
                  type(exc).__name__)
        return error("Не удалось подтвердить результат. Обновите список перед повтором.",503)


class SlotSettings(tariffs.Input):
    version: int = Field(ge=1)
    slot_ip_limit: int = Field(ge=1,le=100)
    slot_rotate_hours: int = Field(ge=1,le=8760)
    slot_force_hours: int = Field(ge=1,le=8760)
    slot_profile_hours: int = Field(ge=1,le=168)
    template_minutes: int = Field(ge=1,le=1440)
    traffic_seconds: int = Field(ge=15,le=3600)

    @model_validator(mode="after")
    def order(self):
        if not self.slot_profile_hours <= self.slot_rotate_hours < self.slot_force_hours:
            raise ValueError("Интервал обновления ≤ плановая ротация < принудительная ротация.")
        return self


@router.get("/slots/state")
async def slot_status(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with asyncio.timeout(5),request.app.state.db.acquire() as c:
        config=await c.fetchrow("""
          SELECT slot_revision AS version,slot_ip_limit,slot_rotate_hours,slot_force_hours,
                 slot_profile_hours,template_minutes,traffic_seconds FROM billing_settings WHERE id=1
        """)
        health=await c.fetchrow("""
          SELECT coalesce(updated_at>now()-interval '15 seconds',false) healthy,last_error
          FROM subscription_worker_heartbeat WHERE id=1
        """)
        nodes=await c.fetch("""
          SELECT x.id,y.checked_at,y.error,y.traffic_error,y.requested_at IS NOT NULL pending,
              count(t.inbound_id) templates FROM servers x
          LEFT JOIN subscription_node_sync y ON y.server_id=x.id
          LEFT JOIN node_outbound_templates t ON t.server_id=x.id
          WHERE x.is_active GROUP BY x.id,y.server_id ORDER BY x.id
        """)
    return {"status":"ok","settings":dict(config),"worker":dict(health),"nodes":[dict(x) for x in nodes]}


@router.post("/slots/settings")
async def slot_settings(request: Request,data: dict):
    async def save(c,p):
        old=await c.fetchrow("SELECT slot_ip_limit,slot_force_hours FROM billing_settings WHERE id=1 FOR UPDATE")
        result=await c.fetchval("""
          UPDATE billing_settings SET slot_ip_limit=$2,slot_rotate_hours=$3,slot_force_hours=$4,
          slot_profile_hours=$5,template_minutes=$6,traffic_seconds=$7,slot_revision=slot_revision+1,
          updated_at=now() WHERE id=1 AND slot_revision=$1 RETURNING slot_revision
        """,p.version,p.slot_ip_limit,p.slot_rotate_hours,p.slot_force_hours,p.slot_profile_hours,
             p.template_minutes,p.traffic_seconds)
        if not result:
            raise tariffs.Conflict("Параметры уже изменены. Обновите страницу.")
        if tuple(old)!=(p.slot_ip_limit,p.slot_force_hours):
            await c.execute("""UPDATE subscription_slot_nodes n SET due_at=now(),ticket=ticket+1
                 FROM subscription_slots z WHERE n.slot_id=z.id AND z.revoked_at IS NULL""")
        return {"settings":dict(p.model_dump(),version=result)}
    return await change(request,data,SlotSettings,save,"subscription.settings")


@router.post("/slots/refresh")
async def slot_refresh(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with asyncio.timeout(5),request.app.state.db.acquire() as c,c.transaction():
        targets=await c.fetch("""
          INSERT INTO subscription_node_sync(server_id,requested_at) SELECT id,now() FROM servers WHERE is_active
          ON CONFLICT(server_id) DO UPDATE SET requested_at=now() RETURNING server_id
        """)
        await subscriptions.audit(c,audit_log.admin_who(request),"subscription.templates","nodes",
                                  {"ids":[r[0] for r in targets]})
        return {"status":"ok","queued":len(targets)}


@router.post("/slots/rotate")
async def slot_rotate(request: Request,data: dict):
    if not _is_authed(request):
        return _need_login_json()
    from stores import slots
    try:
        async with asyncio.timeout(7),request.app.state.db.acquire() as c:
            slot=int(data["slot"]) if data.get("slot") is not None else None
            if slot is None and data.get("all") is not True:
                raise ValueError
            count=await slots.rotate(c,int(data["uid"]),int(data["sid"]),audit_log.admin_who(request),
                                     slot=slot,expected=int(data["generation"]) if slot else None)
            return {"status":"ok","count":count}
    except (ValueError,TypeError,KeyError):
        return error("Проверьте устройство и обновите список.",409)
