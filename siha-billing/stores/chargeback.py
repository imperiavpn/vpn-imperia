"""Обработка чарджбэков (возвратных платежей) Platega + ручной антифрод-бан.

Проблема: раньше CHARGEBACKED webhook приходил на УЖЕ confirmed платёж и
`apply_payment_status` его no-op'ил — деньги юзеру не откатывались.

Поток (бан — РУЧНОЙ, решает админ):
  1. CHARGEBACKED webhook → `apply_chargeback`: списываем сумму с balance_main
     (может уйти в минус), пишем расход в историю, помечаем платёж. Санкций
     НЕ применяем — только возвращаем `fraud_suspected` (итог < -порога) для
     админ-алерта. Идемпотентно.
  2. Админ-алерт в TG (webhook шлёт notify_admin_alert): «чарджбэк N₽ от uid,
     похоже потрачено/нет — подтвердите бан в админке».
  3. Админ в админке жмёт «Забанить» → `ban_user`: is_chargeback_banned=TRUE +
     все devices.hwid юзера → hwid_blacklist, sub-кэш инвалидируется.
  4. `/sub` блокирует любой заход с blacklisted-hwid или забаненного юзера
     (_hwid_block_response). При хите с hwid из ЧС — админ-алерт (дедуп 1/сутки).
  5. Админ может снять бан → `unban_user`: снимает флаг + чистит blacklist.

`is_fraud` — чистый классификатор (тест). `apply_chargeback` / `ban_user` /
`unban_user` — транзакционные.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal

from core import db

log = logging.getLogger("chargeback")


def is_fraud(balance_after: float, threshold_rub: float) -> bool:
    """Похоже ли, что деньги потрачены = уходит ли баланс ниже -порога.

    Чистая функция — подсказка для админ-алерта (действий НЕ запускает).
      balance_after — (balance_main + balance_bonus) ПОСЛЕ списания чарджбэка.
      threshold_rub — CHARGEBACK_FRAUD_THRESHOLD_RUB (напр. 20), берём по модулю.
    """
    return float(balance_after) < -abs(float(threshold_rub))


async def is_hwid_blacklisted(pool, hwid: str) -> bool:
    """Быстрая проверка hwid в чарджбэк-блэклисте (для /sub). PK-индекс."""
    if not hwid:
        return False
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT 1 FROM hwid_blacklist WHERE hwid = $1", hwid,
        ))


async def should_alert_hwid_hit(hwid: str, ttl_sec: int = 86400) -> bool:
    """Дедуп админ-алерта об антифрод-хите: True только для ПЕРВОГО хита этого
    hwid за ttl (иначе /sub каждые N сек спамил бы алертами). Redis SETNX EX;
    fail-soft: при ошибке Redis возвращаем False (лучше пропустить алерт, чем
    заспамить/упасть)."""
    if not hwid:
        return False
    try:
        from stores import sub_cache
        redis = await sub_cache._get_redis()
        got = await redis.set(f"antifraud:hwidhit:{hwid}", b"1",
                              ex=int(ttl_sec), nx=True)
        return bool(got)
    except Exception as e:
        log.warning("should_alert_hwid_hit fail (%s): %s", hwid, e)
        return False


async def apply_chargeback(conn, payment_row, threshold_rub: float,
                           raw_data: dict) -> dict:
    """CHARGEBACKED → откат баланса + пометка платежа. БЕЗ санкций (бан ручной).

    Возвращает {"status": "chargebacked"|"noop", "fraud_suspected": bool,
                "balance_after": float, "amount": float, "user_id": int}.
    """
    user_id = int(payment_row["user_id"])
    amount = float(payment_row["amount"])

    async with conn.transaction():
        await db.lock_user(conn, user_id)
        cur_status = await conn.fetchval(
            "SELECT status FROM payments WHERE id = $1", payment_row["id"],
        )
        if cur_status == "chargebacked":
            return {"status": "noop", "fraud_suspected": False,
                    "balance_after": 0.0, "amount": amount, "user_id": user_id}

        row = await conn.fetchrow(
            """UPDATE users
                  SET balance_main = ROUND(balance_main - $1, 2)
                WHERE user_id = $2
            RETURNING (balance_main + balance_bonus)::float8 AS balance_after""",
            Decimal(str(round(amount, 2))), user_id,
        )
        balance_after = float(row["balance_after"]) if row else 0.0

        await conn.execute(
            """UPDATE payments SET status = 'chargebacked', completed_at = NOW(),
                                   meta = COALESCE(meta, '{}'::jsonb) || $2::jsonb
               WHERE id = $1""",
            payment_row["id"], json.dumps(raw_data),
        )
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description,
                                          amount, amount_num)
               VALUES ($1, 'expense', 'Возвратный платёж (чарджбэк)',
                       $2, $3, $4)""",
            user_id,
            f"Платёж по чарджбэку отозван банком. Списано с баланса "
            f"{amount:.2f}₽ (Platega tx {str(payment_row['provider_payment_id'])[:8]}).",
            f"-{amount:.0f}₽", Decimal(str(round(-amount, 2))),
        )
        # Партнёрка: снять ещё-pending реф-заработок партнёра по этому платежу
        # (converted — уже в USDT, зафиксирован, не трогаем). Атомарно с откатом.
        from stores import users_store
        voided = await users_store.void_partner_earnings_for_payment(
            conn, str(payment_row["provider_payment_id"]),
        )
        if voided:
            log.info("chargeback uid=%s: снято %s pending-accrual партнёра", user_id, voided)

    fraud_suspected = is_fraud(balance_after, threshold_rub)
    # Авто-заявка в очередь админки: админ подтвердит/отклонит бан, не ища
    # юзера. Отдельной транзакцией — не критично к атомарности с откатом.
    try:
        await conn.execute(
            """INSERT INTO chargeback_reviews
                   (user_id, payment_id, provider_payment_id, amount,
                    balance_after, fraud_suspected, status)
               VALUES ($1, $2, $3, $4, $5, $6, 'pending')""",
            user_id, payment_row["id"], str(payment_row["provider_payment_id"]),
            Decimal(str(round(amount, 2))), Decimal(str(round(balance_after, 2))),
            fraud_suspected,
        )
    except Exception as e:
        log.warning("chargeback review insert fail uid=%s: %s", user_id, e)
    log.warning("chargeback uid=%s amount=%.2f balance_after=%.2f suspected=%s "
                "(бан ручной, заявка в очереди)", user_id, amount, balance_after,
                fraud_suspected)
    return {"status": "chargebacked", "fraud_suspected": fraud_suspected,
            "balance_after": balance_after, "amount": amount, "user_id": user_id}


