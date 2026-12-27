"""Only health and independent device rotation run on this worker."""
import logging
from datetime import datetime, UTC

from arq import cron
from arq.connections import RedisSettings
from stores import subscription_devices

from core import config

from core import db

log = logging.getLogger("worker")
logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


async def health_check(ctx) -> dict:
    """Confirm that the isolated worker accepts jobs."""
    now = datetime.now(UTC).isoformat()
    log.info("health_check: ts=%s job_id=%s", now, ctx.get("job_id"))
    return {"ok": True, "ts": now}

async def startup(ctx) -> None:
    """Start the isolated DB pool and listen for local configuration changes."""
    log.info("Worker startup: connecting to DB pool")
    ctx["db"] = await db.get_pool()
    from core import business_settings as _bs_hot
    _bs_hot.start_subscriber()


async def shutdown(ctx) -> None:
    """Вызывается при остановке воркера. Закрываем DB-пул аккуратно."""
    log.info("Worker shutdown")
    pool = ctx.get("db")
    if pool is not None:
        await pool.close()


async def maintain_devices(ctx):
    """Retry failed syncs and enforce expiry, lower tiers and the 72-hour deadline."""
    return await subscription_devices.sweep(ctx["db"])


class WorkerSettings:
    """Конфигурация arq воркера.

    Запуск через `arq workers.arq_worker.WorkerSettings` (CLI читает этот класс).
    """
    redis_settings = RedisSettings(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT, password=config.REDIS_PASSWORD,
        database=config.REDIS_DB_ARQ,
    )
    # The only scheduled task uses the local PostgreSQL node simulator.
    functions = [health_check]
    cron_jobs = [cron(maintain_devices, second=0, run_at_startup=True, unique=True)]
    on_startup = startup
    on_shutdown = shutdown
    max_jobs = 10
    keep_result = 3600
    poll_delay = 0.5
    job_timeout = 300
