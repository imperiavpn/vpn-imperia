"""Почасовой жизненный цикл бонус-устройства (sihabonus.timer, раз в час).

В момент истечения бонуса (±1 час — точность сканера):
  • конвертит устройство в тариф-приёмник (`devices.bonus_convert_plan_id` — снимок при
    выдаче) и СРАЗУ списывает: месяц по сетке (обход-тариф) или день pro-rata (подневный);
  • нет денег / снят автопродление → конверсия + пауза (xray disable).
За ~12/4/1ч до истечения (`BONUS_REMINDER_HOURS`) шлёт напоминание, ТОЛЬКО если баланса не
хватает на списание (дедуп по (device,окно) в notification_log).

Решения — чистые `stores.bonus_lifecycle` (тест = боевой путь). Переиспользует месячную
цену/срок (`stores.bypass`), pro-rata (`stores.prorate`), списание/пауза (`users_store`),
уведомления (`stores.notifications`). Dry-run по умолчанию (`BONUS_LIFECYCLE_ENABLED=false`).

Конверсия в подневном биллинге (00:00, `stores.billing`) остаётся BACKSTOP: если воркер
выключен/сломан — устройства всё равно конвертятся ночью (без немедленного списания).
"""
from __future__ import annotations

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal

from core import config, db
from stores import (
    bonus_lifecycle,
    bypass,
    bypass_settings,
    notifications,
    users_store,
)

log = logging.getLogger("bonus_lifecycle")

# Бонус-устройства с приёмником, истёкшие ИЛИ близкие к истечению (в окне max threshold).
# Срок/остаток считаем в SQL (timestamptz-safe, без naive/aware сравнений в Python).
_SELECT = """
    SELECT d.id AS device_id, d.user_id, d.device_short, d.name AS device_name,
           COALESCE(d.auto_renew, TRUE) AS auto_renew,
           COALESCE(d.user_count, 1) AS user_count,
           d.bonus_convert_plan_id,
           rp.name AS receiver_name,
           COALESCE(rp.billing_period, 'day') AS receiver_period,
           rp.price_per_day::float8 AS receiver_price_day,
           rp.price_tiers AS receiver_price_tiers,
           (COALESCE(u.balance_main, 0) + COALESCE(u.balance_bonus, 0))::float8 AS balance,
           (d.expires_at <= NOW()) AS is_expired,
           EXTRACT(EPOCH FROM (d.expires_at - NOW())) / 3600.0 AS hours_left
      FROM devices d
      JOIN users u ON u.user_id = d.user_id
      JOIN plans rp ON rp.id = d.bonus_convert_plan_id
     WHERE COALESCE(d.is_bonus, FALSE) = TRUE
       AND d.expires_at IS NOT NULL
       AND d.expires_at <= NOW() + (INTERVAL '1 hour' * $1)
       -- Ленивая активация: бонус-подписку без первого /sub (activated_at IS NULL)
       -- почасовой lifecycle НЕ конвертит/не напоминает. Флаг OFF → все
       -- activated_at NOT NULL → без изменений.
       AND d.activated_at IS NOT NULL
"""


def _receiver_tier(r: dict):
    """(тир, сетка) приёмника для МЕСЯЧНОГО приёмника. Тир — `bypass.tier_for_new`:
    у бонус-устройства `user_count` обычно 1, а сетка приёмника может начинаться с
    БАЗОВОГО тира 2 (ПРЕМИУМ с дек-2026) → без этого цена была бы None и конверсия
    молча ставила подписку на ПАУЗУ вместо списания. Цена проверки = цена списания =
    цена, под которую ставим `user_count` (один источник)."""
    grid = bypass.effective_tier_prices(
        users_store._parse_price_tiers(r.get("receiver_price_tiers")))
    return bypass.tier_for_new(r.get("user_count"), grid), grid


def _receiver_price(r: dict, tier_prices: dict):
    """Цена ПЕРИОДА приёмника (Decimal|None): месячный → по сетке (БАЗОВЫЙ тир, если
    текущий ниже базы), подневный → price_per_day. Для проверки «хватает ли»;
    фактическое подневное списание — pro-rata."""
    if str(r.get("receiver_period") or "day") == "month":
        tier, grid = _receiver_tier(r)
        return bypass.bypass_price(tier, grid)
    pd = r.get("receiver_price_day")
    return Decimal(str(pd)) if pd is not None else None


