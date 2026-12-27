"""admin/debug_keys.py — «ничейные» DEBUG-ключи для проверки выдачи /sub.

Позволяет из админки создать ключ (реальное устройство под выбранным тарифом,
провижен на серверах, но is_debug=TRUE → без биллинга/истечения/IP-лимита/
HWID-замка), затем:
  • curl'ом с нужным User-Agent прочитать конфиг, который отдаёт /sub разным
    клиентам (INCY/HAPP/v2raytun/generic);
  • посмотреть app-link (deeplink+QR) под выбранное приложение+ОС с тумблером
    крипто/обычная ссылка (не трогая боевые флаги APP_LINK_*).

DEBUG-ключи помечаются в Redis-set (sub_cache.mark_debug_device) — /sub читает
его рано и освобождает такие ключи от HWID-enforce и IP-лимита.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Request

from api.admin._common import (
    _is_authed,
    _need_login_json,
    config,
    device_service,
    log,
    sub_cache,
    users_store,
)
from core import app_links
from panel import xray_json

router = APIRouter(prefix="/admin", tags=["admin"])


def _sub_url_master(device_id: str) -> str:
    """Легаси /sub НА МАСТЕРЕ (в обход CDN/SUB_PATH): сырой вывод бэкенда для
    curl-диагностики — всегда доходит до бэкенда, даже если CDN/домен подписки лёг.
    Боевую ссылку (реальный домен + SUB_PATH) берём из device_service._sub_url."""
    return f"{config.CABINET_BASE_URL.rstrip('/')}/sub/{device_id}"


@router.get("/api/debug/plans")
async def api_debug_plans(request: Request):
    """Тарифы для выпадающего списка при создании debug-ключа (все, вкл. private)."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        plans = await users_store.get_plans(conn, active_only=False)
    out = [{"id": p["id"], "name": p["name"],
            "is_bypass": bool(p.get("is_bypass")),
            "billing_period": p.get("billing_period") or "day"}
           for p in plans]
    return {"status": "ok", "plans": out}


@router.get("/api/debug/list")
async def api_debug_list(request: Request):
    """Список существующих debug-ключей."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        rows = await conn.fetch(
            """SELECT d.id, d.device_short, d.os, d.assigned_server_ids, d.debug_config,
                      COALESCE(p.name, '—') AS plan_name,
                      COALESCE(p.is_bypass, FALSE) AS is_bypass,
                      COALESCE(p.sub_format, 'plain') AS sub_format,
                      COALESCE(p.billing_period, 'day') AS billing_period
                 FROM devices d
                 LEFT JOIN plans p ON p.id = d.plan_id
                WHERE COALESCE(d.is_debug, FALSE) = TRUE
                ORDER BY d.short_id""",
        )
        out = []
        for r in rows:
            # БОЕВАЯ ссылка (реальный домен role_sub/edge + SUB_PATH) — debug ведёт
            # себя как обычный ключ. Fail-soft → мастер-прямая, если резолв упал.
            try:
                prod_url = await device_service._sub_url(r["id"], conn)
            except Exception as e:  # noqa: BLE001
                log.warning("debug list sub_url resolve dev=%s: %s", r["id"], e)
                prod_url = _sub_url_master(r["id"])
            out.append({
                "device_id": r["id"], "device_short": r["device_short"],
                "os": r["os"], "plan_name": r["plan_name"],
                "is_bypass": r["is_bypass"], "billing_period": r["billing_period"],
                "sub_format": r["sub_format"],
                # Нормализуем пер-ключ debug-конфиг (whitelist) для префилла редактора.
                "debug_config": xray_json.sanitize_debug_config(r["debug_config"]),
                "servers": list(r["assigned_server_ids"] or []),
                "sub_url": prod_url,                       # боевая (CDN/SUB_PATH)
                "sub_url_master": _sub_url_master(r["id"]),  # мастер-прямая (raw curl)
            })
    return {"status": "ok", "keys": out}


@router.post("/api/debug/config")
async def api_debug_config(request: Request):
    """Сохранить пер-ключ ЭКСПЕРИМЕНТАЛЬНЫЙ конфиг debug-ключа (применяется только
    к нему в /sub; обычных не касается). Body: {device_id, disable_geo_strip: bool,
    container_override: str|dict|null}. container_override — whitelist скелета
    (inbounds/log/policy, как container.json). Всё выключено → debug_config=NULL."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    device_id = (data.get("device_id") or "").strip()
    if not device_id:
        return {"status": "error", "msg": "device_id обязателен"}
    raw_co = data.get("container_override")
    clean = xray_json.sanitize_debug_config({
        "disable_geo_strip": bool(data.get("disable_geo_strip")),
        "container_override": raw_co,
        "no_cache": bool(data.get("no_cache")),        # debug обходит кэш /sub (живой тест)
        "device_limit": data.get("device_limit"),      # 0=безлимит, 1..6 HWID-слотов
    })
    # Прислали непустой оверрайд, но после парса/whitelist он пуст → явная ошибка
    # (чтобы owner не думал, что сохранилось), а не молчаливое игнорирование.
    if isinstance(raw_co, str) and raw_co.strip() and "container_override" not in clean:
        return {"status": "error",
                "msg": "container_override: невалидный JSON или нет разрешённых "
                       "ключей (inbounds/log/policy)"}
    # Всё выключено (гео режем, нет оверрайда, кэш как обычно, безлимит) → NULL.
    store = clean if (clean.get("disable_geo_strip") or clean.get("container_override")
                      or clean.get("no_cache") or clean.get("device_limit")) else None
    async with request.app.state.db.acquire() as conn:
        is_dbg = await conn.fetchval(
            "SELECT COALESCE(is_debug, FALSE) FROM devices WHERE id = $1", device_id)
        if not is_dbg:
            return {"status": "error", "msg": "Это не debug-ключ (или не найден)"}
        await conn.execute(
            "UPDATE devices SET debug_config = $2::jsonb WHERE id = $1",
            device_id, json.dumps(store) if store else None)
    # Debug теперь использует кэш /sub (если не no_cache) → флашим кэш устройства, чтобы
    # правка конфига была видна сразу (а не через TTL). Fail-soft.
    try:
        await sub_cache.invalidate_device(device_id)
    except Exception as e:  # noqa: BLE001
        log.warning("debug_config cache flush fail dev=%s: %s", device_id, e)
    log.info("debug_config updated dev=%s cfg=%s", device_id, store)
    return {"status": "ok", "debug_config": clean}


