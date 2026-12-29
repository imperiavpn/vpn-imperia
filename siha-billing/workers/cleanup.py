"""Retention: чистит «мёртвые» данные старше N дней, архивирует трафик.

Запуск: `sihacleanup.timer` → `python -m workers.cleanup` (04:00 МСК,
после sihaautodelete в 03:30). Категория задачи — обслуживание, не
биллинг: задержка часов допустима, атомарности не требуется.

Что делает:

  1. **Архив трафика.** Перед DELETE'ом старых snapshot'ов агрегируем
     их delta_up/delta_down по device_id и добавляем в
     `devices.lifetime_traffic_up/down_bytes`. Так админский показатель
     «всего X ГБ» не обнуляется — MV `user_traffic_total` читает и
     свежие snapshots и lifetime bytes.

  2. **DELETE старых записей** (батчами по CLEANUP_BATCH_SIZE):
        • device_traffic_snapshots  — детализация трафика (сумма в lifetime)
        • notification_log          — история дедупа уведомлений
        • audit_log                 — админские действия
        • subscription_telemetry    — записи /sub-запросов
        • device_ip_log             — история IP устройств

  3. **НЕ трогает** (юзер видит эту историю):
        • transactions          — «История» в ЛК/боте
        • payments              — платёжные webhook'и, финансы
        • devices_history       — история удалений устройств в админке

  4. **REFRESH MV** `user_traffic_total` — раз в сутки, здесь. Убрано
     из traffic_collector: тот делал REFRESH каждые 30 мин, на 50k
     юзеров это full-scan миллиардов строк = минуты блокировки. Раз
     в сутки достаточно для админской колонки «Трафик».

Feature-flag `CLEANUP_ENABLED=false` дефолт → dry-run: считаем сколько
бы удалили, ничего не трогаем. Включать после проверки логов.

Ошибка на одной таблице изолирована в try/except — остальные фазы
идут дальше. Каждая массовая операция пишется в audit_log с
who='cleanup'.
"""

from __future__ import annotations

from core.log_setup import configure_logging
import asyncio
import logging

from core import audit_log
from core import config
from core import db


configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("cleanup")


# ── SQL: архив трафика ──

# UPSERT-style: суммируем дельты старее retention → добавляем в
# devices.lifetime_bytes. Один SQL-стейтмент, без per-device round-trip.
_SQL_ARCHIVE_TRAFFIC = """
WITH old_agg AS (
    SELECT device_id,
           COALESCE(SUM(delta_up_bytes), 0)::bigint   AS up,
           COALESCE(SUM(delta_down_bytes), 0)::bigint AS down
      FROM device_traffic_snapshots
     WHERE captured_at < NOW() - ($1::int * INTERVAL '1 day')
     GROUP BY device_id
)
UPDATE devices d
   SET lifetime_traffic_up_bytes   = d.lifetime_traffic_up_bytes   + o.up,
       lifetime_traffic_down_bytes = d.lifetime_traffic_down_bytes + o.down
  FROM old_agg o
 WHERE d.id = o.device_id
   AND (o.up > 0 OR o.down > 0)
"""


# ── Retention DELETE'ы (батч + возврат числа удалённых) ──
# Стандартный «безопасный DELETE через ctid» — блокирует только сами
# строки, не блокирует таблицу. Батч в CLEANUP_BATCH_SIZE (10k) —
# компромисс между latency и локами.

