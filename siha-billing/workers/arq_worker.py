"""arq worker для фоновых задач SihaVPN.

Sprint 1.A.4: skeleton. Реальные задачи будут добавляться по мере роста:
  - Sprint 2.A   — reset rate-limit reputation (cron)
  - Sprint 3.C   — drain IP queue (cron, каждые 30s) ✅
  - Sprint 3.D   — refresh_user_topup_stats (cron, раз в час) ✅
  - Sprint 4.A   — retry_xray_ops (cron, каждые 60s) ✅
  - Sprint 4.A.5 — reconcile_xray_state (cron, раз в 6 часов) ✅

Запуск (для разработки):
    cd /opt/vpn_billing/backend
    venv/bin/arq workers.arq_worker.WorkerSettings

В проде запускается systemd-юнитами sihaworker@1 / sihaworker@2 (HA, оба
обрабатывают общую очередь, координация через Redis).
"""

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import hashlib
import json
from weakref import WeakValueDictionary
import logging
import os
import time
from datetime import datetime, UTC

from arq.connections import RedisSettings
from arq.cron import cron

from core import config

from core import db, arq_client

from stores import device_service

from core import metrics

from stores import promo_store

from stores import server_store

from stores import sub_cache

from workers import traffic_collector

from panel import xray_anti_share

from panel import xray_reconcile

from panel import xray_retry

from prometheus_client import start_http_server

log = logging.getLogger("worker")
configure_logging(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


async def health_check(ctx) -> str:
    """No-op task — для проверки что воркер живёт и принимает задачи.

    Дёрнуть из shell:
        echo "from arq import create_pool; from arq.connections import RedisSettings; \\
              import asyncio; \\
              async def m(): \\
                p = await create_pool(RedisSettings()); \\
                await p.enqueue_job('health_check'); \\
              asyncio.run(m())" | venv/bin/python
    """
    now = utc_now().isoformat()
    log.info("health_check: ts=%s job_id=%s", now, ctx.get("job_id"))
    return {"ok": True, "ts": now}


async def drain_sub_ip_queue(ctx) -> dict:
    """Sprint 3.C: дренируем Redis-очередь IP-логов в Postgres.
    На каждом /sub web-процесс пушит lpush sub:ipq (write-behind).
    Каждые 30s этот воркер batch-INSERT'ит их с ON CONFLICT DO UPDATE.

    На 2 worker инстансах cron с unique=True гарантирует выполнение
    одним из них — не дублируется.
    """
    started = time.monotonic()
    pool = ctx["db"]
    async with pool.acquire() as conn:
        processed = await sub_cache.drain_ip_queue(conn)
    elapsed = time.monotonic() - started
    if processed:
        log.info("drain_sub_ip_queue: %d IP-логов слиты за %.2fs", processed, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="drain_sub_ip_queue"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="drain_sub_ip_queue", result="ok"
        ).inc()
    except Exception:
        pass
    return {"ok": True, "processed": processed, "elapsed_s": round(elapsed, 2)}


async def reconcile_xray_state(ctx) -> dict:
    """Sprint 4.A.5: периодическая сверка DB↔xray. Сканирует все активные
    панели, сравнивает с devices в БД, enqueue'ит исправления в
    xray_pending_ops. Сам ничего не делает прямо в xray — только заполняет
    очередь, которую разгребает retry_xray_ops (каждые 30с).

    Запуск: раз в 6 часов. Защищает от drift'а (xray-панель рестартилась
    пока sihaweb лежал, админ что-то поправил руками в UI, half-state'ы).
    """
    started = time.monotonic()
    pool = ctx["db"]
    async with pool.acquire() as conn:
        stats = await xray_reconcile.reconcile(conn)
    elapsed = time.monotonic() - started
    log.info("reconcile_xray_state: %s за %.2fs", stats, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="reconcile_xray_state"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="reconcile_xray_state", result="ok"
        ).inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 2), **stats}


async def retry_xray_ops(ctx) -> dict:
    """Sprint 4.A: дренируем отложенные per-server xray-операции из таблицы
    xray_pending_ops. Каждый прогон забирает до 50 ready-to-run задач,
    пробует их выполнить и (success → DELETE) или (retry++ с backoff).
    Запуск: каждые 60s. На двух воркерах FOR UPDATE SKIP LOCKED не даёт
    взять одну задачу дважды."""
    started = time.monotonic()
    pool = ctx["db"]
    async with pool.acquire() as conn:
        stats = await xray_retry.drain(conn)
    elapsed = time.monotonic() - started
    if stats["processed"]:
        log.info("retry_xray_ops: %s за %.2fs", stats, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="retry_xray_ops"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="retry_xray_ops",
            result="ok" if not stats["dead"] else "with_dead",
        ).inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 2), **stats}


