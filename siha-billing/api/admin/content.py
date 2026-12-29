"""admin/content.py — роуты группы «content».

Автоматически сгенерирован scratchpad/split_admin_panel.py из старого
моно-файла api/admin_panel.py. Не менять руками — при следующем распиле
будет перезаписан. Правки роутов делать здесь напрямую — скрипт больше
не должен запускаться повторно.
"""
from __future__ import annotations

from core.time_utils import parse_instant
from fastapi import APIRouter, Request

from core import utils

from api.admin._common import (
    _is_authed,
    _need_login_json,
    audit_log,
    bot_content,
    broadcast,
    sub_settings,
)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/api/bot/messages")
async def api_bot_messages(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await bot_content.list_messages(conn)
    return {"status": "ok", "items": items}

@router.post("/api/bot/message/save")
async def api_bot_message_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    if not data.get("key"):
        return {"status": "error", "msg": "Не указан ключ"}
    try:
        text = data.get("text", "")
        async with request.app.state.db.acquire() as conn:
            await bot_content.update_message(conn, data["key"], text)
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "bot.message.update", target=f"key={data['key']}",
                details={"text_len": len(text)},
            )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/bot/message/reset")
async def api_bot_message_reset(request: Request):
    """Сброс сообщения к актуальному дефолту кода (лечит дрейф снимка в БД).
    Осиротевший ключ (нет в коде) — удаляет строку."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    key = data.get("key")
    if not key:
        return {"status": "error", "msg": "Не указан ключ"}
    try:
        async with request.app.state.db.acquire() as conn:
            await bot_content.reset_message(conn, key)
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "bot.message.reset", target=f"key={key}",
            )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/bot/screen-media")
async def api_bot_screen_media(request: Request):
    """Карта «картинка/видео на экранах бота» для формы админки.

    Отдаёт список экранов (`bot_content.screen_media_slots` — те же имена, что
    у бота), текущую карту `BOT_SCREEN_MEDIA` из business_settings и адрес
    медиа по умолчанию (наш бренд-баннер), чтобы в форме было видно, что
    получит экран без своего значения."""
    if not _is_authed(request):
        return _need_login_json()
    import json as _json
    from core import brand as _brand
    from core import config
    raw = (getattr(config, "BOT_SCREEN_MEDIA", "") or "").strip()
    try:
        current = _json.loads(raw) if raw else {}
        if not isinstance(current, dict):
            current = {}
    except Exception:
        current = {}            # битый JSON: форма начнёт с пустой карты
    try:
        version = _brand.asset_version("bot-banner.mp4")
    except Exception:
        version = ""
    default_url = bot_content.banner_url(
        getattr(config, "BOT_WELCOME_BANNER", ""), config.CABINET_BASE_URL, version)
    _, max_bytes = utils.media_upload_spec("bot")
    return {"status": "ok", "slots": bot_content.screen_media_slots(),
            "map": current, "default_url": default_url,
            "max_kb": max_bytes // 1024, "raw_invalid": bool(raw and not current)}


@router.post("/api/bot/screen-media")
async def api_bot_screen_media_save(request: Request):
    """Сохранить карту медиа экранов (ключ `BOT_SCREEN_MEDIA` business_settings).

    Правим ОДИН ключ штатным `config_files.set_business_key` (бэкап + атомарная
    запись + hot-reload), отдельного хранилища не появляется. Значения чистит
    `bot_content.normalize_screen_media`; отвергнутые ключи возвращаем, чтобы
    владелец видел, что не записалось (а не «сохранено», но без эффекта)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import config_files
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    clean, bad = bot_content.normalize_screen_media(payload.get("map"))
    try:
        await config_files.set_business_key("BOT_SCREEN_MEDIA",
                                            clean if clean else None)
    except Exception as e:
        return {"status": "error", "msg": str(e)}
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "bot.screen_media",
            details={"screens": len(clean), "rejected": bad})
    return {"status": "ok", "map": clean, "rejected": bad}


