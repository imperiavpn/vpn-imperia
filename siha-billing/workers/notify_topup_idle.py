"""Уведомление «пополнил, но устройство не подключается» — отдельный воркер.

Шлём ТОЛЬКО пополнявшим (`transactions.type='income'`), у кого хотя бы одно
устройство не выходило в сеть > IDLE_HOURS (24ч) — по панельному сигналу
`devices.last_online_at`. Тайминг «через сутки после пополнения»: ongoing-режим
берёт юзеров, чьё последнее пополнение попало в окно [MIN, MAX) часов назад
(24..48). Логика выборки — в stores/topup_idle.py.

Запуск (раз в день, таймер sihanotify-topup-idle):
    python -m workers.notify_topup_idle

Дефолт NOTIFY_TOPUP_IDLE_ENABLED=False = DRY-RUN: воркер только логирует, кому
БЫ ушло, ничего не шлёт (как остальные notify-воркеры). Включить отправку —
NOTIFY_TOPUP_IDLE_ENABLED=true.

Разовый ручной прогон по ВСЕМ пополнявшим (окно игнорируется, отправка
принудительно) — scripts/notify_topup_idle_once.py:
    sudo systemctl start sihabackfill@notify_topup_idle_once

Дедуп — notification_log(user_id, 'topup_idle', ref_key), ref_key от времени
пополнения (одно уведомление на пополнение).
"""

from core.log_setup import configure_logging
import asyncio
import logging
import os

from core import config
from core import db
from stores import notifications
from stores import topup_idle


configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("notify_topup_idle")

_CONCURRENCY = 10


async def _process(sem, cand: dict) -> dict:
    async with sem:
        device_short = cand.get("device_short")
        if not device_short:
            return {"status": "skipped", "_uid": cand["user_id"]}
        ref_key = topup_idle.topup_idle_ref_key(cand["topup_at"], device_short)
        res = await notifications.notify_device_topup_idle(
            cand["user_id"], device_short, cand["device_id"], ref_key,
        )
        res["_uid"] = cand["user_id"]
        return res


async def main(all_mode: bool = False, force: bool = False) -> None:
    """all_mode=True — игнорировать окно «через сутки» (разовый прогон по всем
    пополнявшим). force=True — слать даже при NOTIFY_TOPUP_IDLE_ENABLED=False
    (ручной прогон). По умолчанию (крон) — уважает флаг: False = dry-run."""
    dry_run = not (config.NOTIFY_TOPUP_IDLE_ENABLED or force)
    pool = await db.get_pool()
    sent = skipped = failed = 0
    try:
        async with pool.acquire() as conn:
            cands = await topup_idle.topup_idle_candidates(
                conn,
                idle_hours=config.NOTIFY_TOPUP_IDLE_IDLE_HOURS,
                topup_min_hours=config.NOTIFY_TOPUP_IDLE_TOPUP_MIN_HOURS,
                topup_max_hours=config.NOTIFY_TOPUP_IDLE_TOPUP_MAX_HOURS,
                all_mode=all_mode,
            )
        log.info("notify_topup_idle: кандидатов=%d dry_run=%s all_mode=%s",
                 len(cands), dry_run, all_mode)
        if dry_run:
            for c in cands:
                log.info("[dry-run] uid=%s device=%s topup_at=%s",
                         c["user_id"], c.get("device_short"), c["topup_at"])
            return

        sem = asyncio.Semaphore(_CONCURRENCY)
        results = await asyncio.gather(
            *(_process(sem, c) for c in cands), return_exceptions=True,
        )
        for res in results:
            if isinstance(res, BaseException):
                failed += 1
                log.warning("notify_topup_idle task exception: %r", res)
                continue
            status = res.get("status")
            if status == "ok":
                sent += 1
                log.info("uid=%s topup_idle OK channel=%s",
                         res.get("_uid"), res.get("channel"))
            elif status == "skipped":
                skipped += 1
            else:
                failed += 1
                log.warning("uid=%s topup_idle FAIL: %s",
                            res.get("_uid"), res.get("error"))
        log.info("notify_topup_idle: sent=%d skipped=%d failed=%d",
                 sent, skipped, failed)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    # NOTIFY_TOPUP_IDLE_ALL=1 — разовый прогон по всем пополнявшим (без окна).
    _all = (os.getenv("NOTIFY_TOPUP_IDLE_ALL") or "").strip() in ("1", "true", "yes")
    asyncio.run(main(all_mode=_all))