_REVIEWS_SQL = """
SELECT r.id, r.user_id, r.amount::float8 AS amount,
       r.balance_after::float8 AS balance_after, r.fraud_suspected,
       COALESCE(NULLIF(u.username,''), NULLIF(u.login,''),
                NULLIF(u.email,''), u.user_short) AS display_name,
       COALESCE(u.is_chargeback_banned, FALSE) AS already_banned,
       r.created_at AS created
  FROM chargeback_reviews r
  LEFT JOIN users u ON u.user_id = r.user_id
 WHERE r.status = 'pending'
 ORDER BY r.created_at DESC
 LIMIT 200
"""


async def list_pending_reviews(conn) -> list[dict]:
    """Очередь необработанных чарджбэк-заявок для админки."""
    return [dict(r) for r in await conn.fetch(_REVIEWS_SQL)]


async def pending_reviews_count(conn) -> int:
    return int(await conn.fetchval(
        "SELECT COUNT(*) FROM chargeback_reviews WHERE status = 'pending'"
    ) or 0)


async def decide_review(conn, review_id: int, confirm: bool,
                        decided_by: str = "admin") -> dict:
    """Решение по заявке: confirm=True → ban_user + status=confirmed;
    confirm=False → status=dismissed (без бана). Идемпотентно (только pending).
    Возвращает {"status": ..., "user_id": ..., "hwids_banned": int}."""
    row = await conn.fetchrow(
        "SELECT user_id, status FROM chargeback_reviews WHERE id = $1", int(review_id),
    )
    if not row:
        return {"status": "not_found"}
    if row["status"] != "pending":
        return {"status": "already_decided", "decided": row["status"]}
    user_id = int(row["user_id"])
    hwids_banned = 0
    if confirm:
        res = await ban_user(conn, user_id)
        hwids_banned = res.get("hwids_banned", 0)
    await conn.execute(
        """UPDATE chargeback_reviews
              SET status = $2, decided_at = NOW(), decided_by = $3
            WHERE id = $1 AND status = 'pending'""",
        int(review_id), "confirmed" if confirm else "dismissed", decided_by,
    )
    return {"status": "confirmed" if confirm else "dismissed",
            "user_id": user_id, "hwids_banned": hwids_banned}