async def provision_resume(ctx, user_id: int, enable_device_ids=None,
                           disable_device_ids=None, reset_device_ids=None) -> dict:
    """Фоновая xray-часть резюма подписки (enable/disable клиентов + месячный
    reset&carry). Ставится из `maybe_resume_subscription` / `_reactivate_paused_device_monthly`
    (stores), чтобы синхронный HTTP-фан-аут на ноды НЕ держал платёжный вебхук/пополнение
    (масштаб на 100к). БД уже проставлена синхронно (источник правды), тут только ноды.
    Идемпотентно; per-server сбои enable → retry-mesh. fail-soft."""
    started = time.monotonic()
    pool = ctx["db"]
    res = {"enabled": 0, "disabled": 0, "reset": 0}
    try:
        async with pool.acquire() as conn:
            res = await device_service.apply_resume_xray(
                conn, int(user_id),
                enable_device_ids=enable_device_ids,
                disable_device_ids=disable_device_ids,
                reset_device_ids=reset_device_ids,
            )
    except Exception as e:
        log.exception("provision_resume user=%s failed: %s", user_id, e)
    elapsed = time.monotonic() - started
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="provision_resume").observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="provision_resume", result="ok").inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 2), **res}


async def cleanup_promocodes(ctx) -> dict:
    """П.13: раз в сутки физически удаляем промокоды которые:
       - исчерпаны (current_uses >= max_uses)
       - истекли (expires_at < NOW())
    Освобождает 5-char namespace (5^5=32^5 ≈ 33M — небольшой, но при
    массовых кампаниях наполняется). История активаций в
    user_promo_activations сохраняется (нет FK cascade), нужна для аудита
    и для кулдаун-проверки.

    Запуск: cron раз в сутки в 03:20 (смещение от других 0-min задач)."""
    started = time.monotonic()
    pool = ctx["db"]
    deleted = 0
    try:
        async with pool.acquire() as conn:
            deleted = await promo_store.cleanup_expired_and_exhausted(conn)
    except Exception as e:
        log.exception("cleanup_promocodes failed: %s", e)
    elapsed = time.monotonic() - started
    if deleted:
        log.info("cleanup_promocodes: удалено %s кодов за %.2fs", deleted, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="cleanup_promocodes"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="cleanup_promocodes", result="ok",
        ).inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 2), "deleted": deleted}


async def collect_traffic(ctx) -> dict:
    """П.10 v3: cron-обёртка для traffic_collector.

    Серверы обрабатываются ПОСЛЕДОВАТЕЛЬНО (было asyncio.gather → упирались
    в prepared statement race через PgBouncer transaction mode: параллельные
    asyncpg-conn'ы мультиплексируются на общие backend'ы, и
    `__asyncpg_stmt_1__` от conn1 сталкивается с `__asyncpg_stmt_1__` от
    conn2). На 3-5 серверах общее время всё равно измеряется секундами, а
    коллектор крутится каждые 30 мин — оптимизация тут не критична.

    Каждый server-цикл обёрнут в ЕДИНУЮ `conn.transaction()`: PgBouncer
    гарантирует один backend на всю транзакцию, prepared statements между
    SELECT'ами и COPY не конфликтуют. Внутренний `conn.transaction()` в
    collect_for_server становится savepoint'ом (asyncpg это поддерживает).
    """
    started = time.monotonic()
    pool = ctx["db"]
    servers = await server_store.get_active_servers()
    if not servers:
        log.info("collect_traffic: активных серверов нет")
        return {"ok": True, "elapsed_s": 0, "added": 0, "orphans": 0}

    total_added = 0
    total_orphans = 0
    for srv in servers:
        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    added, orphans = await traffic_collector.collect_for_server(
                        conn, dict(srv),
                    )
            total_added += added
            total_orphans += orphans
        except Exception as e:
            log.exception("collect_traffic %s: %s", srv.get("name"), e)

    from stores import term_quota
    await term_quota.reconcile(pool)

    # REFRESH MV user_traffic_total перенесён в workers/cleanup.py (04:05 МСК,
    # раз в сутки). На 50k юзеров без retention это full-scan миллиардов
    # строк за полсекунды каждые 30 мин → минуты блокировки. Админской
    # колонке «Трафик» суточной свежести хватает.
    elapsed = time.monotonic() - started
    log.info("collect_traffic: +%s снимков, %s orphans, за %.2fs",
             total_added, total_orphans, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="collect_traffic"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="collect_traffic",
            result="ok" if total_added else "empty",
        ).inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 2),
            "added": total_added, "orphans": total_orphans}