_BATCH_DELETES = {
    "device_traffic_snapshots": (
        "DELETE FROM device_traffic_snapshots WHERE ctid IN ("
        "SELECT ctid FROM device_traffic_snapshots "
        "WHERE captured_at < NOW() - ($1::int * INTERVAL '1 day') "
        "LIMIT $2)"
    ),
    "notification_log": (
        "DELETE FROM notification_log WHERE ctid IN ("
        "SELECT ctid FROM notification_log "
        "WHERE sent_at < NOW() - ($1::int * INTERVAL '1 day') "
        "LIMIT $2)"
    ),
    # In-app колокольчик (таблица notifications) — чистим только СИСТЕМНЫЕ
    # (created_by='system': balance/devices_paused/nudge/авто-удаление),
    # ручные admin-кампании (created_by='admin') не трогаем. notification_views
    # уходят каскадом по FK. Горизонт — NOTIFY_INAPP_TTL_DAYS (не общий
    # retention), передаётся отдельным вызовом _cleanup_table в main().
    "notifications": (
        "DELETE FROM notifications WHERE ctid IN ("
        "SELECT ctid FROM notifications "
        "WHERE created_by = 'system' "
        "AND created_at < NOW() - ($1::int * INTERVAL '1 day') "
        "LIMIT $2)"
    ),
    "audit_log": (
        "DELETE FROM audit_log WHERE ctid IN ("
        "SELECT ctid FROM audit_log "
        "WHERE ts < NOW() - ($1::int * INTERVAL '1 day') "
        "LIMIT $2)"
    ),
    "subscription_telemetry": (
        "DELETE FROM subscription_telemetry WHERE ctid IN ("
        "SELECT ctid FROM subscription_telemetry "
        "WHERE created_at < NOW() - ($1::int * INTERVAL '1 day') "
        "LIMIT $2)"
    ),
    "device_ip_log": (
        # device_ip_log хранит per-IP пару (device_id, ip) с first_seen_at /
        # last_seen_at (обновляется при каждом визите с того же IP через UPSERT).
        # Retention смотрим на last_seen_at — если IP не появлялся N дней,
        # запись бесполезна для anti-share.
        "DELETE FROM device_ip_log WHERE ctid IN ("
        "SELECT ctid FROM device_ip_log "
        "WHERE last_seen_at < NOW() - ($1::int * INTERVAL '1 day') "
        "LIMIT $2)"
    ),
}


# Для dry-run: сколько бы удалили, без изменений.
_COUNT_TO_DELETE = {
    "device_traffic_snapshots": (
        "SELECT COUNT(*) FROM device_traffic_snapshots "
        "WHERE captured_at < NOW() - ($1::int * INTERVAL '1 day')"
    ),
    "notification_log": (
        "SELECT COUNT(*) FROM notification_log "
        "WHERE sent_at < NOW() - ($1::int * INTERVAL '1 day')"
    ),
    "notifications": (
        "SELECT COUNT(*) FROM notifications "
        "WHERE created_by = 'system' "
        "AND created_at < NOW() - ($1::int * INTERVAL '1 day')"
    ),
    "audit_log": (
        "SELECT COUNT(*) FROM audit_log "
        "WHERE ts < NOW() - ($1::int * INTERVAL '1 day')"
    ),
    "subscription_telemetry": (
        "SELECT COUNT(*) FROM subscription_telemetry "
        "WHERE created_at < NOW() - ($1::int * INTERVAL '1 day')"
    ),
    "device_ip_log": (
        "SELECT COUNT(*) FROM device_ip_log "
        "WHERE last_seen_at < NOW() - ($1::int * INTERVAL '1 day')"
    ),
}


async def _archive_traffic(pool, retention_days: int, dry_run: bool) -> int:
    """Прибавляет старые дельты в devices.lifetime_bytes. Возвращает
    число обновлённых устройств. В dry-run не изменяет БД, только
    считает сколько бы устройств затронуто."""
    async with pool.acquire() as conn:
        if dry_run:
            row = await conn.fetchval(
                "SELECT COUNT(DISTINCT device_id) FROM device_traffic_snapshots "
                "WHERE captured_at < NOW() - ($1::int * INTERVAL '1 day')",
                retention_days,
            )
            return int(row or 0)
        result = await conn.execute(_SQL_ARCHIVE_TRAFFIC, retention_days)
        # asyncpg возвращает 'UPDATE N' — парсим N
        try:
            return int(result.split()[-1])
        except (ValueError, IndexError):
            return 0


async def _cleanup_table(pool, table: str, retention_days: int,
                          batch_size: int, dry_run: bool) -> int:
    """Батчево удаляет старые строки. Возвращает всего удалённых.
    В dry-run возвращает СКОЛЬКО БЫ удалили."""
    if dry_run:
        async with pool.acquire() as conn:
            n = await conn.fetchval(_COUNT_TO_DELETE[table], retention_days)
        return int(n or 0)

    sql = _BATCH_DELETES[table]
    total_deleted = 0
    while True:
        async with pool.acquire() as conn:
            result = await conn.execute(sql, retention_days, batch_size)
        try:
            deleted = int(result.split()[-1])
        except (ValueError, IndexError):
            deleted = 0
        total_deleted += deleted
        if deleted < batch_size:
            break
        # yield event loop между батчами, чтобы не занять его надолго
        await asyncio.sleep(0)
    return total_deleted


