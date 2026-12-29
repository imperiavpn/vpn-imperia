"""П.2: cron-скрипт для рассылки уведомлений о балансе.

Запуск (раз в день, например в 11:00 МСК — времени когда юзер скорее
всего у телефона):
    python notify_balance.py

Для каждого юзера с активными устройствами считает days_left =
(balance_main + balance_bonus) / daily_cost. На переходах через
пороги {7, 3, 1, 0} шлёт уведомление через notifications.notify_balance_low.

Дедуплицируется через notification_log (UNIQUE на user_id+kind+ref_key):
  • для days ∈ {7,3,1} ref_key = сегодняшняя дата — один пуш в день
    (баланс монотонно уменьшается, пороги проходят разово);
  • для days == 0 ref_key = дата остановки подписки (`subscription_stopped_at`).
    Иначе каждый день пока баланс < daily_cost юзер получал бы «Подписка
    остановлена» — спам. Один заход в стоп → одно сообщение до пополнения.

Источник balance/daily_cost:
  users.balance_main + balance_bonus (актуальный баланс)
  SUM(plans.price_per_day) по devices — daily_cost
  Если устройств нет (daily_cost = 0) — уведомления НЕ шлём (не подписан).
"""

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import logging
from datetime import date

from core import config

from core import db

from stores import notifications


configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("notify_balance")

THRESHOLDS = (7, 3, 1, 0)


# HAVING COUNT(d.id) > 0 — только юзеры с РЕАЛЬНЫМИ устройствами. Раньше было
# HAVING SUM(COALESCE(price, PRICE_PER_DEVICE)) > 0: у безустройственного юзера
# LEFT JOIN давал один NULL-ряд, COALESCE(NULL, PRICE_PER_DEVICE) → фантомный
# daily_cost → balance 0 < daily_cost → days=0 → «Подписка остановлена» юзеру,
# у которого нет устройств (баг). daily_cost для юзеров С устройствами не
# меняется (у них NULL-рядов от devices нет). Ср. notify_nudges._SQL_NO_DEVICES.
_SQL = """
SELECT u.user_id,
       (u.balance_main + u.balance_bonus)::float8 AS balance,
       COALESCE(SUM(COALESCE(p.price_per_day, $1::numeric)), 0)::float8 AS daily_cost,
       COUNT(d.id)::int AS n_devices,
       u.subscription_stopped_at
FROM users u
LEFT JOIN devices d ON d.user_id = u.user_id
LEFT JOIN plans p ON p.id = d.plan_id
WHERE u.is_deleted = FALSE
GROUP BY u.user_id, u.balance_main, u.balance_bonus, u.subscription_stopped_at
HAVING COUNT(d.id) > 0
"""


def _days_left(balance: float, daily_cost: float) -> int:
    if daily_cost <= 0:
        return 999
    if balance < daily_cost:
        return 0
    return int(balance // daily_cost)


def _eligible_for_balance_notify(n_devices: int) -> bool:
    """Balance-уведомления (7/3/1/0 дней, включая «Подписка остановлена») —
    ТОЛЬКО юзерам с реальными устройствами. Юзер без устройств останавливать
    нечего: его ведут bonus-reminder / nudge-флоу, а не стоп-пуш. Дублирует
    `HAVING COUNT(d.id) > 0` в _SQL как защита от регресса запроса."""
    return n_devices > 0


_CONCURRENCY = 10


def _ref_key_for(days: int, today: str, stopped_at) -> str:
    """Выбор ref_key для дедупликации в notification_log.

    days ∈ {7,3,1}: today — порог проходится разово, одно уведомление в день.
    days == 0: дата остановки — один пуш на весь период стопа (иначе
    получалось спам «Подписка остановлена» каждый день пока баланс низкий).
    Если `subscription_stopped_at` не проставлен (legacy юзер), fallback на
    today — при следующем списании флаг проставится и cadence нормализуется."""
    if days == 0 and stopped_at is not None:
        try:
            return f"stopped-{stopped_at.date().isoformat()}"
        except Exception:
            pass
    return today


async def _process_one(sem: asyncio.Semaphore, uid: int, days: int,
                       balance: float, daily: float, ref_key: str) -> dict:
    async with sem:
        # notify_balance_low теперь сам роняет и колокольчик в ЛК, и TG/email
        # (через notify_personal, с ретраем на транзиентных ошибках) — одним
        # вызовом. Отдельный in-app вызов больше не нужен.
        result = await notifications.notify_balance_low(
            uid, days, balance, daily, ref_date=ref_key,
        )
        result["_uid"] = uid
        result["_days"] = days
        return result


async def main() -> None:
    today = utc_now().date().isoformat()
    pool = await db.get_pool()
    sent = 0
    skipped = 0
    failed = 0
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(_SQL, float(config.PRICE_PER_DEVICE))
        log.info("notify_balance: проверяю %d юзеров (today=%s)",
                 len(rows), today)

        targets = []
        for r in rows:
            # Защита от регресса _SQL: юзеру без устройств balance-пуш не шлём
            # (останавливать нечего — его ведут bonus/nudge-флоу).
            if not _eligible_for_balance_notify(int(r["n_devices"])):
                continue
            balance = float(r["balance"])
            daily = float(r["daily_cost"])
            days = _days_left(balance, daily)
            if days not in THRESHOLDS:
                continue
            ref_key = _ref_key_for(days, today, r["subscription_stopped_at"])
            targets.append((int(r["user_id"]), days, balance, daily, ref_key))

        sem = asyncio.Semaphore(_CONCURRENCY)
        results = await asyncio.gather(
            *[_process_one(sem, uid, days, balance, daily, ref_key)
              for uid, days, balance, daily, ref_key in targets],
            return_exceptions=True,
        )
        for res in results:
            if isinstance(res, BaseException):
                failed += 1
                log.warning("notify_balance task exception: %r", res)
                continue
            status = res.get("status")
            uid = res.get("_uid")
            days = res.get("_days")
            if status == "ok":
                sent += 1
                log.info("uid=%s days=%s channel=%s OK",
                         uid, days, res.get("channel"))
            elif status == "skipped":
                skipped += 1
            else:
                failed += 1
                log.warning("uid=%s days=%s FAIL: %s",
                            uid, days, res.get("error"))
        log.info("notify_balance: sent=%d skipped=%d failed=%d",
                 sent, skipped, failed)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