async def enforce_anti_share(ctx) -> dict:
    """П.12 v2: находит клиентов, активных одновременно на ≥2 серверах с
    разных IP, подтверждает через grace period (REQUIRED_CONFIRMATIONS
    подряд-тиков), затем kick'ает: bulkDisable → пауза 5с → bulkEnable.
    Kick, не бан: честный юзер (сменил Wi-Fi на 4G) переподключится
    автоматически через 10-20 сек; реальный шерильщик будет постоянно
    выбивать «второго» и наоборот.

    Запуск: cron каждые 3 минуты. Idempotent, fail-soft.

    Выключается флагом ANTI_SHARE_ENABLED (дефолт False): ссылки зашифрованы и
    привязаны к x-HWID, а heartbeat-окно onlines давало ложные кики при
    роуминге/failover. hot-reload — включить обратно можно из админки.
    """
    if not config.ANTI_SHARE_ENABLED:
        return {"ok": True, "disabled": True}
    started = time.monotonic()
    stats = await xray_anti_share.enforce_once()
    elapsed = time.monotonic() - started
    if stats.get("suspects") or stats.get("kicked") or stats.get("pending"):
        log.info("enforce_anti_share: %s за %.2fs", stats, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="enforce_anti_share"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="enforce_anti_share",
            result="ok" if not stats["failed_servers"] else "partial",
        ).inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 2), **stats}


async def refresh_user_topup_stats(ctx) -> dict:
    """Sprint 3.D: пересчитываем materialized view user_topup_stats.

    Хранит per-user агрегаты для админ-списка (topup_count/total/streak,
    device_count, daily_cost). CONCURRENTLY — чтобы не блокировать чтения
    из админки во время refresh'а. На пустую mview CONCURRENTLY не работает,
    но миграция создаёт её сразу с данными (без WITH NO DATA), поэтому
    первый и все последующие refresh'и идут в concurrent-режиме.

    Запуск: cron каждый час, минута 5.
    """
    started = time.monotonic()
    pool = ctx["db"]
    async with pool.acquire() as conn:
        await conn.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY user_topup_stats")
    elapsed = time.monotonic() - started
    log.info("refresh_user_topup_stats: завершено за %.2fs", elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="refresh_user_topup_stats"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="refresh_user_topup_stats", result="ok"
        ).inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 2)}


async def nightly_node_restart(ctx) -> dict:
    """Ночной профилактический рестарт x-ui на нодах (03:40), ПО ОЧЕРЕДИ с паузой.

    Панель 3x-ui изредка тихо деградирует (отвечает «record not found» на живых
    клиентов) и лечится рестартом — ночью чиним заранее, до жалоб в поддержку.
    Выключено по умолчанию (`NODE_NIGHTLY_RESTART_ENABLED=false`) → крон no-op'ит.
    Логика и последовательность — `node_orchestrator.restart_nodes_nightly`."""
    started = time.monotonic()
    try:
        from stores import node_orchestrator
        res = await node_orchestrator.restart_nodes_nightly(actor="cron")
    except Exception as e:                               # noqa: BLE001 — крон не падает
        log.exception("nightly_node_restart failed: %s", e)
        res = {"ok": False, "error": str(e)[:200]}
    elapsed = time.monotonic() - started
    log.info("nightly_node_restart: %s за %.1fs", res, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="nightly_node_restart").observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="nightly_node_restart",
            result="ok" if res.get("ok") else "fail").inc()
    except Exception:
        pass
    return res


# Two assignment jobs may overlap, but a device and its remote operations must not.
_DEVICE_TIMEOUT = 60


