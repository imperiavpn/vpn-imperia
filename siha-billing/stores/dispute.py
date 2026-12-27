"""Заморозка аккаунта на время спора по платежу (Platega Disputed).

Чистое решение «что делать по вебхуку» — `payments.dispute_effect`. Здесь —
транзакционные операции над состоянием заморозки:

  • DISPUTED → `freeze_account`: users.is_frozen=TRUE. Эффект: /sub отдаёт
    lifeline (VPN off), подневный/месячный биллинг ПРОПУСКАЕТ юзера (не
    списываем за время спора), в ЛК/боте заблокированы денежные действия.
    Уведомления (юзеру + админу) шлёт вызывающий (webhook) ВНЕ транзакции.
  • CONFIRMED по бывшему-в-споре платежу без других открытых споров →
    `unfreeze_account`. На Chargebacked заморозка ОСТАЁТСЯ (решает админ:
    chargeback-бан или ручная разморозка).

Заморозка НЕ трогает биллинг-состояние подписок (is_paused/subscription_stopped)
— это user-level гейт. Поэтому на разморозке всё возвращается как было (на
следующем /sub VPN поднимается, биллинг снова учитывает юзера).
"""
from __future__ import annotations

import logging

log = logging.getLogger("dispute")


async def freeze_account(conn, user_id: int) -> bool:
    """Замораживает аккаунт (идемпотентно). True → стал заморожен впервые
    (этим вызовом), False → уже был заморожен."""
    row = await conn.fetchrow(
        """UPDATE users SET is_frozen = TRUE, frozen_at = NOW()
            WHERE user_id = $1 AND COALESCE(is_frozen, FALSE) = FALSE
        RETURNING user_id""",
        int(user_id),
    )
    return row is not None


async def unfreeze_account(conn, user_id: int) -> bool:
    """Снимает заморозку (идемпотентно). True → была заморожена (этим вызовом
    снята), False → уже была не заморожена."""
    row = await conn.fetchrow(
        """UPDATE users SET is_frozen = FALSE, frozen_at = NULL
            WHERE user_id = $1 AND COALESCE(is_frozen, FALSE) = TRUE
        RETURNING user_id""",
        int(user_id),
    )
    return row is not None


async def count_open_disputes(conn, user_id: int, exclude_payment_id=None) -> int:
    """Сколько у юзера платежей ещё В СПОРЕ (disputed_at IS NOT NULL), кроме
    указанного. Нужно, чтобы не размораживать, пока открыт другой спор."""
    return int(await conn.fetchval(
        """SELECT COUNT(*) FROM payments
            WHERE user_id = $1 AND disputed_at IS NOT NULL
              AND ($2::bigint IS NULL OR id <> $2)""",
        int(user_id), exclude_payment_id,
    ) or 0)


async def user_device_ids(conn, user_id: int) -> list[str]:
    """device_id всех подписок юзера — для флаша /sub-кэша при заморозке/
    разморозке (чтобы VPN отвалился/вернулся сразу, не дожидаясь TTL)."""
    rows = await conn.fetch(
        "SELECT id FROM devices WHERE user_id = $1", int(user_id),
    )
    return [r["id"] for r in rows]
