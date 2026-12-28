"""Клиенты → Тарифы. Все изменения условий и связей выполняются атомарно."""
import asyncpg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from api.admin._common import _is_authed, _need_login_json, audit_log
from stores import tariffs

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
        async with request.app.state.db.acquire() as conn:
            async with conn.transaction():
                result = await operation(conn, value)
                target = f"plan_id={result['id']}" if "id" in result else "trial"
                await audit_log.log_action(conn, audit_log.admin_who(request), action,
                                           target=target, details=result)
        return {"status": "ok", **result}
    except tariffs.Conflict as exc:
        return error(str(exc), 409)
    except asyncpg.UniqueViolationError:
        return error("Тариф с таким названием уже есть.", 409)
    except asyncpg.ForeignKeyViolationError:
        return error("Есть связанные записи или пул удалён. Обновите список.", 409)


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