async def _device_batch(ctx, candidates, operation, apply, stats, started):
    from panel import xray_api
    from core import audit_log
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, 260 - (time.monotonic() - started))  # ARQ job_timeout = 300, reserve room for the report.
    slots = ctx.setdefault("device_slots", asyncio.Semaphore(5))
    panels = ctx.setdefault("panel_slots", asyncio.Semaphore(10))
    locks = ctx.setdefault("device_locks", WeakValueDictionary())
    panel_locks = ctx.setdefault("panel_locks", WeakValueDictionary())

    async def one(dev):
        failure_list = []
        ref = hashlib.sha256(str(dev["id"]).encode()).hexdigest()[:16]
        result = {"device_ref":ref, "nodes":failure_list}
        lock = locks.setdefault(dev["id"], asyncio.Lock())
        try:
            async with asyncio.timeout_at(deadline), lock, slots, asyncio.timeout(_DEVICE_TIMEOUT):
                if loop.time() >= deadline:
                    raise TimeoutError
                with xray_api.assignment_panels(panels, failure_list, panel_locks):
                    outcome = await apply(dev)
                result["status"] = "failed" if failure_list else outcome
                if failure_list:
                    result["cause"] = "partial_panel_failure"
        except Exception as exc:
            result.update(status="failed", cause=type(exc).__name__)
        return result

    rows = await asyncio.gather(*(one(d) for d in candidates), return_exceptions=True)
    for i, row in enumerate(rows):
        if isinstance(row, BaseException):
            row = rows[i] = dict(index=i, status="failed", cause=type(row).__name__)
        stats["scanned"] += 1
        stats[row["status"]] += 1
        if row["status"] == "failed":
            log.error("assignment op=%s plan=%s ref=%s cause=%s nodes=%s", operation,
                      stats.get("plan_id"), row.get("device_ref", i), row["cause"], row.get("nodes"))
    elapsed = time.monotonic() - started
    summary = dict(stats, ok=not stats["failed"], elapsed_s=round(elapsed, 2))
    report = dict(summary, results=rows)
    log.info("assignments op=%s summary=%s", operation, summary)
    try:
        metrics.arq_job_duration_seconds.labels(job_name=operation).observe(elapsed)
        metrics.arq_jobs_total.labels(job_name=operation, result="ok" if summary["ok"] else "partial").inc()
    except Exception as exc:
        log.warning("assignment metrics op=%s cause=%s", operation, type(exc).__name__)
    if ctx.get("assignment_worker"):
        await audit_log.log_action_bounded(ctx["db"], "assignment-worker", operation + ".result",
                                           details=summary)
        try:
            async with asyncio.timeout(5):
                await ctx["redis"].set("report:" + ctx["job_id"], await asyncio.to_thread(json.dumps, report),
                                       ex=3600)
        except Exception as exc:
            log.error("assignment report storage op=%s cause=%s", operation, type(exc).__name__)
    return report


async def nightly_rebalance(ctx, manual: bool = False) -> dict:
    """8.3: перераспределение устройств между серверами Smart Routing'а.

    По умолчанию НЕ гоняется по расписанию: `SMART_ROUTING_NIGHTLY_ENABLED=false`
    (устройства переезжают on-demand — add_device / «обновить ключ» садятся на
    наименее загруженный сервер). Крон 04:15 при выключенном флаге сразу
    no-op'ит. `manual=True` (ручной прогон из админки «Ребаланс сейчас»,
    enqueue из `/admin/api/rebalance/run`) флаг игнорирует и всегда работает —
    так же «мягко», через `apply_hysteresis_filter`.

    Идея: пул выдаёт «наименее нагруженный сервер на момент выбора». За день
    нагрузка мигрирует — юзеры, попавшие на server_A вчера при пустом
    server_B, могли уже не быть оптимально размещены. Ночной прогон
    вычисляет свежий резолв для каждого устройства и синхронизирует.

    Дизайн:
      • Из `devices` берём тех у кого plan_id NOT NULL, юзер не заморожен и
        не удалён; сортировка по `last_rebalanced_at NULLS FIRST` — сначала
        те кого давно (или никогда) не трогали.
      • Батчируем `NIGHTLY_REBALANCE_BATCH` устройств за прогон
        (по умолчанию 500), чтобы не устроить HTTP-шторм по панелям в 04:00.
      • Дёшёвый short-circuit: сначала сравниваем `resolve_servers_for_plan`
        vs `assigned_server_ids`; equal → просто обновляем метку времени.
        Только если различаются — вызываем `device_service.rebalance_device`
        (это уже add/remove в панелях).
      • Fail-soft: одна упавшая device'ина не рушит прогон; ошибка → INFO
        + счётчик failed.

    Запуск: cron 04:15 (только при SMART_ROUTING_NIGHTLY_ENABLED=true) ИЛИ
    ручной enqueue с manual=True. Смещение от cleanup_promocodes (03:20),
    reconcile_xray_state (:17) и collect_traffic (:45). Заведомо тише
    остальных cron'ов чтобы не пересечься."""
    if not manual and not config.SMART_ROUTING_NIGHTLY_ENABLED:
        log.info("nightly_rebalance: авто-ребаланс выключен "
                 "(SMART_ROUTING_NIGHTLY_ENABLED=false), пропуск")
        return {"ok": True, "skipped": "nightly disabled", "scanned": 0}

    from stores import server_store as _ss  # локально: избегаем циклов на top-level

    started = time.monotonic()
    pool = ctx["db"]
    batch = int(os.environ.get("NIGHTLY_REBALANCE_BATCH", "500") or 500)

    stats = {"scanned": 0, "no_op": 0, "rebalanced": 0,
             "hysteresis_blocked": 0, "skipped": 0, "failed": 0}
    async with asyncio.timeout(15), pool.acquire() as conn:
        candidates = await device_service.list_devices_needing_rebalance(
            conn, limit=batch,
        )

    resolve_cache = {}
    plan_locks = {}

    async def apply(dev):
        device_id, plan_id = dev["id"], int(dev["plan_id"] or 0)
        pools = dev.get("period_pools")
        opts = {"pool_ids":pools} if pools is not None else {}
        cache_key = (plan_id,tuple(pools) if pools is not None else None)
        assigned = list(dev["assigned_server_ids"] or [])
        # One lookup per plan, including when several devices share a cold cache.
        async with plan_locks.setdefault(cache_key, asyncio.Lock()):
            if cache_key not in resolve_cache:
                try:
                    async with pool.acquire() as conn:
                        resolve_cache[cache_key] = await _ss.resolve_servers_for_plan(conn, plan_id, **opts)
                except Exception as exc:
                    log.error("rebalance resolve plan=%d cause=%s", plan_id, type(exc).__name__)
                    resolve_cache[cache_key] = None
            raw = resolve_cache[cache_key]
        if raw is None:
            raise RuntimeError("plan lookup failed")
        async with pool.acquire() as conn:
            selected = raw
            if assigned and raw and config.SMART_ROUTING_HYSTERESIS_ENABLED:
                selected = await _ss.apply_hysteresis_filter(conn, plan_id, raw, assigned, device_id=device_id, **opts)
            if assigned and set(selected) == set(assigned):
                await conn.execute("UPDATE devices SET last_rebalanced_at = NOW() WHERE id = $1", device_id)
                return "hysteresis_blocked" if raw and set(raw) != set(assigned) else "no_op"
            result = await device_service.rebalance_device(
                conn, device_id, actor="nightly", resolved_ids=selected if raw else None)
            if result.get("skipped"):
                await conn.execute("UPDATE devices SET last_rebalanced_at = NOW() WHERE id = $1", device_id)
                return "skipped"
            return "rebalanced" if result.get("added") or result.get("removed") else "no_op"

    return await _device_batch(ctx, candidates, "nightly_rebalance", apply, stats, started)


