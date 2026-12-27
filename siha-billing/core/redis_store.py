"""Redis-based key-value store для коротких токенов и кешей (Sprint 3.B+).

Используется для:
  • entry tokens (от бота в /auth/from_bot/{token}) — Sprint 3.B
  • sessions revocation (Sprint 3.A пока без revocation, на будущее)
  • /sub cache (Sprint 3.C)

Изолирован от arq queue (REDIS_DB_ARQ=0) — отдельная логическая БД
(REDIS_DB_SESSIONS=2 по умолчанию).
"""

import logging

from redis.asyncio import Redis
from redis.asyncio.connection import BlockingConnectionPool

from core import config


log = logging.getLogger("redis_store")

_pool: BlockingConnectionPool | None = None
_redis: Redis | None = None


def create_pubsub_client(db: int | None = None) -> Redis:
    """Выделенный Redis-клиент под pub/sub — БЕЗ BlockingConnectionPool.

    Долгоживущий pubsub из shared pool (get_redis) в некоторых сценариях
    disconnect не возвращает соединение обратно; пул исчерпывается и
    entry_tokens/sessions начинают валиться с «No connection available».
    Свой клиент под pubsub гарантирует полную изоляцию от short-lived
    трафика.

    socket_keepalive + health_check_interval — раньше замечаем разрыв и
    переподключаемся (проверяет соединение раз в 30с, TCP-keepalive
    держит NAT-таблицу).

    НЕ слушай через `async for … in ps.listen()`: listen() читает без явного
    таймаута, поэтому socket_timeout ниже срабатывает на КАЖДОМ простое канала
    (invalidate молчит часами) → ложный реконнект + WARNING каждые N секунд.
    Для подписки используй общий `pubsub_listen_forever` (get_message(timeout=…),
    на простое возвращает None) — так сделано в business_settings / sub_settings /
    bot_content / site_content_store.
    """
    return Redis(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT, password=config.REDIS_PASSWORD,
        db=db if db is not None else config.REDIS_DB_SESSIONS,
        decode_responses=True,
        socket_keepalive=True,
        health_check_interval=30,
        # Таймауты ОБЯЗАТЕЛЬНЫ: без них команда (subscribe/ping) на «тихо
        # мёртвом» соединении читает ответ вечно. Полинг сообщений при этом НЕ
        # страдает — `pubsub_listen_forever` передаёт get_message(timeout=…)
        # явно, а явный timeout в redis-py имеет приоритет над socket_timeout
        # (и возвращает None вместо исключения).
        socket_timeout=config.PUBSUB_SOCKET_TIMEOUT_SEC,
        socket_connect_timeout=config.PUBSUB_CONNECT_TIMEOUT_SEC,
    )