async def _refresh_mv(pool) -> None:
    """REFRESH MATERIALIZED VIEW user_traffic_total. CONCURRENTLY —
    чтобы не блокировать SELECT'ы админки во время пересчёта. Fallback
    на обычный REFRESH если CONCURRENTLY отказывает (первый REFRESH
    после CREATE — MV пустой, CONCURRENTLY требует существующих строк)."""
    async with pool.acquire() as conn:
        try:
            await conn.execute(
                "REFRESH MATERIALIZED VIEW CONCURRENTLY user_traffic_total"
            )
        except Exception as e:
            log.warning("REFRESH CONCURRENTLY failed (%s), fallback non-concurrent", e)
            await conn.execute("REFRESH MATERIALIZED VIEW user_traffic_total")


async def main() -> None:
    pool = await db.get_pool()
    retention = int(config.CLEANUP_RETENTION_DAYS)
    batch = int(config.CLEANUP_BATCH_SIZE)
    enabled = bool(config.CLEANUP_ENABLED)
    dry_run = not enabled

    log.info(
        "cleanup start: enabled=%s retention_days=%d batch_size=%d",
        enabled, retention, batch,
    )
    if dry_run:
        log.info("DRY-RUN: ничего не удаляется, только подсчёт "
                 "(set CLEANUP_ENABLED=true чтобы удалять)")

    stats: dict[str, int] = {}
    try:
        # 1. Архив трафика (только если реальный прогон — иначе теряем сумму
        # два раза при последующем реальном запуске).
        try:
            devs = await _archive_traffic(pool, retention, dry_run)
            stats["archive_devices"] = devs
            log.info("archive_traffic: %s %d devices",
                     "would update" if dry_run else "updated", devs)
        except Exception as e:
            log.exception("archive_traffic failed: %s", e)

        # 2. DELETE-ы. Порядок неважен, но снапшоты первыми (самые
        # объёмные и от них зависит REFRESH MV в фазе 3).
        for table in ("device_traffic_snapshots",
                       "notification_log",
                       "audit_log",
                       "subscription_telemetry",
                       "device_ip_log"):
            try:
                n = await _cleanup_table(pool, table, retention, batch, dry_run)
                stats[table] = n
                verb = "would delete" if dry_run else "deleted"
                log.info("%s: %s %d rows", table, verb, n)
            except Exception as e:
                log.exception("%s cleanup failed: %s", table, e)
                stats[table] = -1

        # 2b. In-app колокольчик (notifications) — свой горизонт TTL, не общий
        # retention: системные уведомления живут NOTIFY_INAPP_TTL_DAYS.
        inapp_ttl = int(config.NOTIFY_INAPP_TTL_DAYS)
        try:
            n = await _cleanup_table(pool, "notifications", inapp_ttl, batch, dry_run)
            stats["notifications"] = n
            verb = "would delete" if dry_run else "deleted"
            log.info("notifications (system, ttl=%dd): %s %d rows", inapp_ttl, verb, n)
        except Exception as e:
            log.exception("notifications cleanup failed: %s", e)
            stats["notifications"] = -1

        # 3. REFRESH MV user_traffic_total (реальный прогон).
        if not dry_run:
            try:
                await _refresh_mv(pool)
                log.info("user_traffic_total: refreshed")
            except Exception as e:
                log.exception("REFRESH user_traffic_total failed: %s", e)

        # 4. Audit log — только если реально что-то удалили.
        if not dry_run and any(v > 0 for v in stats.values() if v is not None):
            try:
                async with pool.acquire() as conn:
                    await audit_log.log_action(
                        conn, "cleanup", "retention.cleanup",
                        target=f"retention_days={retention}",
                        details=stats,
                    )
            except Exception as e:
                log.warning("audit_log write failed: %s", e)

        log.info("cleanup done: %s", stats)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
