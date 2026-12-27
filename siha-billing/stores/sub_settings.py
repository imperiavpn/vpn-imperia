"""Sprint 4: key/value настройки /sub headers, редактируемые из админки.

В отличие от config (только .env, требует рестарт) и bot_content
(тексты для бота) — здесь живут value'ы заголовков подписки которые
владелец VPN-сервиса меняет на лету (название профиля, ссылка
поддержки, период обновления).

Кеш in-memory с TTL 1 час. Cross-process инвалидация через Redis
pub/sub (канал sub_settings.invalidate) — sihaweb-worker'ы и sihabot
сбрасывают кеш мгновенно после admin save. Без рестарта.

Приоритет значений: БД (не-пустая строка) → переданный default →
пустая строка. Пустая строка в БД означает «использовать default»
(удобно для UI: чтобы убрать кастомизацию — очисти поле).

Допустимые ключи и их product-смысл:
  profile_title           — название профиля в активном состоянии
  profile_title_stopped   — название при subscription_stopped=TRUE
  profile_update_interval — как часто клиент перетягивает /sub (часы)
  support_url             — header support-url (TG-кнопка)
  web_page_url            — header profile-web-page-url (Web-кабинет)
  per_app_enable          — «1»/«0», включить per-app split на INCY-Android
  per_app_mode            — bypass|proxy (bypass = приложения ОБХОДЯТ VPN)
  per_app_list            — CSV package names (com.android.chrome,ru.…)
"""

import logging
import time

from core import db


log = logging.getLogger("sub_settings")


# Дефолтные значения и метаданные для UI админки. title — человеческое
# имя для отображения в списке. placeholder — пример формата. kind
# определяет виджет в JS: "text" (по умолчанию) — <input>, "textarea"
# — <textarea rows=8> (для длинных списков вроде per_app_list).
DEFAULTS: dict[str, dict] = {
    "profile_title": {
        "title": "Название профиля",
        "placeholder": "🛡️SihaVPN",
        "default": "🛡️SihaVPN",
    },
    "profile_title_stopped": {
        "title": "Название при остановке подписки",
        "placeholder": "🛡️SihaVPN — Пополните баланс",
        "default": "🛡️SihaVPN — Пополните баланс",
    },
    "profile_update_interval": {
        "title": "Период автообновления (часы)",
        "placeholder": "24",
        "default": "24",
    },
    "support_url": {
        "title": "Кнопка «Поддержка» в подписке (TG-бот поддержки)",
        "placeholder": "https://t.me/sihasupport_bot",
        # Пусто → fallback на config.SUPPORT_URL (бот поддержки) при
        # SUB_SUPPORT_BUTTONS_V2=True; «Канал/Бот» форков берётся из config.BOT_URL.
        "default": "",
    },
    "web_page_url": {
        "title": "Кнопка веб-кабинета",
        "placeholder": "https://sihavpn.site",
        "default": "",  # пусто → fallback на config.CABINET_BASE_URL
    },
    # ── Per-app split tunneling (INCY-Android, docs/apps/incy/app-management.md) ──
    # Работает только на INCY-Android (клиент читает HTTP-заголовки
    # per-app-proxy-{enable,mode,list} — HAPP/v2raytun их не понимают).
    # У HAPP аналог требует Provider ID, а он лимитирует до 20 устройств
    # на бесплатном тарифе — поэтому HAPP-путь пока не заводим.
    #
    # Правки применяются к клиентскому списку при следующем pull'е подписки:
    # если per_app_enable="1" — заменяет пользовательский список нашим.
    # Пусто/"0" — пользовательские настройки не трогаются. Список хранится
    # как CSV (или строки), но нормализуется в CSV на save (см. update()).
    "per_app_enable": {
        "title": "Per-app split (INCY-Android): включить",
        "placeholder": "1 = включить, 0 = принудительно выключить, пусто = не трогать",
        "default": "",
    },
    "per_app_mode": {
        "title": "Per-app split: режим",
        "placeholder": "bypass = приложения из списка ОБХОДЯТ VPN; proxy = только они идут в VPN",
        "default": "bypass",
    },
    "per_app_list": {
        "title": "Per-app split: список приложений (package names)",
        "placeholder": "ru.sberbankmobile,com.idamob.tinkoff.android,ru.mos.polis, ...",
        "default": "",
        "kind": "textarea",
    },
}


_CACHE: dict[str, str] = {}
_CACHE_LOADED_AT: float = 0.0
_CACHE_TTL_SEC = 3600

_INVALIDATE_CHANNEL = "sub_settings.invalidate"


async def _refresh_cache(conn=None) -> None:
    """Перечитывает таблицу sub_settings в in-memory cache."""
    global _CACHE_LOADED_AT
    try:
        if conn is not None:
            rows = await conn.fetch("SELECT key, value FROM sub_settings")
        else:
            pool = await db.get_pool()
            async with pool.acquire() as c:
                rows = await c.fetch("SELECT key, value FROM sub_settings")
        _CACHE.clear()
        _CACHE.update({r["key"]: r["value"] for r in rows})
        _CACHE_LOADED_AT = time.monotonic()
    except Exception as e:
        log.warning("sub_settings cache refresh failed: %s — fallback на DEFAULTS", e)


