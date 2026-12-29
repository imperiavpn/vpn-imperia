"""Auto-delete: раз в сутки чистит «мёртвые» устройства и аккаунты.

Запуск: `sihaautodelete.timer` → `python -m workers.auto_delete` (03:30 МСК).
Категория задачи — оптимизация/уведомления (не биллинг). Задержка допустима,
идемпотентность и best-effort важнее атомарности. Расчёт нагружен на SQL,
не на per-user счётчики — линейно по числу юзеров.

Пять фаз (в порядке выполнения):

  1. WARN устройства (за 48ч до auto-delete)
  2. WARN устройства (за 24ч до auto-delete)
  3. DELETE устройства у юзеров, чей ЛК остановлен ≥ N дней
  4. WARN юзеров (48ч и 24ч до soft-delete)
  5. SOFT-DELETE юзеров (is_inactive + balance=0 + MIN(даты) ≥ N)
  6. NOTIFY unused devices (ЛК активен, /sub молчит ≥ N дней) — не удаляем

Флаги:
  AUTO_DELETE_DEVICES_ENABLED  — если False, устройства не трогаем и
    уведомления по ним не шлём (dry-run: только логи «удалил бы X»).
  AUTO_DELETE_USERS_ENABLED    — то же для soft-delete юзеров.

Дедуп уведомлений — через notification_log.ref_key:
  warn: `devauto-{48|24}h-{stopped_date}` / `useauto-{48|24}h-{inactive_date}`
  unused: `{device_id}-{yyyy-wNN}` (недельный слот).

Ошибка на одном юзере/устройстве в try/except → continue; целый проход
не роняется. Каждое реальное действие пишется в audit_log с
who='auto_delete'.
"""

from __future__ import annotations

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import logging
from datetime import date, datetime

from core import audit_log
from core import config
from core import db
from core import error_log
from panel import xray_api
from panel import xray_retry
from stores import auto_delete
from stores import notifications
from stores import notifications_store
from stores import sub_cache
from stores import users_store


configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("auto_delete")


_WARN_HOURS = (48, 24)


# Минимальная цена дня из активных публичных тарифов — динамический
# балансный порог для soft-delete (юзер с 3₽ на балансе, тарифом 7₽/день
# не может даже день продержаться → под auto-delete). Fallback на
# config.PRICE_PER_DEVICE если тарифов нет / все private.
_SQL_MIN_PRICE = """
SELECT MIN(price_per_day)::float8 AS min_price
FROM plans
WHERE COALESCE(is_active, TRUE) = TRUE
  AND COALESCE(is_private, FALSE) = FALSE
  AND price_per_day > 0
"""


async def _resolve_min_price(pool) -> float:
    async with pool.acquire() as conn:
        raw = await conn.fetchval(_SQL_MIN_PRICE)
    v = float(raw or 0)
    if v <= 0:
        v = float(config.PRICE_PER_DEVICE) if config.PRICE_PER_DEVICE else 0.0
    return v


def _week_ref_key(today: date) -> str:
    """ISO-неделя: `YYYY-wNN`. Дедуп уведомлений «устройство простаивает»
    per-week: воркер бежит ежедневно, но в notification_log попадёт одна
    запись на устройство в неделю."""
    iso_year, iso_week, _ = today.isocalendar()
    return f"{iso_year}-w{iso_week:02d}"


def _stopped_date_key(stopped_at) -> str:
    """Ключ дедупа warn'ов: дата остановки ЛК. При восстановлении и
    повторной остановке `subscription_stopped_at` обновится → новый ключ →
    warn'ы поедут заново (что и требуется)."""
    if isinstance(stopped_at, datetime):
        return stopped_at.strftime("%Y-%m-%d")
    return str(stopped_at)[:10]


# ─────────────────── ФАЗА 1-2: WARN устройств ───────────────────────────

async def _warn_devices_batch(sem, uid: int, days_stopped: int,
                              n_devices: int, hours: int,
                              stopped_at) -> dict:
    ref_key = f"devauto-{hours}h-{_stopped_date_key(stopped_at)}"
    async with sem:
        result = await notifications.notify_devices_deletion_warning(
            uid, hours, days_stopped, n_devices, ref_key,
        )
        # in-app колокольчик; dedup_key = ref_key (тот же слот)
        try:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await notifications_store.notify_nudge_inapp(
                    conn, uid, "auto_dev_warn",
                    f"⏳ Через {hours}ч удаление устройств",
                    f"Пополни баланс, иначе {n_devices} устройств будут "
                    f"удалены с VPN-панелей.",
                )
        except Exception as e:
            log.warning("in-app auto_dev_warn uid=%s: %s", uid, e)
        result["_uid"] = uid
        return result