@router.post("/api/debug/create")
async def api_debug_create(request: Request):
    """Создать debug-ключ под тариф. Body: {plan_id, os?}."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        plan_id = int(data.get("plan_id"))
    except (TypeError, ValueError):
        return {"status": "error", "msg": "plan_id обязателен"}
    os = (data.get("os") or "android").strip()[:50] or "android"
    try:
        async with request.app.state.db.acquire() as conn:
            res = await device_service.add_debug_device(conn, plan_id, os=os)
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("debug_key create failed: %s", e)
        return {"status": "error", "msg": f"Ошибка: {e}"}
    await sub_cache.mark_debug_device(res["device_id"], True)
    res["sub_url_master"] = _sub_url_master(res["device_id"])  # мастер-прямая (raw curl)
    return {"status": "ok", **res}


@router.post("/api/debug/delete")
async def api_debug_delete(request: Request):
    """Удалить debug-ключ (деинициализация клиента на серверах + строка). Body: {device_id}."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    device_id = (data.get("device_id") or "").strip()
    if not device_id:
        return {"status": "error", "msg": "device_id обязателен"}
    async with request.app.state.db.acquire() as conn:
        is_dbg = await conn.fetchval(
            "SELECT COALESCE(is_debug, FALSE) FROM devices WHERE id = $1", device_id)
        if not is_dbg:
            return {"status": "error", "msg": "Это не debug-ключ (или не найден)"}
        user_id = await users_store.ensure_debug_user(conn)
        await device_service.delete_device(conn, user_id, device_id)
    await sub_cache.mark_debug_device(device_id, False)
    return {"status": "ok"}


# Тот же обработчик под НЕЙТРАЛЬНЫМ путём: из карточки ОБЫЧНОГО юзера админке нужна
# та же зашифрованная ссылка приложения (клиент прислал «не ставится» → даём ему готовый
# deeplink). Логика одна, дублировать эндпоинт незачем — только второй маршрут.
@router.get("/api/device/applink")
@router.get("/api/debug/applink")
async def api_debug_applink(request: Request):
    """app-link (deeplink+QR) для ЛЮБОГО устройства по его id (debug-ключ или обычная
    подписка юзера). Query: device_id, app, os, crypto=0|1."""
    if not _is_authed(request):
        return _need_login_json()
    q = request.query_params
    device_id = (q.get("device_id") or "").strip()
    app = (q.get("app") or "").strip().lower()
    os = (q.get("os") or "").strip() or None
    crypto_raw = (q.get("crypto") or "").strip().lower()
    if not device_id or app not in ("incy", "happ", "v2raytun"):
        return {"status": "error", "msg": "device_id и app (incy|happ|v2raytun) обязательны"}
    crypto: bool | None
    if crypto_raw in ("1", "true", "on", "yes"):
        crypto = True
    elif crypto_raw in ("0", "false", "off", "no"):
        crypto = False
    else:
        crypto = None  # как в боевых флагах
    # app-link кодирует БОЕВУЮ ссылку (реальный домен + SUB_PATH), как у обычного
    # устройства; conn=None → _sub_url сам возьмёт пул. Fail-soft → мастер-прямая.
    try:
        sub = await device_service._sub_url(device_id)
    except Exception as e:  # noqa: BLE001
        log.warning("debug applink sub_url resolve dev=%s: %s", device_id, e)
        sub = _sub_url_master(device_id)
    link = await app_links.build_app_link(app, sub, os, crypto)
    return {"status": "ok", "app": app, "os": os,
            "deeplink": link.deeplink, "qr_payload": link.qr_payload,
            "method": link.method, "encrypted": link.encrypted}