async def resync_plan_assignments(ctx, plan_id: int) -> dict:
    """Пропагация изменения КОНФИГУРАЦИИ тарифа в `assigned_server_ids` (НЕ
    ребаланс нагрузки). Enqueue'ится при сохранении биндингов тарифа / состава
    пула / удалении сервера (admin). Раньше эти изменения подхватывал ночной
    cron; он выключен, а `/sub` теперь отдаёт `assigned` (не пере-резолвит на
    каждый запрос), поэтому нужен явный пропагатор — иначе убранная из тарифа
    нода «висит», а добавленная не появляется.

    Отличие от `nightly_rebalance`: липкий резолв (`server_store.sticky_resolution`)
    — прямые plan_servers отдаются всегда, а выбранный сервер ПУЛА сохраняется,
    пока он член пула (существующие устройства НЕ перекидываются по нагрузке).
    Идёт НЕЗАВИСИМО от `SMART_ROUTING_NIGHTLY_ENABLED` (это конфиг-пропагация).
    `plan_routing_data` тянется ОДИН раз на план; `sticky_resolution` крутится
    per-device в питоне. Fail-soft per-device."""
    from stores import server_store as _ss

    started = time.monotonic()
    pool = ctx["db"]
    batch = int(os.environ.get("RESYNC_BATCH", "2000") or 2000)
    stats = {"plan_id": int(plan_id), "scanned": 0, "no_op": 0,
             "resynced": 0, "skipped": 0, "failed": 0}

    async with asyncio.timeout(15), pool.acquire() as conn:
        direct_ids, pools = await _ss.plan_routing_data(conn, int(plan_id))
        candidates = await device_service.list_plan_devices_for_resync(
            conn, int(plan_id), limit=batch,
        )

    snapshots = {}
    snapshot_locks = {}

    async def apply(dev):
        assigned = list(dev["assigned_server_ids"] or [])
        routing = (direct_ids,pools)
        if dev.get("period_pools") is not None:
            key = tuple(dev["period_pools"])
            async with snapshot_locks.setdefault(key,asyncio.Lock()):
                if key not in snapshots:
                    async with pool.acquire() as conn:
                        snapshots[key] = await _ss.plan_routing_data(conn,int(plan_id),pool_ids=list(key))
                routing = snapshots[key]
        sticky = _ss.sticky_resolution(assigned, *routing)
        if assigned and set(sticky) == set(assigned):
            return "no_op"
        async with pool.acquire() as conn:
            result = await device_service.rebalance_device(
                conn, dev["id"], actor="resync", resolved_ids=sticky if sticky else None)
        if result.get("skipped"):
            return "skipped"
        return "resynced" if any(result.get(k) for k in ("added", "removed", "deferred_remove")) else "no_op"

    return await _device_batch(ctx, candidates, "resync_plan_assignments", apply, stats, started)


