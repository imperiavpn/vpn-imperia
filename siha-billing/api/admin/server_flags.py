"""admin/server_flags.py — управление списком ФЛАГОВ (клиентских имён карточек серверов).

Владелец ведёт список (добавить/изменить/удалить) в админке; нода тянет его с мастера
(`/api/node/server-flags`) при поднятии и показывает номерами — выбранное становится
`display_name` карточки через enroll-exit. Чистое — `stores/server_flags.py` (тест=бой).
"""
from __future__ import annotations

from fastapi import APIRouter, Request

from api.admin._common import _is_authed, _need_login_json, audit_log
from stores import server_flags as sf

router = APIRouter(prefix="/admin", tags=["admin"])


def _int(v, default=0) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


@router.get("/api/server-flags")
async def api_server_flags_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await sf.list_flags(conn)
    return {"status": "ok", "items": items}


@router.post("/api/server-flags/save")
async def api_server_flags_save(request: Request):
    """Создать (без id) или изменить (с id) флаг. label — эмодзи+страна, напр. «🇳🇱 Нидерланды»."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    label = sf.normalize_label(data.get("label"))
    if not label:
        return {"status": "error", "msg": "Пустая метка флага"}
    sort_order = _int(data.get("sort_order"), 0)
    fid = data.get("id")
    async with request.app.state.db.acquire() as conn:
        if fid:
            await sf.update_flag(conn, _int(fid), label, sort_order)
        else:
            fid = await sf.add_flag(conn, label, sort_order)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "server_flag.save",
            target=f"id={fid}", details={"label": label})
    return {"status": "ok", "id": fid}


@router.post("/api/server-flags/delete")
async def api_server_flags_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    fid = _int(data.get("id"), 0)
    if fid <= 0:
        return {"status": "error", "msg": "Неверный id"}
    async with request.app.state.db.acquire() as conn:
        await sf.delete_flag(conn, fid)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "server_flag.delete",
            target=f"id={fid}", details={})
    return {"status": "ok"}