@router.get("/api/bot/howto")
async def api_bot_howto(request: Request):
    """Карточки мастера «Инструкция» для формы админки.

    Отдаёт сам конфиг (`core/howto.json`, он же правится в Файлах), список
    наборов, которые можно завести (из `apps.json` — второго списка ОС и
    приложений не заводим), доступные блоки кнопок и ключи текстов, которые
    можно подставить вместо своего текста.
    """
    if not _is_authed(request):
        return _need_login_json()
    import json as _json

    from core import app_registry
    from stores import config_files
    try:
        raw = config_files.read_file("howto.json")
        cfg = _json.loads(raw) if raw.strip() else {}
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}                 # битый файл: форма начнёт с дефолта
    apps = sorted({a["app_id"] for o in app_registry.os_keys()
                   for a in app_registry.os_layout(o)})
    _, max_bytes = utils.media_upload_spec("bot")
    devices = bot_content.howto_devices(cfg, app_registry.os_keys())
    # Варианты «Скачать» — объединение по всем приложениям (у разных приложений
    # набор ссылок разный; владелец выбирает подписи, а не платформу).
    store_choices: list[str] = []
    for a in apps:
        for o in app_registry.store_options(a):
            if o.get("label") and o["label"] not in store_choices:
                store_choices.append(o["label"])
    return {"status": "ok",
            "store_choices": store_choices,
            "sets": cfg.get("sets") if isinstance(cfg.get("sets"), dict) else {},
            "devices": devices,
            "os_keys": app_registry.os_keys(),
            "options": bot_content.howto_set_options(
                app_registry.os_keys(), apps, [d["key"] for d in devices]),
            "blocks": bot_content.HOWTO_BLOCKS,
            "default_steps": bot_content.DEFAULT_HOWTO_STEPS,
            "max_kb": max_bytes // 1024}


@router.post("/api/bot/howto")
async def api_bot_howto_save(request: Request):
    """Сохранить карточки мастера в `core/howto.json`.

    Запись — штатным `config_files.save_file` (валидация JSON + бэкап), своего
    хранилища не появляется. Карточки чистит `bot_content.normalize_howto`;
    отвергнутые наборы возвращаем, чтобы «сохранено» не означало «без эффекта».
    Пустой конфиг = пустой `sets` → мастер возвращается к трём шагам.
    """
    if not _is_authed(request):
        return _need_login_json()
    import json as _json

    from core import app_registry
    from stores import config_files
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    apps = sorted({a["app_id"] for o in app_registry.os_keys()
                   for a in app_registry.os_layout(o)})
    devices = bot_content.normalize_howto_devices(payload.get("devices"))
    known = [o["key"] for o in bot_content.howto_set_options(
        app_registry.os_keys(), apps, [d["key"] for d in devices])]
    clean, bad = bot_content.normalize_howto({"sets": payload.get("sets")}, known)
    out = {"sets": clean.get("sets", {})}
    if devices:
        out["devices"] = devices       # пусто → кнопки берутся из apps.json
    try:
        # save_file_async (а не save_file_and_invalidate): карточки инструкции
        # на тело /sub не влияют, флашить кэш подписок всем клиентам незачем.
        await config_files.save_file_async(
            "howto.json",
            _json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    except Exception as e:
        return {"status": "error", "msg": str(e)}
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "bot.howto",
            details={"sets": len(clean.get("sets", {})),
                     "devices": len(devices), "rejected": bad})
    return {"status": "ok", "sets": clean.get("sets", {}),
            "devices": bot_content.howto_devices(out, app_registry.os_keys()),
            "rejected": bad}


@router.get("/api/sub-settings")
async def api_sub_settings(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await sub_settings.list_all(conn)
    return {"status": "ok", "items": items}

@router.post("/api/sub-settings/save")
async def api_sub_settings_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    key = data.get("key", "")
    value = data.get("value", "")
    if key not in sub_settings.DEFAULTS:
        return {"status": "error", "msg": "Неизвестный ключ"}
    try:
        async with request.app.state.db.acquire() as conn:
            await sub_settings.update(conn, key, value)
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "sub_settings.update", target=f"key={key}",
                details={"value_len": len(value)},
            )
        # Настройки подписки (announce/title/support_url/web_page_url) кэшируются в
        # теле /sub (sub:resp) → при длинном SUB_CACHE_TTL_SEC правка не долетала бы
        # до часа. Мягкий флаш (serve-stale), fail-soft.
        from stores import sub_cache
        await sub_cache.mark_all_stale_response()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/bot/buttons")
async def api_bot_buttons(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await bot_content.list_buttons(conn)
    return {"status": "ok", "items": items, "actions": bot_content.ACTIONS, "menus": bot_content.MENUS}

@router.post("/api/bot/button/save")
async def api_bot_button_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    if not data.get("menu") or not data.get("text") or not data.get("action"):
        return {"status": "error", "msg": "Нужны меню, действие и текст"}
    try:
        async with request.app.state.db.acquire() as conn:
            await bot_content.save_button(conn, data)
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "bot.button.update" if data.get("id") else "bot.button.add",
                target=f"menu={data['menu']} action={data['action']}",
                details={"text": data.get("text"), "enabled": bool(data.get("enabled", True))},
            )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/bot/button/delete")
async def api_bot_button_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            await bot_content.delete_button(conn, data["id"])
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "bot.button.delete", target=f"button_id={data['id']}",
            )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/bot/button/toggle")