async def _phase_warn_devices(sem, pool, threshold_days: int,
                              hours: int) -> dict:
    async with pool.acquire() as conn:
        rows = await auto_delete.stopped_users_for_warning(
            conn, threshold_days, hours,
        )
    log.info("warn devices %dh: %d candidates", hours, len(rows))
    if not rows:
        return {"sent": 0, "skipped": 0, "failed": 0}
    tasks = [
        _warn_devices_batch(
            sem,
            int(r["user_id"]),
            int(r["days_stopped"] or 0),
            int(r["n_devices"] or 0),
            hours,
            r["subscription_stopped_at"],
        )
        for r in rows
    ]
    return _aggregate(await asyncio.gather(*tasks, return_exceptions=True))


# ─────────────────── ФАЗА 3: DELETE устройств ───────────────────────────

async def _delete_user_devices(sem, uid: int, n_devices: int) -> dict:
    """Снимает все устройства юзера: тот же путь, что модалка админа →
    кнопка «удалить устройство» на каждом. Идентично admin.api_device_delete
    (users_store.delete_device + xray_api.remove_client_by_email + sub_cache
    + xray_retry.enqueue_op при фейле). Плюс запись в audit_log.
    """
    async with sem:
        deleted = 0
        failed = 0
        pool = await db.get_pool()
        try:
            async with pool.acquire() as conn:
                from stores.subscription_policy import protected
                if await protected(conn,uid):
                    return {"status":"skipped","_uid":uid}
                user_short = await conn.fetchval(
                    "SELECT user_short FROM users WHERE user_id = $1", uid,
                )
                device_rows = await conn.fetch(
                    "SELECT id, panel_email, device_short FROM devices "
                    "WHERE user_id = $1 AND device_short IS NOT NULL",
                    uid,
                )
            if not device_rows:
                return {"status": "skipped", "_uid": uid}

            for drow in device_rows:
                did = drow["id"]
                dshort = drow["device_short"]
                email = drow.get("panel_email") or users_store.email_for_device(user_short, dshort) \
                    if user_short else None
                try:
                    async with pool.acquire() as conn:
                        removed = await users_store.delete_device(conn, uid, did)
                        if not removed:
                            continue
                        await audit_log.log_action(
                            conn, "auto_delete",
                            "device.auto_delete",
                            target=f"user_id={uid} device={did}",
                            details={
                                "short_id": removed.get("short_id"),
                                "device_short": removed.get("device_short"),
                                "reason": "lk_stopped_over_threshold",
                            },
                        )
                    await sub_cache.invalidate_device(str(did))
                    if email:
                        try:
                            failed_ids = await xray_api.remove_client_by_email(email)
                            if failed_ids:
                                async with pool.acquire() as conn:
                                    for sid in failed_ids:
                                        await xray_retry.enqueue_op(
                                            conn, "remove", sid, email,
                                            error="initial remove failed (auto_delete)",
                                        )
                        except Exception as e:
                            await error_log.log_error(
                                "auto_delete: xray remove failed",
                                source="workers.auto_delete", level="warning",
                                details=f"user_id={uid} email={email}: "
                                        f"{type(e).__name__}: {e}",
                            )
                    deleted += 1
                except Exception as e:
                    failed += 1
                    log.warning("auto_delete device uid=%s device=%s: %s",
                                uid, did, e)
            # Уведомление о свершившемся удалении — best-effort, не блокирует.
            if deleted > 0:
                try:
                    async with pool.acquire() as conn:
                        await notifications_store.notify_nudge_inapp(
                            conn, uid, "auto_dev_done",
                            "🗑 Подписки удалены",
                            f"{deleted} подписок удалено из-за долгой "
                            "остановки ЛК. Пополни баланс — сможешь завести заново.",
                        )
                except Exception as e:
                    log.debug("in-app auto_dev_done uid=%s: %s", uid, e)
            return {"status": "ok", "_uid": uid,
                    "deleted": deleted, "failed": failed}
        except Exception as e:
            log.warning("auto_delete user uid=%s: %s", uid, e)
            return {"status": "failed", "_uid": uid, "error": str(e)}


