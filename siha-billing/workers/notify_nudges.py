"""Nudge-уведомления: раз в 14 дней follow-up для трёх сценариев.

Запуск (раз в день, отдельным таймером sihanotify-nudges — сразу после
sihanotify-balance, чтобы не пересекались):
    python -m workers.notify_nudges

Логика по каждому юзеру (is_deleted=FALSE, зареган ≥ 14 дней назад):

    1. `has_balance`
       — устройств 0, баланс ≥ MIN(plans.price_per_day) активных публичных
         тарифов → «попробуй, у тебя уже есть баланс».

    2. `no_balance`
       — устройств 0, баланс < MIN(price_per_day) → «позови друга (реф-бонус
         динамический) или пополни».

    3. `stopped`
       — устройства есть, subscription_stopped=TRUE **и** прошло ≥ 2 дня
         с момента остановки (иначе конфликт с one-shot balance_stopped:
         пусть юзер сначала получит основное сообщение, follow-up через 14).

Cadence — 14 дней. Реализация: `ref_key = f"nudge-YYYY-fXX"`, где XX =
порядковый номер 14-дневного слота от начала года. Дедупликация в
notification_log(user_id, kind, ref_key) автоматически подавляет повторы
внутри одного слота (когда запустят несколько раз в течение недели).

Стоп-условия автоматические:
  • Добавил устройство → выходит из выборки 1/2 (не устройств уже нет,
    device_count > 0), попадает только в 3 если подписка stopped.
  • Пополнил и подписка возобновилась → subscription_stopped=FALSE →
    выходит из выборки 3.

Тексты — bot_content (`nudge_*_tg`, `nudge_*_subj`), с fallback на
константы в stores/notifications.py. Каналы: TG-приоритет → email fallback
(promo, подавляется ENABLE_PROMO_EMAILS=false) + колокольчик в ЛК.
"""

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import logging
from datetime import date

from core import config
from core import db
from stores import notifications
from stores import notifications_store


configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("notify_nudges")


# 1) Юзеры без устройств (зареганы >= 14 дней). PRICE_PER_DEVICE fallback
#    — если у тарифа нет price_per_day. Балансовый порог считается позже
#    в Python по актуальному MIN(price_per_day).
_SQL_NO_DEVICES = """
SELECT u.user_id,
       (u.balance_main + u.balance_bonus)::float8 AS balance
FROM users u
LEFT JOIN devices d ON d.user_id = u.user_id
WHERE u.is_deleted = FALSE
  AND COALESCE(u.is_inactive, FALSE) = FALSE
  AND u.created_at <= NOW() - INTERVAL '14 days'
GROUP BY u.user_id, u.balance_main, u.balance_bonus
HAVING COUNT(d.id) = 0
"""

# 2) Юзеры с остановленной подпиской (stopped ≥ 2 дней назад — чтобы
#    не пересекаться с one-shot balance_stopped первого дня).
_SQL_STOPPED = """
SELECT u.user_id,
       COUNT(d.id)::int AS n_devices,
       COALESCE(
         SUM(COALESCE(p.price_per_day, $1::numeric)), 0
       )::float8 AS daily_cost
FROM users u
JOIN devices d ON d.user_id = u.user_id
LEFT JOIN plans p ON p.id = d.plan_id
WHERE u.is_deleted = FALSE
  AND COALESCE(u.is_inactive, FALSE) = FALSE
  AND COALESCE(u.subscription_stopped, FALSE) = TRUE
  AND u.subscription_stopped_at <= NOW() - INTERVAL '2 days'
GROUP BY u.user_id
HAVING COUNT(d.id) > 0
"""

# Минимальная стоимость дня — по активным публичным тарифам. Если тарифов
# нет — fallback на config.PRICE_PER_DEVICE (dev-defaultCV). NULL /
# NUMERIC(0) корректно свернутся к нулю → в вызывающем коде проверка.
_SQL_MIN_PRICE = """
SELECT MIN(price_per_day)::float8 AS min_price
FROM plans
WHERE COALESCE(is_active, TRUE) = TRUE
  AND COALESCE(is_private, FALSE) = FALSE
  AND price_per_day > 0
"""


_CONCURRENCY = 10


def _fortnight_ref_key(today: date) -> str:
    """`nudge-YYYY-fXX` — 14-дневный слот. День 1-14 → f00, 15-28 → f01, …
    Автоматически даёт one-per-user per 14 days (в БД notification_log)."""
    day_of_year = today.timetuple().tm_yday
    fortnight = (day_of_year - 1) // 14
    return f"nudge-{today.year}-f{fortnight:02d}"


