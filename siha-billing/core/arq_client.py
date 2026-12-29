"""Тонкий клиент для постановки arq-задач из web/bot процессов.

arq_worker.py — сторона исполнения (WorkerSettings). Здесь — сторона
enqueue: кэшируемый пул к тому же Redis (arq:queue по умолчанию) и
fail-soft обёртка `enqueue`, чтобы фоновая задача никогда не роняла
основной поток (создание платежа не должно падать из-за недоступного
Redis).
"""

from __future__ import annotations

import asyncio
import logging

from arq import create_pool
from arq.connections import RedisSettings

from core import config

log = logging.getLogger("arq_client")

_pool = None


def _redis_settings() -> RedisSettings:
    return RedisSettings(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT,
        database=config.REDIS_DB_ARQ,
    )


async def get_pool():
    """Ленивая инициализация пула enqueue (шарится в рамках процесса)."""
    global _pool
    if _pool is None:
        _pool = await create_pool(_redis_settings())
    return _pool


# Isolated queue. Never let the limited admin worker consume payment or cron jobs.
ASSIGN_QUEUE = "imperia:assignments:v1"
ASSIGN_HEARTBEAT = ASSIGN_QUEUE + ":health"
ASSIGN_JOBS = {"nightly_rebalance", "resync_plan_assignments"}


class AssignmentUnavailable(RuntimeError):
    """Safe, operator-facing error without credentials or raw connection details."""


async def require_assignment_worker():
    try:
        async with asyncio.timeout(4):
            redis = await get_pool()
            if await redis.pttl(ASSIGN_HEARTBEAT) > 0:
                return redis
    except Exception as exc:
        log.error("assignments heartbeat failure cause=%s", type(exc).__name__)
        raise AssignmentUnavailable("Не удалось проверить воркер назначений. Проверьте Redis.") from exc
    log.error("assignments heartbeat missing")
    raise AssignmentUnavailable("Воркер назначений недоступен. Проверьте imperia-assignments.service.")


async def enqueue_assignment(job_name, **kwargs):
    if job_name not in ASSIGN_JOBS:
        raise ValueError("unexpected assignment job")
    redis = await require_assignment_worker()
    identity = f"{ASSIGN_QUEUE}:{job_name}:{int(kwargs.get('plan_id', 0))}"
    try:
        async with asyncio.timeout(4):
            job = await redis.enqueue_job(job_name, _queue_name=ASSIGN_QUEUE, _job_id=identity,
                                          _expires=3600, **kwargs)
    except Exception as exc:
        log.error("assignments enqueue job=%s cause=%s", identity, type(exc).__name__)
        raise AssignmentUnavailable("Redis не подтвердил постановку задачи. Проверьте журнал воркера.") from exc
    if job is None:
        log.warning("assignments duplicate job=%s", identity)
        raise AssignmentUnavailable("Эта задача уже в очереди или выполняется.")
    return job


async def enqueue(job_name: str, *args, **kwargs):
    """Поставить задачу в очередь. Fail-soft: при любой ошибке (Redis лёг,
    сеть) логируем WARNING и возвращаем None — вызывающий поток продолжает
    работу. Возвращает arq Job или None."""
    try:
        if job_name in ASSIGN_JOBS:
            return await enqueue_assignment(job_name, **kwargs)
        pool = await get_pool()
        return await pool.enqueue_job(job_name, *args, **kwargs)
    except Exception as e:
        log.warning("enqueue %s failed: %s", job_name, e)
        return None


async def enqueue_payment_reconcile():
    """Триггерим event-triggered реконсайлер pending-платежей при создании
    платежа (web/bot). Fire-and-forget, fail-soft.

    Ключевое: свой `_job_timeout` = PAYMENT_RECONCILE_MAX_MINUTES*60 + запас,
    иначе глобальный WorkerSettings.job_timeout=300с прибьёт длинный цикл на
    5-й минуте. Дедуп самого цикла — Redis-лок внутри джобы (не _job_id,
    чтобы keep_result не блокировал повторный enqueue следующего платежа)."""
    timeout = config.PAYMENT_RECONCILE_MAX_MINUTES * 60 + 120
    return await enqueue("reconcile_pending_payments", _job_timeout=timeout)