async def _apply_conversion(pool, r: dict, action: str, charge: Decimal,
                            is_monthly: bool, now: datetime) -> None:
    """Конверсия устройства в приёмник + списание (renew) или пауза (pause)."""
    device_id = r["device_id"]
    user_id = int(r["user_id"])
    receiver = int(r["bonus_convert_plan_id"])
    # Месячный: expires_at = след. месяц (renew) / now (pause). Подневный: NULL (входит в 00:00).
    new_expiry = (bypass.next_monthly_expiry(now) if (is_monthly and action == "renew")
                  else now if is_monthly else None)
    # renew СО списанием → charge_activation ниже пишет expense-запись (она же — след
    # «переход тарифа»). Без списания (renew бесплатного приёмника / pause) переход
    # фиксируем отдельной amount-0 записью, чтобы он был виден в ЛК и без денег.
    charged_expense = action == "renew" and Decimal(str(charge)) > 0
    # Месячный приёмник: user_count приводим к тиру, по которому СПИСАЛИ (база сетки,
    # если бонусный user_count ниже) — иначе следующее продление не нашло бы цену
    # своего тира и подписка «повисла» бы на паузе.
    new_uc = _receiver_tier(r)[0] if is_monthly else None
    async with pool.acquire() as conn:
        async with conn.transaction():
            if charged_expense:
                await users_store.charge_activation(
                    conn, user_id, float(charge), "Окончание бонуса",
                    f"{r.get('device_short') or device_id[:8]} — переход на тариф "
                    f"{r.get('receiver_name') or ''}".strip())
            # data_quota_gb_bonus сбрасываем в 0: у приёмника своя базовая квота
            # (напр. 20 ГБ), докупленный/суммированный бонус пробного периода на
            # платный тариф не переносим (fresh start).
            await conn.execute(
                "UPDATE devices SET plan_id = $1, is_bonus = FALSE, "
                "bonus_convert_plan_id = NULL, data_quota_gb_bonus = 0, "
                "expires_at = $2, plan_changed_at = NOW(), "
                "user_count = COALESCE($5, user_count), "
                "is_paused = CASE WHEN $3 THEN TRUE ELSE is_paused END WHERE id = $4",
                receiver, new_expiry, (action == "pause"), device_id, new_uc)
            if not charged_expense:
                _title, _desc = bonus_lifecycle.bonus_convert_note(
                    action, r.get("device_short") or device_id[:8],
                    r.get("receiver_name"), bool(r.get("auto_renew", True)))
                await conn.execute(
                    "INSERT INTO transactions (user_id, type, title, description) "
                    "VALUES ($1, 'action', $2, $3)", user_id, _title, _desc)
    if action == "pause":
        try:
            async with pool.acquire() as conn:
                await users_store.pause_devices_xray_disable(conn, [device_id])
        except Exception as e:
            log.warning("pause xray disable dev=%s fail: %s", device_id, e)
        # Уведомить, что устройство отключено (раньше приходило только «за час
        # до», а само отключение — молча). fail-soft, вне транзакции.
        try:
            balance = float(r.get("balance") or 0)
            price = _receiver_price(r, bypass_settings.tier_prices())
            need = max(0.0, float(price) - balance) if price is not None else 0.0
            await notifications.notify_bonus_paused(
                user_id, r.get("device_short") or "—",
                ref_key=f"{device_id}:paused",
                plan_name=r.get("receiver_name") or "тариф",
                auto_renew=bool(r.get("auto_renew", True)), need=need)
        except Exception as e:
            log.warning("notify_bonus_paused dev=%s fail: %s", device_id, e)
    else:
        # RENEW (устройство активно) → пере-провижн totalGB на origin по НОВОМУ
        # тарифу-приёмнику: сбрасывает потраченный трафик и ставит новый лимит
        # (иначе на origin оставалась старая бонусная квота 0.5 ГБ, а ЛК/клиент
        # показывали 20 ГБ — расхождение источника истины).
        try:
            from stores import device_service
            async with pool.acquire() as conn:
                await device_service.reprovision_origin_quota(conn, user_id, device_id)
        except Exception as e:
            log.warning("reprovision after convert dev=%s fail: %s", device_id, e)


