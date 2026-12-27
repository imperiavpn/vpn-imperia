"""admin/conn_templates.py — «Шаблоны подключений» (эпик ноя-2026).

Шаблон = универсальный inbound-блоб (payload для `POST /panel/api/inbounds/add`),
который мастер отдаёт ноде, а нода создаёт как инбаунд через 3x-ui API. Плюс
пер-шаблон fp-конструктор (грид OS/app→fp с весами) и ОДНА глобальная fallback-строка
fp-правил для инбаундов БЕЗ маркера @tpl (уже выданные подписки).

HTTP + БД здесь; вся логика (валидация блоба, парс/матч fp, round-robin) — чистая в
`stores.conn_templates` (тест=бой). Правки fp-правил подхватываются sihaweb по его
in-process TTL (30с) — отдельный процесс, прямой инвалидации кэша отсюда нет.
"""
from __future__ import annotations

from fastapi import APIRouter, Request

from api.admin._common import (
    _is_authed,
    _need_login_json,
    audit_log,
    log,
)
from stores import conn_templates as ct

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/api/conn-templates")
async def api_conn_templates_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await ct.list_templates(conn)
        fallback = await ct.get_fallback(conn)
    # fp_rules отдаём как есть (строка JSON) — грид на фронте сам распарсит.
    return {"status": "ok", "items": items,
            "fallback_fp_rules": fallback.get("fp_rules_json") or ""}


@router.post("/api/conn-template/save")
async def api_conn_template_save(request: Request):
    """Создать/обновить шаблон. Валидируем inbound_json (JSON-объект, protocol+port) и
    fp_rules_json (парсится в правила). Пустой fp_rules допустим (fp не трогаем)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    name = (data.get("name") or "").strip()
    if not name:
        return {"status": "error", "msg": "Укажите имя шаблона"}
    ok, err, _spec = ct.validate_inbound_json(data.get("inbound_json") or "")
    if not ok:
        return {"status": "error", "msg": f"Блоб инбаунда: {err}"}
    # fp_rules — опциональны; если заданы, проверим что парсятся (иначе предупредим).
    fp_raw = data.get("fp_rules_json") or ""
    if fp_raw.strip() and not ct.parse_fp_rules(fp_raw):
        return {"status": "error", "msg": "fp-правила не распознаны (ожидается список "
                "{os, app, fp:[[имя,вес]]})"}
    # client_stream_json — правка подключения ШАБЛОНА (применяется к инбаундам по @tpl).
    # Пусто = нет правки; иначе JSON-объект streamSettings.
    cs_ok, cs_err, cs_norm = ct.validate_client_stream_json(data.get("client_stream_json") or "")
    if not cs_ok:
        return {"status": "error", "msg": f"Правка подключения: {cs_err}"}
    async with request.app.state.db.acquire() as conn:
        tid = await ct.save_template(conn, {
            "id": data.get("id"),
            "name": name,
            "enabled": bool(data.get("enabled", True)),
            "inbound_json": data.get("inbound_json") or "",
            "fp_rules_json": fp_raw,
            "client_stream_json": cs_norm,
            "sort_order": data.get("sort_order") or 0,
        })
        # Правка подключения шаблона меняет рендер /sub → мягкий флаш (serve-stale).
        if cs_norm or data.get("id"):
            try:
                from stores import inbound_overrides_store as _iob
                await _iob.invalidate_subscription_caches(conn)
            except Exception as e:                       # noqa: BLE001 — фон-флаш не критичен
                log.debug("conn_template save: sub cache flush failed: %s", e)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "conn_template.save",
            target=f"id={tid}", details={"name": name[:64],
                                         "enabled": bool(data.get("enabled", True))})
    return {"status": "ok", "id": tid}


@router.post("/api/conn-template/toggle")
async def api_conn_template_toggle(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        tid = int(data.get("id"))
    except (TypeError, ValueError):
        return {"status": "error", "msg": "Неверный id"}
    enabled = bool(data.get("enabled"))
    async with request.app.state.db.acquire() as conn:
        await ct.set_enabled(conn, tid, enabled)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "conn_template.toggle",
            target=f"id={tid}", details={"enabled": enabled})
    return {"status": "ok"}


@router.post("/api/conn-template/delete")
async def api_conn_template_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        tid = int(data.get("id"))
    except (TypeError, ValueError):
        return {"status": "error", "msg": "Неверный id"}
    async with request.app.state.db.acquire() as conn:
        await ct.delete_template(conn, tid)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "conn_template.delete",
            target=f"id={tid}")
    log.info("conn_template deleted id=%s", tid)
    return {"status": "ok"}


@router.post("/api/conn-template/fallback")
async def api_conn_template_fallback(request: Request):
    """Сохранить ГЛОБАЛЬНЫЕ fp-правила (fallback для инбаундов без маркера @tpl)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    fp_raw = data.get("fp_rules_json") or ""
    if fp_raw.strip() and not ct.parse_fp_rules(fp_raw):
        return {"status": "error", "msg": "fp-правила не распознаны"}
    async with request.app.state.db.acquire() as conn:
        await ct.save_fallback(conn, fp_raw)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "conn_template.fallback_save")
    return {"status": "ok"}