_RECONCILE_LOCK_KEY = "arq:lock:reconcile_pending_payments"


async def reconcile_pending_payments(ctx) -> dict:
    """Event-triggered реконсиляция pending-платежей Platega.

    Запускается ПО СОБЫТИЮ: при создании платежа web/bot делают
    arq_client.enqueue("reconcile_pending_payments") (см. core/arq_client).
    НЕ cron — не висит постоянно. Живёт пока есть pending в окне, потом
    умирает.

    Singleton через Redis SET NX: если цикл уже крутится — второй запуск
    сразу выходит (working-цикл на следующей итерации сам перечитает таблицу
    и подхватит только что созданный платёж). Лок с TTL — переживёт SIGKILL
    воркера (авто-освободится, следующий платёж перезапустит).

    Внутри: каждые PAYMENT_RECONCILE_INTERVAL_SEC опрашиваем Platega
    `GET /transaction/{id}` по всем pending в окне и применяем финальные
    статусы тем же apply_payment_status, что и webhook (идемпотентно,
    row-lock). Причина существования — callback Platega best-effort и может
    потеряться (docs/integrations/platega-api.md).

    Enqueue'ить с _job_timeout ≥ PAYMENT_RECONCILE_MAX_MINUTES*60 (глобальный
    job_timeout=300 иначе прибьёт длинный цикл) — это делает
    arq_client.enqueue_payment_reconcile().
    """
    from stores import payments, payment_reconcile

    if not config.PAYMENT_RECONCILE_ENABLED:
        return {"ok": True, "skipped": "disabled"}

    redis = ctx["redis"]
    pool = ctx["db"]
    max_sec = config.PAYMENT_RECONCILE_MAX_MINUTES * 60
    interval = config.PAYMENT_RECONCILE_INTERVAL_SEC
    window_min = config.PAYMENT_RECONCILE_WINDOW_MIN

    # Singleton-лок: TTL с запасом над дедлайном цикла.
    got = await redis.set(_RECONCILE_LOCK_KEY, b"1", ex=max_sec + 60, nx=True)
    if not got:
        return {"ok": True, "skipped": "already_running"}

    started = time.monotonic()
    checked = confirmed = canceled = errors = 0
    try:
        while True:
            async with pool.acquire() as conn:
                rows = await payment_reconcile.fetch_reconcilable(conn, window_min)
            for row in rows:
                checked += 1
                try:
                    data = await payments.get_transaction(
                        row["provider_payment_id"],
                        provider=row["provider"] or "platega",
                        order_id=row["order_id"] or "")
                except payments.PaymentError:
                    errors += 1
                    continue
                our_status = payments.map_any_status(
                    row["provider"] or "platega", data.get("status"))
                if our_status == "pending":
                    continue
                async with pool.acquire() as conn:
                    await payments.apply_payment_status(
                        conn, row, our_status, {"reconcile": data},
                    )
                if our_status == payments.STATUS_CONFIRMED:
                    confirmed += 1
                elif our_status == payments.STATUS_CANCELED:
                    canceled += 1
            # Пересчитываем остаток pending в окне и решаем — стоп или спим.
            async with pool.acquire() as conn:
                remaining = len(
                    await payment_reconcile.fetch_reconcilable(conn, window_min)
                )
            elapsed = time.monotonic() - started
            if payment_reconcile.should_stop(remaining, elapsed, max_sec):
                break
            await asyncio.sleep(interval)
    finally:
        try:
            await redis.delete(_RECONCILE_LOCK_KEY)
        except Exception:
            pass

    elapsed = time.monotonic() - started
    log.info("reconcile_pending_payments: checked=%s confirmed=%s canceled=%s "
             "errors=%s за %.1fs", checked, confirmed, canceled, errors, elapsed)
    try:
        metrics.arq_job_duration_seconds.labels(
            job_name="reconcile_pending_payments"
        ).observe(elapsed)
        metrics.arq_jobs_total.labels(
            job_name="reconcile_pending_payments",
            result="ok" if not errors else "with_errors",
        ).inc()
    except Exception:
        pass
    return {"ok": True, "elapsed_s": round(elapsed, 1), "checked": checked,
            "confirmed": confirmed, "canceled": canceled, "errors": errors}


