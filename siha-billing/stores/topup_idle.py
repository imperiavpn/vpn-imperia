"""Выборка кандидатов для уведомления «пополнил, но устройство не подключается».

Отдельное уведомление (НЕ трогает 7-дневный `notify_unused`): шлём ТОЛЬКО тем,
кто ПОПОЛНЯЛ (`transactions.type='income'`), у кого хотя бы одно устройство не
выходило в сеть > IDLE_HOURS (24ч) — панельный сигнал `devices.last_online_at`
(его пишет часовой traffic_collector из POST /clients/lastOnline).

Тайминг «через сутки после пополнения»: ongoing-режим берёт юзеров, чьё
ПОСЛЕДНЕЕ пополнение попало в окно `[TOPUP_MIN_HOURS, TOPUP_MAX_HOURS)` назад
(дефолт [24ч, 48ч)). При суточном запуске воркера это даёт ровно один прогон в
окне на одно пополнение (пополнил в 11:01, крон в 11:00 → назавтра ещё <24ч,
послезавтра уже в окне → одно уведомление). Дедуп — по `ref_key` от времени
пополнения И короткого id устройства (одно уведомление на пару
пополнение×устройство; новое пополнение → новый ref_key → можно снова).

Кандидаты возвращаются ПО-УСТРОЙСТВЕННО (не агрегируются на юзера): каждое
простаивающее устройство → своё компактное сообщение с inline-кнопкой
«удалить устройство» (callback `dev:del:` → штатный подтверждающий экран).

all_mode=TRUE (разовый ручной прогон) — окно игнорируется: любой пополнявший с
простаивающим устройством (чтобы закрыть уже накопившиеся случаи один раз).

Гарды: юзер не удалён, не is_inactive, подписка НЕ остановлена
(subscription_stopped=FALSE — при глобальном стопе это другой сценарий), и
устройство существует > IDLE_HOURS (только-что добавленные не дёргаем).
"""
from __future__ import annotations

from datetime import datetime

_SQL_TOPUP_IDLE = """
WITH last_topup AS (
    SELECT user_id, MAX(created_at) AS topup_at
      FROM transactions
     WHERE type = 'income'
     GROUP BY user_id
),
idle AS (
    SELECT user_id, id AS device_id, device_short
      FROM devices
     WHERE device_short IS NOT NULL
       AND created_at <= NOW() - make_interval(hours => $1::int)
       AND (last_online_at IS NULL
            OR last_online_at <= NOW() - make_interval(hours => $1::int))
)
SELECT lt.user_id,
       lt.topup_at,
       i.device_id,
       i.device_short
  FROM last_topup lt
  JOIN users u  ON u.user_id = lt.user_id
  JOIN idle  i  ON i.user_id = lt.user_id
 WHERE u.is_deleted = FALSE
   AND COALESCE(u.is_inactive, FALSE) = FALSE
   AND COALESCE(u.subscription_stopped, FALSE) = FALSE
   AND (
        $4::bool = TRUE
        OR (lt.topup_at <= NOW() - make_interval(hours => $2::int)
            AND lt.topup_at >  NOW() - make_interval(hours => $3::int))
       )
 ORDER BY lt.user_id, i.device_short
"""


async def topup_idle_candidates(conn, *, idle_hours: int,
                                topup_min_hours: int, topup_max_hours: int,
                                all_mode: bool = False) -> list[dict]:
    """[{user_id, topup_at, device_id, device_short}] — по ОДНОМУ на устройство
    (одно устройство = одно компактное уведомление с inline-кнопкой удаления)."""
    rows = await conn.fetch(
        _SQL_TOPUP_IDLE, int(idle_hours), int(topup_min_hours),
        int(topup_max_hours), bool(all_mode),
    )
    return [
        {"user_id": int(r["user_id"]), "topup_at": r["topup_at"],
         "device_id": r["device_id"], "device_short": r["device_short"]}
        for r in rows
    ]


def topup_idle_ref_key(topup_at: datetime, device_short: str = "") -> str:
    """Дедуп-ключ: одно уведомление на (пополнение × устройство). Привязан к
    времени последнего пополнения (минутная точность) + короткому id
    устройства — новое пополнение даёт новый ключ (уведомление придёт снова),
    а разные устройства одного юзера получают свои сообщения независимо."""
    stamp = topup_at.strftime("%Y%m%d%H%M") if topup_at is not None else "none"
    suffix = f"-{device_short}" if device_short else ""
    return f"topupidle-{stamp}{suffix}"


def topup_idle_keyboard(device_id: str) -> dict:
    """Inline-клавиатура под уведомлением: одна кнопка «удалить устройство»,
    ведёт в штатный подтверждающий экран бота (`dev:del:` → предупреждение
    «уже оплачено, можно просто выключить автопродление» + выбор). Чистая
    функция (тест) — формат Telegram Bot API `reply_markup`."""
    return {
        "inline_keyboard": [
            [{"text": "🗑 Удалить подписку",
              "callback_data": f"dev:del:{device_id}"}],
        ],
    }
