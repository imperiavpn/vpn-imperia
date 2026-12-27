"""Единый асинхронный пул подключений к PostgreSQL.

Используется и веб-сервером (через app.state.db), и фоновыми утилитами
(billing, broadcast, скрипты миграции). Пул создаётся лениво при первом
обращении и переиспользуется в рамках процесса.

Sprint 1.A.3: подключаемся через PgBouncer transaction-mode (DB_PORT=6432
в .env). В этом режиме каждая транзакция может получить свой backend-коннект
из пула pgbouncer'а — поэтому prepared statements не работают (server-side
prepared statement привязан к конкретному backend-коннекту, при возврате в
пул и выдаче другому клиенту prepared statement пропадает).

statement_cache_size=0 — отключает asyncpg-кеш prepared statements, все
запросы летят как simple query. Небольшой overhead на разборе SQL каждый раз,
но это допустимая цена за multi-worker масштабирование (Sprint 1.A.5+).

ВАЖНО при работе через PgBouncer transaction mode:
  - НЕ использовать session-level SET (только SET LOCAL внутри транзакции)
  - НЕ использовать LISTEN/NOTIFY
  - НЕ использовать pg_advisory_lock (только pg_advisory_xact_lock —
    transaction-scoped, и он у нас используется для race-condition защиты)
  - Все эти ограничения проверены и соблюдены в текущем коде.

Если нужно вернуться напрямую на Postgres :5432 (например для отладки) —
достаточно поменять DB_PORT в .env и перезапустить сервисы. statement_cache_size=0
оставлять можно: даже при работе напрямую с Postgres это лишь тёплый
overhead, не баг.
"""

import asyncpg
from core import config


_pool: asyncpg.Pool | None = None


async def _check_profile(conn):
    if not await conn.fetchval(
        "SELECT current_setting('imperia.profile', true) = $1 AND current_database() = $2 "
        "AND current_user = $3", config.PROFILE, config.DB_NAME, config.DB_USER,
    ):
        raise RuntimeError("Connection is not the selected VPN Imperia database")


async def get_pool() -> asyncpg.Pool:
    """Вернуть существующий пул или создать новый."""
    global _pool
    if _pool is None or _pool._closed:
        _pool = await create_pool()
    return _pool


async def create_pool(
    *, min_size: int | None = None, max_size: int | None = None
) -> asyncpg.Pool:
    """Создать новый пул (для случаев, когда нужен изолированный экземпляр)."""
    return await asyncpg.create_pool(
        init=_check_profile,
        user=config.DB_USER,
        password=config.DB_PASS,
        database=config.DB_NAME,
        host=config.DB_HOST,
        port=config.DB_PORT,
        ssl=False,
        min_size=min_size if min_size is not None else config.DB_POOL_MIN,
        max_size=max_size if max_size is not None else config.DB_POOL_MAX,
        # Sprint 1.A.3: совместимость с PgBouncer transaction mode.
        statement_cache_size=0,
        # ⚠️ Зона СЕССИИ фиксируется ЯВНО. Колонки времени объявлены TIMESTAMP
        # (без зоны), поэтому `CURRENT_TIMESTAMP`/`NOW()` кладут в них время в
        # зоне сессии: при UTC — UTC (наша конвенция, см. core/utils.msk), при
        # Europe/Moscow — МСК. Сейчас сервер PG отдаёт UTC, но это настройка
        # ХОСТА: смени её — и новые строки поедут на 3 часа относительно старых
        # в ОДНОЙ колонке, что уже не починить рендером. Пин убирает эту
        # зависимость. ОС мастера живёт по МСК — на хранение это не влияет,
        # пользователю время конвертируется при показе (core/utils.msk_char).
        server_settings={"timezone": "UTC"},
    )


async def close_pool() -> None:
    """Закрыть глобальный пул (вызывается при остановке процесса)."""
    global _pool
    if _pool is not None and not _pool._closed:
        await _pool.close()
    _pool = None


async def connect() -> asyncpg.Connection:
    """Одиночное подключение — для коротких скриптов (миграции, billing CLI)."""
    conn = await asyncpg.connect(
        user=config.DB_USER,
        password=config.DB_PASS,
        database=config.DB_NAME,
        host=config.DB_HOST,
        port=config.DB_PORT,
        ssl=False,
        # Sprint 1.A.3: совместимость с PgBouncer transaction mode.
        statement_cache_size=0,
    )
    try:
        await _check_profile(conn)
    except BaseException:
        await conn.close()
        raise
    return conn


# ──────────── Advisory locks (Sprint 1.C) ────────────
# Защита от race conditions в одновременных операциях с балансом / устройствами
# / бонусами одного юзера. pg_advisory_xact_lock — transaction-scoped, лок
# автоматически отпускается на COMMIT/ROLLBACK. Совместим с PgBouncer
# transaction mode (не сессионный).
#
# Использование:
#     async with conn.transaction():
#         await db.lock_user(conn, user_id)
#         # ... любые SELECT/UPDATE/INSERT, защищённые от параллельных операций
#         # на этого user_id ...
#
# Любая другая транзакция, которая позовёт lock_user(same user_id), будет
# ждать commit/rollback текущей. Транзакции на других user_id не блокируются.


async def lock_user(conn, user_id: int) -> None:
    """Берёт transaction-scoped advisory lock на user_id.
    Должен вызываться внутри активной conn.transaction()."""
    await conn.execute("SELECT pg_advisory_xact_lock($1)", int(user_id))


async def lock_two_users(conn, user_id_a: int, user_id_b: int) -> None:
    """Для операций, затрагивающих двух юзеров (типично — реферальный бонус,
    где платит userA и получает бонус inviterB). Берёт locks в порядке
    возрастания user_id, чтобы исключить deadlock между T1(A→B) и T2(B→A).
    Если a == b — берётся один lock."""
    a, b = sorted([int(user_id_a), int(user_id_b)])
    await conn.execute("SELECT pg_advisory_xact_lock($1)", a)
    if a != b:
        await conn.execute("SELECT pg_advisory_xact_lock($1)", b)