async def api_bot_button_toggle(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            st = await bot_content.toggle_button(conn, data["id"])
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "bot.button.toggle", target=f"button_id={data['id']}",
                details={"enabled": st},
            )
        return {"status": "ok", "enabled": st}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/broadcast/start")
async def api_broadcast_start(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    text = data.get("text", "")
    ok, m = broadcast.start(text, data.get("buttons"))
    if ok:
        async with request.app.state.db.acquire() as conn:
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "broadcast.start",
                details={"text_preview": text[:100],
                         "text_len": len(text),
                         "has_buttons": bool(data.get("buttons"))},
            )
    return {"status": "ok" if ok else "error", "msg": m}

@router.get("/api/broadcast/status")
async def api_broadcast_status(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    return {"status": "ok", "progress": broadcast.get_progress()}

@router.get("/api/site_content")
async def api_site_content_list(request: Request):
    """Список всех известных ключей + текущих значений для выбранного языка.
    Ключ query: ?lang=ru|en (default ru)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import site_content_store

    lang = (request.query_params.get("lang") or "ru").lower()
    if lang not in site_content_store.SUPPORTED_LANGS:
        lang = "ru"
    async with request.app.state.db.acquire() as conn:
        items = await site_content_store.list_content(conn, lang=lang)
    return {"status": "ok", "lang": lang,
            "supported_langs": list(site_content_store.SUPPORTED_LANGS),
            "items": items}

@router.post("/api/site_content")
async def api_site_content_upsert(request: Request):
    """Upsert одной записи. Body: {key, lang, value}."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import site_content_store

    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    key = str(payload.get("key") or "").strip()
    lang = str(payload.get("lang") or "ru").strip().lower()
    value = str(payload.get("value") or "")
    try:
        async with request.app.state.db.acquire() as conn:
            await site_content_store.update_content(
                conn, key=key, lang=lang, value=value, updated_by="admin",
            )
        return {"status": "ok"}
    except ValueError as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/site_content/copy_lang")
async def api_site_content_copy_lang(request: Request):
    """Скопировать переводы src_lang → dst_lang. Body: {src, dst, only_missing?}."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import site_content_store

    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    src = str(payload.get("src") or "").strip().lower()
    dst = str(payload.get("dst") or "").strip().lower()
    only_missing = bool(payload.get("only_missing", True))
    async with request.app.state.db.acquire() as conn:
        n = await site_content_store.copy_language(
            conn, src_lang=src, dst_lang=dst, only_missing=only_missing,
        )
    return {"status": "ok", "copied": n}

@router.post("/api/site_content/reset")
async def api_site_content_reset(request: Request):
    """Сброс одного ключа к DEFAULTS (удаление из БД). Body: {key, lang}."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import site_content_store

    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    key = str(payload.get("key") or "").strip()
    lang = str(payload.get("lang") or "ru").strip().lower()
    async with request.app.state.db.acquire() as conn:
        await site_content_store.reset_key(conn, key=key, lang=lang)
    return {"status": "ok"}

@router.get("/api/landing")
async def api_landing_get(request: Request):
    """Полный конфиг лендинга для редактора (значения поверх дефолтов) + список
    тарифов (для выбора тарифа в карточках цен)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import landing_store, users_store
    plans = []
    try:
        async with request.app.state.db.acquire() as conn:
            rows = await users_store.get_plans(conn, active_only=False)
        plans = [{"id": p["id"], "name": p["name"],
                  "billing_period": p.get("billing_period") or "day"} for p in rows]
    except Exception:
        plans = []
    return {"status": "ok", "config": landing_store.load(),
            "sections": list(landing_store.SECTION_ORDER), "plans": plans}


@router.post("/api/landing")
async def api_landing_save(request: Request):
    """Сохранить конфиг лендинга целиком. Body: {config: {...}}."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import landing_store
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    cfg = payload.get("config")
    if not isinstance(cfg, dict):
        return {"status": "error", "msg": "config должен быть объектом"}
    try:
        await landing_store.save_async(cfg)
        async with request.app.state.db.acquire() as conn:
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "landing.save",
                target="landing.json")
    except Exception as e:
        return {"status": "error", "msg": str(e)}
    return {"status": "ok"}