async def startup(ctx) -> None:
    """Вызывается один раз при старте воркера. Инициализируем DB-пул
    (он шарится между всеми задачами через ctx["db"]).
    Также поднимаем metrics-сервер (Sprint 1.D.1)."""
    log.info("Worker startup: connecting to DB pool")
    ctx["db"] = await db.get_pool()
    # Hot-reload business_settings.json — cron nightly_rebalance и другие
    # задачи читают config.MIN_TOPUP_AMOUNT / BONUS_* — должны видеть
    # актуальные значения без рестарта sihaworker@.
    from core import business_settings as _bs_hot
    _bs_hot.start_subscriber()
    # METRICS_PORT передаётся systemd-юнитом: sihaworker@1 → 9092, @2 → 9093.
    # Без env var берём дефолт (полезно для CLI-запуска `arq worker_settings`).
    metrics_port = int(os.environ.get(
        "METRICS_PORT", str(config.METRICS_PORT_WORKER_DEFAULT),
    ))
    try:
        start_http_server(addr=config.METRICS_BIND, port=metrics_port)
        log.info("Metrics server: %s:%s/metrics", config.METRICS_BIND, metrics_port)
    except OSError as e:
        log.warning("Не смог поднять metrics server на %s:%s — %s",
                    config.METRICS_BIND, metrics_port, e)


async def shutdown(ctx) -> None:
    """Вызывается при остановке воркера. Закрываем DB-пул аккуратно."""
    log.info("Worker shutdown")
    pool = ctx.get("db")
    if pool is not None:
        await pool.close()


async def _assignment_start(ctx):
    for name in ("httpx", "httpcore", "asyncssh"):
        logging.getLogger(name).setLevel(logging.WARNING)
    async with asyncio.timeout(10):
        ctx["db"] = await db.get_pool()
        await ctx["db"].fetchval("SELECT 1")
    ctx.update(assignment_worker=True, device_slots=asyncio.Semaphore(5),
               panel_slots=asyncio.Semaphore(10), device_locks=WeakValueDictionary(),
               panel_locks=WeakValueDictionary())
    from stores import subscription_access
    ctx["access_monitor"] = asyncio.create_task(subscription_access.monitor(ctx))
    log.info("assignment worker ready queue=%s", arq_client.ASSIGN_QUEUE)


async def _assignment_stop(ctx):
    task = ctx.get("access_monitor")
    if task:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    from core import http_client
    async with asyncio.timeout(10):
        await http_client.close_xray_client()
        await db.close_pool()


class AssignmentWorkerSettings:
    """Assignments and term access delivery only. No inherited cron, charges or bots."""
    redis_settings = arq_client._redis_settings()
    queue_name = arq_client.ASSIGN_QUEUE
    health_check_key = arq_client.ASSIGN_HEARTBEAT
    health_check_interval = 5
    functions = [nightly_rebalance, resync_plan_assignments]
    cron_jobs = []
    on_startup = _assignment_start
    on_shutdown = _assignment_stop
    max_jobs = 2
    job_timeout = 300
    keep_result = 0  # Stable in-flight IDs. Separate sanitized reports expire in an hour.
    max_tries = 1
    retry_jobs = False
    timezone = UTC