async def run_bonus_lifecycle() -> dict:
    enabled = bool(config.BONUS_LIFECYCLE_ENABLED)
    thresholds = bonus_lifecycle.parse_reminder_hours(config.BONUS_REMINDER_HOURS)
    max_h = max(thresholds) if thresholds else 12
    now = utc_now()
    tier_prices = bypass_settings.tier_prices()
    pool = await db.get_pool()
    stats = {"total": 0, "converted": 0, "charged": 0.0, "paused": 0,
             "reminded": 0, "dry_run": not enabled}

    async with pool.acquire() as conn:
        rows = [dict(r) for r in await conn.fetch(_SELECT, int(max_h))]
    stats["total"] = len(rows)

    converted_plan_ids: set[int] = set()
    reminders: list[tuple] = []

    for r in rows:
        is_monthly = str(r.get("receiver_period") or "day") == "month"
        period_price = _receiver_price(r, tier_prices)   # Decimal|None
        period_label = "месяц" if is_monthly else "день"
        balance = r["balance"]
        auto_renew = bool(r["auto_renew"])

        if r["is_expired"]:
            action, charge = bonus_lifecycle.bonus_lifecycle_charge(
                period_price, balance, auto_renew)
            # Подневное списание — pro-rata за остаток дня (не полный день). Если после
            # pro-rata баланса не хватает — пауза.
            if action == "renew" and not is_monthly and config.PRORATE_ENABLED:
                from stores import prorate
                charge = Decimal(str(prorate.prorate_amount(
                    float(period_price), utc_now(), config.PRORATE_ROUND_STEP)))
                if Decimal(str(balance)) < charge:
                    action, charge = "pause", Decimal("0")
            if not enabled:
                log.info("[dry-run] convert dev=%s → plan=%s action=%s charge=%s",
                         r["device_id"], r["bonus_convert_plan_id"], action, charge)
                continue
            try:
                await _apply_conversion(pool, r, action, charge, is_monthly, now)
                converted_plan_ids.add(int(r["bonus_convert_plan_id"]))
                stats["converted"] += 1
                if action == "renew":
                    stats["charged"] += float(charge)
                else:
                    stats["paused"] += 1
            except Exception as e:
                log.warning("convert dev=%s fail: %s", r["device_id"], e)
        else:
            # Напоминание — только при недоборе (auto_renew + balance<price).
            if bonus_lifecycle.reminder_underfunded(period_price, balance, auto_renew):
                bucket = bonus_lifecycle.bonus_reminder_bucket(r["hours_left"], thresholds)
                if bucket:
                    need = max(0.0, float(period_price) - float(balance))
                    reminders.append((r, bucket, float(period_price), need, period_label))

    # Напоминания — вне acquire (сетевые TG/email), fail-soft поштучно.
    for (r, bucket, price, need, period_label) in reminders:
        hours = max(1, int(round(float(r["hours_left"]))))
        if not enabled:
            log.info("[dry-run] remind dev=%s bucket=%s ~%dч need=%.2f",
                     r["device_id"], bucket, hours, need)
            continue
        try:
            res = await notifications.notify_bonus_expiry(
                int(r["user_id"]), r.get("device_short") or "—", hours,
                ref_key=f"{r['device_id']}:{bucket}",
                plan_name=r.get("receiver_name") or "тариф",
                price=price, period=period_label, need=need)
            if res.get("ok"):
                stats["reminded"] += 1
        except Exception as e:
            log.warning("notify_bonus_expiry dev=%s fail: %s", r["device_id"], e)

    # Ресинк серверов приёмников для сконвертированных (fire-and-forget).
    if enabled and converted_plan_ids:
        try:
            from core import arq_client
            for pid in converted_plan_ids:
                await arq_client.enqueue("resync_plan_assignments", plan_id=int(pid))
        except Exception as e:
            log.warning("resync after bonus-lifecycle convert fail: %s", e)

    if not enabled:
        log.info("DRY-RUN (BONUS_LIFECYCLE_ENABLED=false): решения посчитаны, "
                 "ничего не списано/не отключено/не отправлено")
    log.info("bonus lifecycle done: %s", stats)
    return stats


async def main() -> None:
    try:
        await run_bonus_lifecycle()
    finally:
        await db.close_pool()


if __name__ == "__main__":
    configure_logging(level=logging.INFO)
    asyncio.run(main())
