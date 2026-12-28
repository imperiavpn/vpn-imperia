"""Subscription and local configuration controls."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from core.subscriptions import TrialSettings
from core.device_access import Policy
from stores import fleet, subscriptions, subscription_devices

from api.admin._common import _is_authed, _need_login_json
from stores import config_files

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/api/config/device-policy")
async def read_device_policy(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    return await subscription_devices.policy(request.app.state.db)


@router.post("/api/config/device-policy")
async def save_device_policy(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"ttl_hours", "update_hours"}:
            raise ValueError("Invalid policy")
        settings = Policy(**data)
    except ValueError:
        return JSONResponse({"msg": "Укажите целые часы от 1 до 72."}, status_code=422)
    await subscription_devices.set_policy(request.app.state.db, settings)
    return settings


@router.get("/api/config/trial")
async def read_trial(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    db = request.app.state.db
    key, settings = await subscriptions.trial_settings(db)
    pools = await db.fetchval(
        "SELECT ARRAY(SELECT pool_id FROM imperia_tariff_pools WHERE tariff_id=$1 ORDER BY position)", key,
    )
    return {"status": "ok", "trial": settings, "pool_ids": pools}


@router.post("/api/config/trial")
async def save_trial(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json()
        ids = data.pop("pool_ids", None) if isinstance(data, dict) else None
        if ids is not None and (not isinstance(ids, list) or len(ids) > 100 or
                                any(type(i) is not int or not 0 < i < 2**63 for i in ids)):
            raise ValueError("Invalid trial pools")
        if not isinstance(data, dict) or set(data) != {"enabled", "duration_days", "price_kopecks", "base_tickets"}:
            raise ValueError("Incomplete trial settings")
        settings = TrialSettings(**data)
    except ValueError:
        return JSONResponse({"status": "error", "msg": "Проверьте срок, цену и число билетов."},
                            status_code=422)
    try:
        async with request.app.state.db.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(604183, 3)")
            if ids is None:
                ids = await conn.fetchval(
                    """SELECT ARRAY(SELECT pool_id FROM imperia_tariff_pools WHERE tariff_id=(
                       SELECT max(id) FROM tariffs WHERE is_trial) ORDER BY position)"""
                )
            key = await subscriptions.configure_trial(conn, settings)
            await fleet.bind(conn, key, ids)
    except ValueError:
        return JSONResponse({"msg": "Проверьте пулы."}, status_code=422)
    return {"status": "ok", "trial": settings, "pool_ids": ids}


@router.get("/api/config/files")
async def api_config_files(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    return {"status": "ok", "files": config_files.list_files()}

@router.get("/api/config/file")
async def api_config_file_read(request: Request, name: str):
    if not _is_authed(request):
        return _need_login_json()
    try:
        return {"status": "ok", "content": config_files.read_file(name)}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/config/file/save")
async def api_config_file_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        # save_file_and_invalidate — публикует Redis-invalidate для
        # business_settings.json, чтобы все процессы hot-reload'нулись.
        res = await config_files.save_file_and_invalidate(
            data["name"], data.get("content", "")
        )
        return {"status": "ok", **res}
    except Exception as e:
        return {"status": "error", "msg": str(e)}
