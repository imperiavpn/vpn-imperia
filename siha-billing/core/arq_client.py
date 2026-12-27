"""Тонкий клиент для постановки arq-задач из web/bot процессов.

arq_worker.py — сторона исполнения (WorkerSettings). Здесь — сторона
enqueue: кэшируемый пул к тому же Redis (arq:queue по умолчанию) и
fail-soft обёртка `enqueue`, чтобы фоновая задача никогда не роняла
основной поток (создание платежа не должно падать из-за недоступного
Redis).
"""

from __future__ import annotations

import logging

from arq import create_pool
from arq.connections import RedisSettings

from core import config

log = logging.getLogger("arq_client")

_pool = None


def _redis_settings() -> RedisSettings:
    return RedisSettings(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT, password=config.REDIS_PASSWORD,
        database=config.REDIS_DB_ARQ,
    )


async def get_pool():
    """Ленивая инициализация пула enqueue (шарится в рамках процесса)."""
    global _pool
    if _pool is None:
        _pool = await create_pool(_redis_settings())
    return _pool


async def enqueue(job_name: str, *args, **kwargs):
    """Поставить задачу в очередь. Fail-soft: при любой ошибке (Redis лёг,
    сеть) логируем WARNING и возвращаем None — вызывающий поток продолжает
    работу. Возвращает arq Job или None."""
    if job_name != "health_check":
        return None
    try:
        pool = await get_pool()
        return await pool.enqueue_job(job_name, *args, **kwargs)
    except Exception as e:
        log.warning("enqueue %s failed: %s", job_name, e)
        return None