async def get(key: str, default: str | None = None, conn=None) -> str:
    """Значение настройки. Приоритет: БД (не-пустая) → default → DEFAULTS[key]
    → ''. Подгружает кеш при первом запросе или после истечения TTL."""
    if (time.monotonic() - _CACHE_LOADED_AT) > _CACHE_TTL_SEC:
        await _refresh_cache(conn)
    raw = _CACHE.get(key, "").strip()
    if raw:
        return raw
    if default is not None:
        return default
    meta = DEFAULTS.get(key)
    return (meta.get("default") if meta else "") or ""


def invalidate_local() -> None:
    """Сбросить кеш в этом процессе. Cross-process — invalidate_global."""
    global _CACHE_LOADED_AT
    _CACHE_LOADED_AT = 0.0


async def invalidate_global() -> None:
    """Локальный сброс + Redis publish — все sihaweb/sihabot/sihaworker
    подписанные на канал сбрасывают свои кеши мгновенно."""
    invalidate_local()
    try:
        from core import redis_store

        r = await redis_store.get_redis()
        await r.publish(_INVALIDATE_CHANNEL, "1")
    except Exception as e:
        log.warning("publish invalidate sub_settings fail: %s", e)


async def subscribe_invalidations() -> None:
    """Подписка на Redis-канал sub_settings.invalidate. Запускается один раз в
    lifespan через start_subscriber().

    Вся механика реконнекта/живости — в общем `redis_store.pubsub_listen_forever`
    (выделенный клиент, get_message вместо listen(), backoff с jitter, плановое
    пересоздание подписки). Здесь остаётся только обработчик сообщения.
    """
    from core import redis_store

    await redis_store.pubsub_listen_forever(
        _INVALIDATE_CHANNEL, lambda _raw: invalidate_local(),
        name="sub_settings invalidation subscriber", logger=log,
    )


_subscriber_task = None


def start_subscriber() -> None:
    """Запускает subscriber и сохраняет ссылку (защита от GC). Идемпотентно."""
    global _subscriber_task
    import asyncio as _aio
    if _subscriber_task is not None and not _subscriber_task.done():
        log.warning("sub_settings subscribe_invalidations уже запущен — skip")
        return
    _subscriber_task = _aio.create_task(subscribe_invalidations())
    log.info("sub_settings subscribe_invalidations: task создан (id=%s)",
             id(_subscriber_task))


async def list_all(conn) -> list[dict]:
    """Для админ-UI: список всех известных ключей с текущими значениями
    и метаданными (title, placeholder, default, kind)."""
    rows = await conn.fetch("SELECT key, value FROM sub_settings")
    by_key = {r["key"]: r["value"] for r in rows}
    out = []
    for key, meta in DEFAULTS.items():
        out.append({
            "key": key,
            "title": meta["title"],
            "placeholder": meta["placeholder"],
            "default": meta["default"],
            "kind": meta.get("kind", "text"),
            "value": by_key.get(key, ""),
        })
    return out


# Android package name: буквы/цифры/точки/подчёркивания. Всё, что этому не
# соответствует — выкидываем при нормализации (защита от кривого ввода из
# админки: перенос строк, лишние пробелы, случайно вставленные ссылки).
import re as _re

_PACKAGE_NAME_RE = _re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z0-9_]+)+$")


def _normalize_per_app_list(raw: str) -> str:
    """CSV/строки/смесь → CSV package names, без дублей, порядок сохранён.
    Плохие токены выкидываются. Пусто на выходе = пустая строка (валидно)."""
    if not raw:
        return ""
    tokens = _re.split(r"[,\s]+", raw.strip())
    seen: set[str] = set()
    out: list[str] = []
    for t in tokens:
        t = t.strip().strip("\"'")
        if not t or t in seen:
            continue
        if not _PACKAGE_NAME_RE.match(t):
            continue
        seen.add(t)
        out.append(t)
    return ",".join(out)


def _normalize_value(key: str, value: str) -> str:
    """Приводит value к каноническому виду перед записью в БД.

    Для per_app_* — строгая нормализация: mode ∈ {bypass, proxy};
    enable ∈ {"", "0", "1"}; list через _normalize_per_app_list. Для
    остальных ключей — trim (совместимость с прежним поведением)."""
    v = (value or "").strip()
    if key == "per_app_enable":
        if v.lower() in ("1", "true", "yes", "on"):
            return "1"
        if v.lower() in ("0", "false", "no", "off"):
            return "0"
        return ""            # пусто = не трогать пользовательские настройки
    if key == "per_app_mode":
        vl = v.lower()
        return vl if vl in ("bypass", "proxy") else "bypass"
    if key == "per_app_list":
        return _normalize_per_app_list(v)
    return v


async def update(conn, key: str, value: str) -> None:
    """UPSERT настройки + cross-process invalidation. Значение проходит
    через _normalize_value — гарантирует, что per_app_* попадают в БД в
    строгом каноническом виде (защита от кривого ввода из админки)."""
    if key not in DEFAULTS:
        raise ValueError(f"Unknown sub_settings key: {key}")
    value = _normalize_value(key, value)
    await conn.execute(
        """INSERT INTO sub_settings (key, value, updated_at)
           VALUES ($1, $2, NOW())
           ON CONFLICT (key)
           DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
        key, value,
    )
    await invalidate_global()