async def ban_user(conn, user_id: int) -> dict:
    """Ручной чарджбэк-бан: is_chargeback_banned=TRUE + все hwid юзера в
    blacklist + инвалидация sub-кэша. Идемпотентно."""
    user_id = int(user_id)
    async with conn.transaction():
        await db.lock_user(conn, user_id)
        await conn.execute(
            """UPDATE users SET is_chargeback_banned = TRUE,
                                chargeback_banned_at = COALESCE(chargeback_banned_at, NOW())
                WHERE user_id = $1""",
            user_id,
        )
        hwids_banned = await conn.fetchval(
            """WITH ins AS (
                   INSERT INTO hwid_blacklist (hwid, user_id, reason)
                   SELECT DISTINCT d.hwid, d.user_id, 'chargeback'
                     FROM devices d
                    WHERE d.user_id = $1 AND d.hwid IS NOT NULL
                    UNION
                   SELECT h.hwid,d.user_id,'chargeback' FROM devices d
                     JOIN device_hwids h ON h.device_id=d.id WHERE d.user_id=$1
                   ON CONFLICT (hwid) DO NOTHING
                   RETURNING 1
               )
               SELECT COUNT(*) FROM ins""",
            user_id,
        ) or 0
    await _invalidate_user_devices_cache(conn, user_id)
    log.warning("chargeback BAN uid=%s hwids_banned=%s", user_id, hwids_banned)
    return {"banned": True, "hwids_banned": int(hwids_banned)}


async def unban_user(conn, user_id: int) -> dict:
    """Снятие чарджбэк-бана: флаг снят + hwid юзера удалены из blacklist +
    инвалидация sub-кэша."""
    user_id = int(user_id)
    async with conn.transaction():
        await db.lock_user(conn, user_id)
        await conn.execute(
            """UPDATE users SET is_chargeback_banned = FALSE,
                                chargeback_banned_at = NULL
                WHERE user_id = $1""",
            user_id,
        )
        removed = await conn.fetchval(
            """WITH del AS (
                   DELETE FROM hwid_blacklist WHERE user_id = $1 RETURNING 1
               )
               SELECT COUNT(*) FROM del""",
            user_id,
        ) or 0
    await _invalidate_user_devices_cache(conn, user_id)
    log.warning("chargeback UNBAN uid=%s hwids_removed=%s", user_id, removed)
    return {"banned": False, "hwids_removed": int(removed)}


async def _invalidate_user_devices_cache(conn, user_id: int) -> None:
    """Сбросить /sub-кэш всех устройств юзера (чтобы бан/разбан применился
    сразу, не отдавался закэшированный ответ). Вне транзакции — Redis."""
    try:
        from stores import sub_cache
        rows = await conn.fetch(
            "SELECT id FROM devices WHERE user_id = $1", int(user_id),
        )
        for d in rows:
            await sub_cache.invalidate_device(d["id"])
    except Exception as e:
        log.warning("chargeback cache invalidate fail uid=%s: %s", user_id, e)