async def _phase_delete_devices(sem, pool, threshold_days: int) -> dict:
    async with pool.acquire() as conn:
        rows = await auto_delete.stopped_users_for_device_deletion(
            conn, threshold_days,
        )
    log.info("delete devices: %d users qualified (LK stopped ≥%d days)",
             len(rows), threshold_days)
    if not rows:
        return {"users": 0, "devices_deleted": 0, "devices_failed": 0}
    if not config.AUTO_DELETE_DEVICES_ENABLED:
        total_devices = sum(int(r["n_devices"] or 0) for r in rows)
        log.info("DRY-RUN: would delete %d devices across %d users "
                 "(set AUTO_DELETE_DEVICES_ENABLED=true to actually delete)",
                 total_devices, len(rows))
        return {"users": len(rows), "devices_deleted": 0,
                "devices_failed": 0, "dry_run_devices": total_devices}
    tasks = [
        _delete_user_devices(sem, int(r["user_id"]), int(r["n_devices"] or 0))
        for r in rows
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    users = 0
    dev_ok = 0
    dev_fail = 0
    for res in results:
        if isinstance(res, BaseException):
            log.warning("delete_devices task exception: %r", res)
            continue
        if res.get("status") == "ok":
            users += 1
            dev_ok += int(res.get("deleted") or 0)
            dev_fail += int(res.get("failed") or 0)
    return {"users": users, "devices_deleted": dev_ok,
            "devices_failed": dev_fail}


# ─────────────────── ФАЗА 4: WARN юзеров ────────────────────────────────

async def _warn_user_batch(sem, uid: int, days_qualified: int,
                            hours: int) -> dict:
    # ref_key берём по неделе — inactive_since/stopped_at могут быть далеко
    # в прошлом и не обновляться; недельный дедуп при этом всё равно даст
    # ровно одно 48h и одно 24h предупреждение в цикле.
    week = _week_ref_key(utc_now().date())
    ref_key = f"useauto-{hours}h-{week}"
    async with sem:
        result = await notifications.notify_user_deletion_warning(
            uid, hours, days_qualified, ref_key,
        )
        try:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await notifications_store.notify_nudge_inapp(
                    conn, uid, "auto_user_warn",
                    f"⏳ Через {hours}ч удаление аккаунта",
                    "Бот заблокирован, ЛК остановлен, баланс 0. Открой ЛК "
                    "или разблокируй бота — иначе аккаунт будет удалён.",
                )
        except Exception as e:
            log.warning("in-app auto_user_warn uid=%s: %s", uid, e)
        result["_uid"] = uid
        return result


async def _phase_warn_users(sem, pool, threshold_days: int,
                             hours: int, min_price: float) -> dict:
    async with pool.acquire() as conn:
        rows = await auto_delete.users_for_soft_delete_warning(
            conn, threshold_days, hours, min_price,
        )
    log.info("warn users %dh: %d candidates", hours, len(rows))
    if not rows:
        return {"sent": 0, "skipped": 0, "failed": 0}
    tasks = [
        _warn_user_batch(sem, int(r["user_id"]),
                         int(r["days_qualified"] or 0), hours)
        for r in rows
    ]
    return _aggregate(await asyncio.gather(*tasks, return_exceptions=True))


# ─────────────────── ФАЗА 5: SOFT-DELETE юзеров ─────────────────────────

async def _soft_delete_user(sem, uid: int) -> dict:
    async with sem:
        pool = await db.get_pool()
        try:
            async with pool.acquire() as conn:
                from stores.subscription_policy import protected
                if await protected(conn,uid):
                    return {"status":"skipped","_uid":uid}
                user_short = await conn.fetchval(
                    "SELECT user_short FROM users WHERE user_id = $1", uid,
                )
                device_rows = await conn.fetch(
                    "SELECT panel_email, device_short FROM devices "
                    "WHERE user_id = $1 AND device_short IS NOT NULL",
                    uid,
                )
                xray_emails = [
                    r.get("panel_email") or users_store.email_for_device(user_short, r["device_short"])
                    for r in device_rows if user_short
                ]
                device_ids = await users_store.soft_delete_user(conn, uid)
                await audit_log.log_action(
                    conn, "auto_delete", "user.auto_soft_delete",
                    target=f"user_id={uid}",
                    details={"removed_devices": len(device_ids),
                             "reason": "inactive_and_stopped_over_threshold"},
                )
            # Кеши /sub
            for did in device_ids:
                try:
                    await sub_cache.invalidate_device(str(did))
                except Exception as e:
                    log.debug("sub_cache.invalidate uid=%s did=%s: %s",
                              uid, did, e)
            # Панели
            failed_pairs: list[tuple[int, str]] = []
            for email in xray_emails:
                try:
                    fids = await xray_api.remove_client_by_email(email)
                    failed_pairs.extend((sid, email) for sid in (fids or []))
                except Exception as e:
                    await error_log.log_error(
                        "auto_delete: xray remove failed (user soft-delete)",
                        source="workers.auto_delete", level="warning",
                        details=f"user_id={uid} email={email}: "
                                f"{type(e).__name__}: {e}",
                    )
            if failed_pairs:
                async with pool.acquire() as conn:
                    for sid, em in failed_pairs:
                        await xray_retry.enqueue_op(
                            conn, "remove", sid, em,
                            error="initial remove failed (auto soft-delete user)",
                        )
            return {"status": "ok", "_uid": uid,
                    "removed_devices": len(device_ids)}
        except Exception as e:
            log.warning("auto soft-delete uid=%s: %s", uid, e)
            return {"status": "failed", "_uid": uid, "error": str(e)}


async def _phase_delete_users(sem, pool, threshold_days: int,
                               min_price: float) -> dict:
    async with pool.acquire() as conn:
        rows = await auto_delete.users_for_soft_delete(
            conn, threshold_days, min_price,
        )
    log.info("soft-delete users: %d candidates (both dates ≥%d days)",
             len(rows), threshold_days)
    if not rows:
        return {"users": 0, "devices_removed": 0}
    if not config.AUTO_DELETE_USERS_ENABLED:
        log.info("DRY-RUN: would soft-delete %d users "
                 "(set AUTO_DELETE_USERS_ENABLED=true to actually delete)",
                 len(rows))
        return {"users": 0, "devices_removed": 0, "dry_run_users": len(rows)}
    tasks = [_soft_delete_user(sem, int(r["user_id"])) for r in rows]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    ok = 0
    devs = 0
    for res in results:
        if isinstance(res, BaseException):
            log.warning("soft_delete task exception: %r", res)
            continue
        if res.get("status") == "ok":
            ok += 1
            devs += int(res.get("removed_devices") or 0)
    return {"users": ok, "devices_removed": devs}


# ─────────────────── ФАЗА 6: NOTIFY unused devices ──────────────────────

async def _notify_unused_batch(sem, uid: int, device_short: str,
                               price_per_day: float, days_unused: int,
                               device_id: str, name: str = "",
                               billing_period: str = "day",
                               auto_renew: bool = True) -> dict:
    week = _week_ref_key(utc_now().date())
    ref_key = f"{device_id}-{week}"
    is_month = (billing_period or "day") == "month"
    async with sem:
        result = await notifications.notify_device_unused(
            uid, device_short or device_id[:4].upper(),
            price_per_day, days_unused, ref_key,
            device_id=device_id, name=name,
            billing_period=billing_period, auto_renew=auto_renew,
        )
        # Пропущено (месячная с выкл автопродлением) → и в ЛК-колокольчик не дублируем.
        if result.get("status") == "skipped":
            result["_uid"] = uid
            return result
        try:
            pool = await db.get_pool()
            short = device_short or device_id[:4].upper()
            # Месячная: списание раз в месяц → про автопродление, НЕ «₽/день» (0 у месячной).
            body = ("Давно не используется. Если не нужна — отключите "
                    "автопродление, чтобы не списалось за следующий месяц."
                    if is_month else
                    f"Давно не подключалось. Удали если не "
                    f"нужно — {price_per_day:.2f}₽/день.")
            async with pool.acquire() as conn:
                await notifications_store.notify_nudge_inapp(
                    conn, uid, "auto_dev_unused",
                    f"💤 Подписка {short} простаивает", body,
                )
        except Exception as e:
            log.debug("in-app auto_dev_unused uid=%s: %s", uid, e)
        result["_uid"] = uid
        return result


async def _phase_notify_unused(sem, pool, threshold_days: int) -> dict:
    async with pool.acquire() as conn:
        rows = await auto_delete.unused_devices_for_notification(
            conn, threshold_days,
        )
    log.info("notify unused devices: %d candidates (≥%d days no /sub)",
             len(rows), threshold_days)
    if not rows:
        return {"sent": 0, "skipped": 0, "failed": 0}
    tasks = [
        _notify_unused_batch(
            sem, int(r["user_id"]), r["device_short"] or "",
            float(r["price_per_day"] or 0), int(r["days_unused"] or 0),
            str(r["device_id"]), name=(r.get("name") or ""),
            billing_period=(r.get("billing_period") or "day"),
            auto_renew=bool(r.get("auto_renew", True)),
        )
        for r in rows
    ]
    return _aggregate(await asyncio.gather(*tasks, return_exceptions=True))


# ─────────────────── Helpers ────────────────────────────────────────────

def _aggregate(results) -> dict:
    sent = 0
    skipped = 0
    failed = 0
    for res in results:
        if isinstance(res, BaseException):
            failed += 1
            log.warning("auto_delete task exception: %r", res)
            continue
        st = res.get("status")
        if st == "ok":
            sent += 1
        elif st == "skipped":
            skipped += 1
        else:
            failed += 1
    return {"sent": sent, "skipped": skipped, "failed": failed}


# ─────────────────── main ───────────────────────────────────────────────

async def main() -> None:
    pool = await db.get_pool()
    sem = asyncio.Semaphore(int(config.AUTO_DELETE_CONCURRENCY))
    dev_days = int(config.AUTO_DELETE_DEVICE_LK_STOPPED_DAYS)
    user_days = int(config.AUTO_DELETE_USER_INACTIVE_DAYS)
    unused_days = int(config.AUTO_DELETE_DEVICE_UNUSED_NOTIFY_DAYS)

    min_price = await _resolve_min_price(pool)
    log.info(
        "auto_delete start: devices_enabled=%s users_enabled=%s "
        "dev_days=%d user_days=%d unused_days=%d min_price=%.2f concurrency=%d",
        config.AUTO_DELETE_DEVICES_ENABLED,
        config.AUTO_DELETE_USERS_ENABLED,
        dev_days, user_days, unused_days, min_price,
        int(config.AUTO_DELETE_CONCURRENCY),
    )

    try:
        # 1-2. WARN devices (48h → 24h)
        if config.AUTO_DELETE_DEVICES_ENABLED:
            for hrs in _WARN_HOURS:
                r = await _phase_warn_devices(sem, pool, dev_days, hrs)
                log.info("phase warn_devices %dh: sent=%d skipped=%d failed=%d",
                         hrs, r.get("sent", 0), r.get("skipped", 0),
                         r.get("failed", 0))

        # 3. DELETE devices
        r = await _phase_delete_devices(sem, pool, dev_days)
        log.info("phase delete_devices: %s", r)

        # 4. WARN users (48h → 24h) — балансный порог = min_price (сравнение
        # с MIN(price_per_day), а не с 0: юзеры после хоть одного пополнения
        # редко имеют ровно ноль на балансе).
        if config.AUTO_DELETE_USERS_ENABLED:
            for hrs in _WARN_HOURS:
                r = await _phase_warn_users(sem, pool, user_days, hrs, min_price)
                log.info("phase warn_users %dh: sent=%d skipped=%d failed=%d",
                         hrs, r.get("sent", 0), r.get("skipped", 0),
                         r.get("failed", 0))

        # 5. SOFT-DELETE users
        r = await _phase_delete_users(sem, pool, user_days, min_price)
        log.info("phase soft_delete_users: %s", r)

        # 6. NOTIFY unused devices (не удаляет)
        if config.AUTO_DELETE_DEVICES_ENABLED:
            r = await _phase_notify_unused(sem, pool, unused_days)
            log.info("phase notify_unused: sent=%d skipped=%d failed=%d",
                     r.get("sent", 0), r.get("skipped", 0), r.get("failed", 0))

    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