async def _process_no_device(sem, uid: int, balance: float,
                             min_price: float, ref_key: str) -> dict:
    """has_balance / no_balance — выбор по balance vs min_price."""
    async with sem:
        if min_price > 0 and balance >= min_price:
            result = await notifications.notify_nudge_has_balance(
                uid, balance, min_price, ref_key,
            )
            kind, title, body = (
                "nudge_has_balance",
                "👋 Попробуй SihaVPN",
                f"На балансе {balance:.2f}₽ — этого хватит на "
                f"старт. Добавь первую подписку через личный кабинет.",
            )
        else:
            result = await notifications.notify_nudge_no_balance(
                uid, ref_key, min_price=min_price,
            )
            ref_bonus = float(config.REFERRAL_FIRST_TOPUP_BONUS_RUB)
            ref_percent = float(config.REFERRAL_REVSHARE_PERCENT)
            kind, title, body = (
                "nudge_no_balance",
                "🎁 Получи бонус за друга",
                f"Позови друга — за его первое пополнение получишь "
                f"{ref_bonus:.0f}₽ + {ref_percent:.0f}% с его пополнений.",
            )
        # in-app колокольчик
        try:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await notifications_store.notify_nudge_inapp(
                    conn, uid, kind, title, body,
                )
        except Exception as e:
            log.warning("in-app nudge %s uid=%s: %s", kind, uid, e)
        result["_uid"] = uid
        result["_kind"] = kind
        return result


async def _process_stopped(sem, uid: int, n_devices: int,
                           daily_cost: float, ref_key: str) -> dict:
    async with sem:
        result = await notifications.notify_nudge_stopped(
            uid, n_devices, daily_cost, ref_key,
        )
        try:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await notifications_store.notify_nudge_inapp(
                    conn, uid, "nudge_stopped",
                    "💤 Подписка на паузе",
                    f"{n_devices} устр., {daily_cost:.2f}₽/день. "
                    f"Пополни — восстановится автоматически.",
                )
        except Exception as e:
            log.warning("in-app nudge_stopped uid=%s: %s", uid, e)
        result["_uid"] = uid
        result["_kind"] = "nudge_stopped"
        return result


async def main() -> None:
    today = utc_now().date()
    ref_key = _fortnight_ref_key(today)
    pool = await db.get_pool()
    sent = {"has_balance": 0, "no_balance": 0, "stopped": 0}
    skipped = 0
    failed = 0
    try:
        async with pool.acquire() as conn:
            no_dev_rows = await conn.fetch(_SQL_NO_DEVICES)
            stopped_rows = await conn.fetch(
                _SQL_STOPPED, float(config.PRICE_PER_DEVICE),
            )
            min_price_row = await conn.fetchval(_SQL_MIN_PRICE)

        # min_price = минимальный публичный тариф. Пусто/NULL → берём
        # PRICE_PER_DEVICE (dev-конфиг). Если и это 0 — has_balance никогда
        # не срабатывает, все no_device уйдут в no_balance-ветку.
        min_price = float(min_price_row or 0)
        if min_price <= 0:
            min_price = float(config.PRICE_PER_DEVICE) if config.PRICE_PER_DEVICE else 0
        log.info(
            "notify_nudges: no_devices=%d, stopped=%d, min_price=%.2f₽ (slot=%s)",
            len(no_dev_rows), len(stopped_rows), min_price, ref_key,
        )

        sem = asyncio.Semaphore(_CONCURRENCY)
        tasks = []
        for r in no_dev_rows:
            tasks.append(_process_no_device(
                sem, int(r["user_id"]), float(r["balance"]), min_price, ref_key,
            ))
        for r in stopped_rows:
            tasks.append(_process_stopped(
                sem, int(r["user_id"]), int(r["n_devices"]),
                float(r["daily_cost"]), ref_key,
            ))
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for res in results:
            if isinstance(res, BaseException):
                failed += 1
                log.warning("notify_nudges task exception: %r", res)
                continue
            status = res.get("status")
            kind = res.get("_kind", "?")
            if status == "ok":
                short = kind.replace("nudge_", "")
                if short in sent:
                    sent[short] += 1
                log.info("uid=%s kind=%s channel=%s OK",
                         res.get("_uid"), kind, res.get("channel"))
            elif status == "skipped":
                skipped += 1
            else:
                failed += 1
                log.warning("uid=%s kind=%s FAIL: %s",
                            res.get("_uid"), kind, res.get("error"))

        log.info(
            "notify_nudges: sent has_balance=%d no_balance=%d stopped=%d "
            "skipped=%d failed=%d",
            sent["has_balance"], sent["no_balance"], sent["stopped"],
            skipped, failed,
        )
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