class WorkerSettings:
    """Конфигурация arq воркера.

    Запуск через `arq workers.arq_worker.WorkerSettings` (CLI читает этот класс).
    """
    timezone = UTC
    redis_settings = RedisSettings(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT,
        database=config.REDIS_DB_ARQ,
    )
    functions = [health_check, refresh_user_topup_stats,
                 drain_sub_ip_queue, retry_xray_ops, reconcile_xray_state,
                 enforce_anti_share, collect_traffic, cleanup_promocodes,
                 nightly_rebalance, nightly_node_restart,
                 # Event-triggered (НЕ cron): enqueue при правке тарифа/пула из
                 # admin — пропагация конфигурации в assigned (липкий резолв).
                 resync_plan_assignments,
                 # Event-triggered (НЕ cron): enqueue при создании платежа
                 # из web/bot через core.arq_client. Singleton через Redis-лок.
                 reconcile_pending_payments,
                 # Event-triggered (НЕ cron): xray-часть резюма подписки (enable/
                 # disable + месячный reset&carry) вне синхронного пути вебхука.
                 provision_resume]
    # cron-расписание:
    #   refresh_user_topup_stats — каждый час в xx:05 (тяжёлая mview)
    #   drain_sub_ip_queue       — каждые 30s ({0, 30})
    #   retry_xray_ops           — каждые 30s ({0, 30}); при выкл/вкл
    #                              сервера в админке backlog'и
    #                              отрабатывают за ≤30с вместо 60с.
    #   reconcile_xray_state     — раз в 6 часов на минуте 17 (смещение
    #                              чтобы не совпадать с другими 0-min
    #                              cron'ами биллинга/traffic_collector).
    # При 2 sihaworker инстансах arq координирует cron через Redis-лок.
    cron_jobs = [
        cron(refresh_user_topup_stats, minute=5, run_at_startup=False),
        cron(drain_sub_ip_queue, second={0, 30}, run_at_startup=True),
        cron(retry_xray_ops, second={0, 30}, run_at_startup=True),
        cron(reconcile_xray_state, hour={0, 6, 12, 18}, minute=17,
             run_at_startup=False),
        # П.12: anti-share — каждые 3 минуты. Смещение по секундам чтобы
        # не совпадать с retry_xray_ops (у него {0, 30}). onlines-запросы
        # дёшевые (один POST на сервер), но лишний пик нагрузки не нужен.
        cron(enforce_anti_share,
             minute={2, 5, 8, 11, 14, 17, 20, 23, 26, 29,
                     32, 35, 38, 41, 44, 47, 50, 53, 56, 59},
             second={15}, run_at_startup=False),
        # П.10 v3: сбор трафика — каждые 2 часа (снижаем нагрузку на
        # 3x-ui панели и БД для 50k+ юзеров). Сейчас 12 запусков/сутки
        # вместо 48 (было каждые 30 мин) → в 4 раза меньше записей в
        # device_traffic_snapshots. Списание в 00:00 не использует трафик
        # (списывает по количеству устройств × price_per_day), админ
        # видит трафик со свежестью до 2 часов — этого хватает.
        # REFRESH MV user_traffic_total теперь в workers/cleanup.py
        # (раз в сутки в 04:05), а не после каждого collect_traffic.
        # Ставим на «45 сек» чтобы не пересекаться с retry_xray_ops (:00, :30)
        # и anti-share (:15). run_at_startup=True даёт первый снапшот сразу
        # после рестарта воркера — админ видит свежие цифры через минуту.
        cron(collect_traffic,
             hour={0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22},
             minute={0}, second={45},
             run_at_startup=True),
        # П.13: очистка промокодов — раз в сутки в 03:20 (тихое время,
        # смещение от других 0-min cron'ов). Освобождает 5-char namespace
        # промокодов от exhausted/expired записей.
        cron(cleanup_promocodes, hour={3}, minute={20},
             run_at_startup=False),
        # 8.3: ночной rebalance по Smart Routing — 04:15. Смещение от
        # cleanup_promocodes (03:20), reconcile_xray_state (:17) и
        # collect_traffic (:45), чтобы HTTP-нагрузка на 3x-ui панели
        # разносилась во времени. Ограничен NIGHTLY_REBALANCE_BATCH
        # устройствами за прогон (по умолчанию 500) — при 30k+ база
        # заведомо покроется несколькими ночами через сортировку по
        # last_rebalanced_at NULLS FIRST.
        cron(nightly_rebalance, hour={4}, minute={15},
             run_at_startup=False),
        # 03:40 — до ребаланса (04:15) и до биллинга, в самый тихий час; ноды
        # перезапускаются ПО ОЧЕРЕДИ с паузой, поэтому прогон растянут.
        cron(nightly_node_restart, hour={3}, minute={40},
             run_at_startup=False),
    ]
    on_startup = startup
    on_shutdown = shutdown
    # Максимум одновременно выполняемых задач в одном воркере.
    # При 2 sihaworker инстансах общий параллелизм = 2 × max_jobs.
    max_jobs = 10
    # Хранить результаты задач 1 час (для inspection через redis-cli).
    keep_result = 3600
    # Интервал опроса очереди если пусто. 0.5s = быстрый отклик при
    # появлении новых задач, без overhead'а на пустом воркере.
    poll_delay = 0.5
    # Используем default arq:queue — чтобы простой enqueue_job() из любого
    # места (web, bot, smoke-тесты) попадал к этому воркеру без явной
    # передачи queue. Если в будущем понадобится разделить очереди по
    # приоритетам — поднимем второй WorkerSettings с custom queue_name.
    # При hard kill (SIGKILL) недоделанная задача через 5 мин считается
    # «висящей» и может быть переподнята другим воркером.
    job_timeout = 300
