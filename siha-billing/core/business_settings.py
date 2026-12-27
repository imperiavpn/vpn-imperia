"""Бизнес-настройки, редактируемые через админку (Файлы → business_settings.json).

Бонусы, лимиты, комиссии, URL'ы — всё, что product-owner меняет чаще
чем инфру (DB, Redis, Bot-token). Раньше жили в .env, но:

  1. .env — plain-text редактируемый через админ-UI = security-риск.
  2. .env смешивает инфраструктурные переменные, секреты и бизнес-логику;
     нельзя дать одному человеку доступ к «настроить бонусы», не открыв
     заодно доступ к DB_PASS и SESSION_SECRET.

Теперь эти значения в отдельном JSON, а .env закрыт для редактирования
через UI (stores/config_files.py).

Формат /opt/vpn_billing/backend/business_settings.json:

    {
      "BONUS_SUBSCRIBE": 25,
      "MIN_TOPUP_AMOUNT": 50,
      "PROMO_MODE": true,
      "SUB_EXEMPT_IPS": "1.2.3.4,5.6.7.8",
      ...
    }

Загрузка: один раз при импорте (config.py). Hot-reload — при сохранении
JSON через админку `stores/config_files.save_file` вызывает
`invalidate_global()`, публикующий в Redis-канал; все процессы
(sihaweb/sihabot/sihaadmin/sihaworker@) подписаны и перезагружают
_settings.

**Важно про PEP 562**: чтобы hot-reload реально долетел до
call-site'ов, `core/config.py` не хранит бизнес-переменные в module
scope — вместо этого модуль реализует `__getattr__`, который читает
_settings при каждом обращении `config.BONUS_SUBSCRIBE`. Так что после
Redis-invalidate следующее чтение `config.X` возвращает новое значение.

Fallback:
  1. Значение из business_settings.json (если есть и не None/"").
  2. env-переменная / .env (то же поведение что до этого коммита).
  3. Дефолт, указанный в config.py.

Значит миграция бесшовная: пока business_settings.json не создан на
проде, config.py читает всё из .env как раньше. Как только админ через
UI создаст файл — приоритет уходит в JSON.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("business_settings")

_REPO_ROOT = Path(__file__).resolve().parent.parent
PATH = _REPO_ROOT / "business_settings.json"

_settings: dict[str, Any] = {}
_loaded = False


def _load() -> None:
    """Прочитать JSON. Ошибка чтения/парсинга НЕ обнуляет уже загруженный конфиг.

    Раньше любая проблема (битый JSON, частичное чтение при неатомарной записи,
    исчезнувший файл) ставила `_settings = {}` — и все бизнес-значения (бонусы,
    цены, лимиты, комиссии) молча уезжали в дефолты .env/config, причём СРАЗУ во
    всех процессах, т.к. `_load` вызывается по Redis-invalidate. Это «тихая»
    смена тарификации без единой ошибки в UI.

    Теперь конфиг применяется только ЦЕЛИКОМ: при сбое сохраняем последнее
    рабочее состояние и громко логируем ERROR.
    """
    global _settings, _loaded
    _loaded = True
    if not PATH.is_file():
        if _settings:
            log.error(
                "business_settings.json исчез (%s) — ОСТАВЛЯЮ предыдущие "
                "значения (%d ключей), файл НЕ применён.", PATH, len(_settings),
            )
            return
        log.info(
            "business_settings.json не найден по %s — все бизнес-значения "
            "будут прочитаны из .env / defaults (это нормально при первом "
            "деплое; создать файл: /admin → Файлы → business_settings.json).",
            PATH,
        )
        _settings = {}
        return
    try:
        with open(PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log.error(
            "business_settings.json битый (%s) — ОСТАВЛЯЮ предыдущие значения "
            "(%d ключей), файл НЕ применён. Проверь JSON через "
            "`python -m json.tool < business_settings.json`.", e, len(_settings),
        )
        return
    if not isinstance(data, dict):
        log.error(
            "business_settings.json должен быть JSON-объектом, не %s — "
            "ОСТАВЛЯЮ предыдущие значения (%d ключей).",
            type(data).__name__, len(_settings),
        )
        return
    _settings = data
    log.info("business_settings.json загружен: %d ключей", len(_settings))


def get(key: str, default: Any = None) -> Any:
    """Сырое значение. None/"" считается отсутствием — fallback."""
    if not _loaded:
        _load()
    v = _settings.get(key)
    if v is None or v == "":
        return default
    return v


def get_int(key: str, default: int) -> int:
    raw = get(key)
    if raw is None:
        return default
    try:
        return int(raw)
    except (ValueError, TypeError):
        log.warning("business_settings[%s] = %r — не int, использую default %d",
                    key, raw, default)
        return default


def get_float(key: str, default: float) -> float:
    raw = get(key)
    if raw is None:
        return default
    try:
        return float(raw)
    except (ValueError, TypeError):
        # Русская запятая как десятичный разделитель («0,5») — частый ввод в
        # админке. Тихо падать в default (напр. комиссия 0,5 → дефолт 1.0) —
        # ловушка; нормализуем «,»→«.» и пробуем ещё раз.
        if isinstance(raw, str) and "," in raw and "." not in raw:
            try:
                return float(raw.replace(",", "."))
            except (ValueError, TypeError):
                pass
        log.warning("business_settings[%s] = %r — не float, использую default %s",
                    key, raw, default)
        return default


def get_bool(key: str, default: bool) -> bool:
    raw = get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on", "y")
    if isinstance(raw, int | float):
        return bool(raw)
    log.warning("business_settings[%s] = %r — не bool, использую default %s",
                key, raw, default)
    return default


def get_str(key: str, default: str | None = None) -> str | None:
    raw = get(key)
    if raw is None:
        return default
    return str(raw).strip()


def reload() -> None:
    """Ручная перезагрузка JSON (без Redis publish). Локальный процесс
    сразу увидит новые значения через config.__getattr__."""
    _load()


# ───────────────── Hot-reload через Redis pub/sub ─────────────────

_INVALIDATE_CHANNEL = "business_settings.invalidate"


async def invalidate_global() -> None:
    """Локальный reload + Redis publish. Вызывается из
    stores/config_files.save_file после успешной записи JSON — все
    процессы подписанные на канал перечитывают _settings."""
    _load()
    try:
        from core import redis_store
        r = await redis_store.get_redis()
        await r.publish(_INVALIDATE_CHANNEL, "1")
    except Exception as e:
        log.warning("business_settings publish invalidate fail: %s", e)


_last_stamp: tuple[int, int] | None = None


def _load_if_changed() -> None:
    """Перечитать конфиг, только если изменился mtime файла.

    Страховка от ПОТЕРЯННОГО invalidate: вызывается на каждый (пере)коннект
    pub/sub-подписки. Даже если сообщение не долетело (Redis моргнул, подписка
    была мертва), процесс синхронизируется максимум за PUBSUB_MAX_CONN_AGE_SEC
    — расхождение настроек между сервисами больше не может длиться бесконечно.
    """
    global _last_stamp
    try:
        st = PATH.stat()
    except OSError:
        return
    # (mtime_ns, size), а не просто st_mtime: у mtime в секундах на части ФС
    # гранулярность 1с, и две записи внутри одной секунды выглядели бы как
    # «изменений нет» — страховка молча перестала бы работать.
    stamp = (st.st_mtime_ns, st.st_size)
    if stamp != _last_stamp:
        _last_stamp = stamp
        _load()


async def subscribe_invalidations() -> None:
    """Подписка на канал business_settings.invalidate. Запускается один раз в
    lifespan через start_subscriber().

    Вся механика реконнекта/живости — в общем `redis_store.pubsub_listen_forever`
    (там же объяснено, почему get_message вместо listen()). Здесь только
    обработчик и mtime-страховка от потерянного сообщения.
    """
    from core import redis_store

    def _on_message(_raw: dict) -> None:
        _load()
        log.info("business_settings: перезагружено (%d ключей)", len(_settings))

    await redis_store.pubsub_listen_forever(
        _INVALIDATE_CHANNEL, _on_message,
        name="business_settings invalidation subscriber",
        logger=log, on_cycle=_load_if_changed,
    )


_subscriber_task = None


def start_subscriber() -> None:
    """Запускает subscribe_invalidations как asyncio.create_task и держит
    ссылку в module-level переменной (защита от GC). Идемпотентно."""
    global _subscriber_task
    import asyncio as _aio
    if _subscriber_task is not None and not _subscriber_task.done():
        log.warning("business_settings subscribe_invalidations уже запущен — skip")
        return
    _subscriber_task = _aio.create_task(subscribe_invalidations())
    log.info("business_settings subscribe_invalidations: task создан (id=%s)",
             id(_subscriber_task))


# Загружаем при первом импорте (обычно из core.config).
_load()