async def pubsub_listen_forever(
    channel: str,
    on_message,
    *,
    name: str,
    logger,
    db: int | None = None,
    on_cycle=None,
) -> None:
    """Долгоживущая pub/sub-подписка с устойчивым реконнектом. Единая точка для
    всех hot-reload подписчиков (business_settings / sub_settings / bot_content).

    ПОЧЕМУ НЕ `async for … in ps.listen()`:
      • На «тихо мёртвом» соединении (NAT/LB выбросил сессию без RST) listen()
        читает без явного таймаута и висит ВЕЧНО: исключения нет → реконнекта
        нет → процесс навсегда остаётся со старым конфигом. Наружу это выходит
        как расхождение настроек между сервисами (в боте одна цена, на сайте
        другая), причём без единой ошибки в логах.
      • Просто добавить `socket_timeout` к listen() НЕЛЬЗЯ: listen() читает без
        явного таймаута, поэтому socket_timeout срабатывал бы на КАЖДОМ простое
        канала (канал invalidate молчит часами) → реконнект каждые N секунд.
      `get_message(timeout=…)` передаёт таймаут ЯВНО, а redis-py на явном
      таймауте возвращает None (не бросает) — простой каналу не мешает.

    Живость гарантируется ОГРАНИЧЕННЫМ ВРЕМЕНЕМ ЖИЗНИ соединения: раз в
    `PUBSUB_MAX_CONN_AGE_SEC` подписка пересоздаётся. Детерминированно, не
    зависит от внутренностей библиотеки, и заменяет «тихо мёртвое» соединение
    максимум за это время.

    `on_message(raw: dict)` — обработчик сообщения (может быть async).
    `on_cycle()` — необязательный хук на каждый (пере)коннект: страховка от
    ПОТЕРЯННОГО invalidate (например, перечитать конфиг по mtime).
    Backoff с jitter применяется на ЛЮБОМ пути выхода из итерации.
    """
    import asyncio
    import inspect
    import random

    poll = max(0.1, float(config.PUBSUB_POLL_TIMEOUT_SEC))
    max_age = max(30, int(config.PUBSUB_MAX_CONN_AGE_SEC))
    backoff = 1.0
    logger.info("%s: старт pub/sub loop (канал '%s')", name, channel)

    while True:
        client = None
        ps = None
        try:
            client = create_pubsub_client(db)
            ps = client.pubsub()
            await ps.subscribe(channel)
            logger.info("%s: подписан на '%s'", name, channel)
            backoff = 1.0                      # успешная подписка — сброс backoff
            if on_cycle is not None:
                res = on_cycle()
                if inspect.isawaitable(res):
                    await res
            started = asyncio.get_running_loop().time()
            while asyncio.get_running_loop().time() - started < max_age:
                raw = await ps.get_message(timeout=poll)
                if raw is None:
                    continue                   # простой канала — это норма
                if raw.get("type") != "message":
                    continue                   # подтверждение subscribe/pong
                try:
                    res = on_message(raw)
                    if inspect.isawaitable(res):
                        await res
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    # Ошибка ОБРАБОТЧИКА не должна разрывать подписку: иначе
                    # баг в on_message превращается в цикл реконнектов, и
                    # процесс перестаёт получать ПОСЛЕДУЮЩИЕ invalidate
                    # (тихое расхождение конфигурации — ровно то, что
                    # чинил L4).
                    logger.warning("%s: обработчик сообщения упал: %s", name, e)
            logger.debug("%s: плановое пересоздание подписки (age > %ss)", name, max_age)
            continue                           # плановый реконнект без backoff
        except asyncio.CancelledError:
            logger.info("%s: отмена, выхожу", name)
            raise
        except Exception as e:
            logger.warning("%s: pub/sub loop упал (%s) — реконнект", name, e)
        finally:
            # Порядок важен: сначала подписка, затем клиент. PubSub держит
            # соединение из пула клиента, и закрытие в обратном порядке
            # оставляло бы висеть ресурс.
            for closer in (ps, client):
                if closer is None:
                    continue
                try:
                    await closer.aclose()
                except Exception:
                    pass
        # Задержка ВНЕ try/finally — на любом пути выхода по ошибке.
        await asyncio.sleep(backoff + random.uniform(0, 0.5))
        backoff = min(backoff * 2, 30.0)


async def get_redis() -> Redis:
    """Lazy-init async Redis client. Использует SESSIONS DB.
    Никакие операции на старте модуля — фасонная init только при первом доступе."""
    global _pool, _redis
    if _redis is None:
        _pool = BlockingConnectionPool(
            host=config.REDIS_HOST,
            port=config.REDIS_PORT, password=config.REDIS_PASSWORD,
            db=config.REDIS_DB_SESSIONS,
            max_connections=20,
            timeout=2,
            decode_responses=True,
            socket_timeout=2,
            socket_connect_timeout=2,
        )
        _redis = Redis(connection_pool=_pool)
        log.info("Sessions Redis ready (db=%d)", config.REDIS_DB_SESSIONS)
    return _redis


async def setex(key: str, value: str, ttl_seconds: int) -> None:
    """SET с TTL. ttl_seconds < 1 → KeyError (нужно явное значение)."""
    if ttl_seconds < 1:
        raise ValueError(f"ttl_seconds must be >= 1, got {ttl_seconds}")
    r = await get_redis()
    await r.setex(key, ttl_seconds, value)


async def get(key: str) -> str | None:
    """GET (без удаления). Возвращает строку или None."""
    r = await get_redis()
    return await r.get(key)


async def getdel(key: str) -> str | None:
    """GETDEL — atomic GET + DEL. Идеально для one-time токенов: вернули
    значение и сразу удалили, никаких race conditions."""
    r = await get_redis()
    return await r.getdel(key)


async def delete(key: str) -> int:
    """DEL. Возвращает 1 если ключ был, 0 если не было."""
    r = await get_redis()
    return await r.delete(key)


async def incr(key: str) -> int:
    """INCR. Атомарный инкремент. Если ключа нет — создаётся со значением 1.
    Не выставляет TTL — long-lived counter (epoch revocation)."""
    r = await get_redis()
    return await r.incr(key)