@router.post("/api/landing/upload")
async def api_landing_upload(request: Request):
    """Загрузка медиа из админки через base64 (без python-multipart).

    Body: {mime, data_base64, kind}. `kind` — раздел (`landing` — карточки
    лендинга, `pay` — кнопки способов оплаты, `bot` — картинка/видео ЭКРАНОВ
    БОТА), по умолчанию landing. Файл ложится в
    frontend/files/<kind>/<uuid>.<ext>, в ответе {url} вида /media/<kind>/<имя>.
    Что можно и до какого размера — ЕДИНАЯ `utils.media_upload_spec` (у `bot`
    разрешён mp4 и потолок выше: там владелец ставит свою гифку/ролик)."""
    if not _is_authed(request):
        return _need_login_json()
    import base64
    import uuid
    from pathlib import Path
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    kind = utils.media_kind(payload.get("kind"))
    allowed, max_bytes = utils.media_upload_spec(kind)
    mime = str(payload.get("mime") or "").lower().strip()
    ext = allowed.get(mime)
    if not ext:
        return {"status": "error",
                "msg": "Можно: " + "/".join(sorted(set(allowed.values()))).upper()}
    raw_b64 = str(payload.get("data_base64") or "")
    if "," in raw_b64:                       # срезаем префикс data:...;base64,
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw_b64, validate=True)
    except Exception:
        return {"status": "error", "msg": "битый base64"}
    if not blob or len(blob) > max_bytes:
        return {"status": "error",
                "msg": f"Файл пустой или больше {max_bytes // 1024} КБ"}
    dest_dir = Path(__file__).resolve().parents[2] / "frontend" / "files" / kind
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}.{ext}"
    with open(dest_dir / name, "wb") as f:
        f.write(blob)
    try:
        async with request.app.state.db.acquire() as conn:
            await audit_log.log_action(
                conn, audit_log.admin_who(request), f"{kind}.upload",
                target=name, details={"bytes": len(blob)})
    except Exception:
        pass
    return {"status": "ok", "url": f"/media/{kind}/{name}"}


@router.get("/api/notifications")
async def api_notifications_list(request: Request):
    """Список всех уведомлений (активные и прошлые) с агрегатами
    views / unique_users. Для вкладки «Уведомления» в админке."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import notifications_store

    async with request.app.state.db.acquire() as conn:
        items = await notifications_store.list_all(conn, limit=200)
    return {"status": "ok", "items": items}

@router.post("/api/notification")
async def api_notification_create(request: Request):
    """Создать уведомление. Поля см. в notifications_store.create."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import notifications_store

    from datetime import datetime
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    kind = str(payload.get("kind") or "").strip()
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "")
    if not title:
        return {"status": "error", "msg": "заголовок обязателен"}
    target_user_id = payload.get("target_user_id")
    max_views = payload.get("max_views")
    max_unique_users = payload.get("max_unique_users")
    expires_at_raw = payload.get("expires_at")
    expires_at = None
    if expires_at_raw:
        try:
            # HTML datetime-local отдаёт 'YYYY-MM-DDTHH:MM'.
            expires_at = parse_instant(str(expires_at_raw))
        except ValueError:
            return {"status": "error", "msg": "expires_at: неверный формат"}
    try:
        async with request.app.state.db.acquire() as conn:
            new_id = await notifications_store.create(
                conn,
                kind=kind, title=title, body=body,
                target_user_id=int(target_user_id) if target_user_id else None,
                max_views=int(max_views) if max_views else None,
                max_unique_users=int(max_unique_users) if max_unique_users else None,
                expires_at=expires_at,
                created_by="admin",
            )
        return {"status": "ok", "id": new_id}
    except ValueError as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/notification/{notif_id}/toggle")
async def api_notification_toggle(notif_id: int, request: Request):
    """is_active = NOT is_active."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import notifications_store

    async with request.app.state.db.acquire() as conn:
        new_val = await notifications_store.toggle_active(conn, notif_id)
    return {"status": "ok", "is_active": new_val}

@router.delete("/api/notification/{notif_id}")
async def api_notification_delete(notif_id: int, request: Request):
    """Удалить уведомление вместе с notification_views (CASCADE)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import notifications_store

    async with request.app.state.db.acquire() as conn:
        await notifications_store.delete(conn, notif_id)
    return {"status": "ok"}

@router.get("/api/notification/{notif_id}/stats")
async def api_notification_stats(notif_id: int, request: Request):
    """Расширенная статистика по одному уведомлению — для будущего drill-down."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import notifications_store

    async with request.app.state.db.acquire() as conn:
        stats = await notifications_store.get_stats(conn, notif_id)
    if not stats:
        return {"status": "error", "msg": "не найдено"}
    return {"status": "ok", "stats": stats}

