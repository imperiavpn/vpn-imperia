"""VPN Imperia draws. No bot, SMS or external payment connections."""
from core.billing import integer
from core.draw_export import Batch
from core.draws import Policy, normalize_phone
from core.subscriptions import Order


async def award(conn, code: str, order: Order):
    """Settlement holds the payer lock and a shared billing_rules lock until commit."""
    row = await conn.fetchrow(
        "SELECT extra_enabled, step_kopecks FROM draw_policies WHERE code=$1", code,
    )
    policy = Policy(**row)
    previous = await conn.fetchval("SELECT imperia_remainder($1,$2)", order.user_id, code)
    base, extra, remainder = policy.award(order, previous or 0)
    await conn.execute(
        """INSERT INTO draw_awards(code, order_id, user_id, step_kopecks,
                                   base_count, extra_count, remainder)
           VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (order_id) DO NOTHING""",
        code, order.order_id, order.user_id, policy.step_kopecks if policy.extra_enabled else None,
        base, extra, remainder,
    )


async def profile(conn, user_id: int):
    row = await conn.fetchrow(
        """SELECT b.active_draw AS code, c.phone,
                  coalesce(sum(a.base_count + a.extra_count),0)::bigint AS tickets
           FROM billing_rules b JOIN users u ON u.user_id=$1
           LEFT JOIN draw_contacts c ON c.user_id=u.user_id
           LEFT JOIN draw_awards a ON a.code=b.active_draw AND a.user_id=ANY(imperia_members(u.user_id))
           GROUP BY b.active_draw, c.phone""", user_id,
    )
    if not row:
        raise ValueError("Unknown user")
    return dict(row)


async def save_phone(conn, user_id: int, value: str, *, support_case: int | None = None):
    phone = normalize_phone(value)
    if support_case is not None:
        integer(support_case, 1, 2**63 - 1)
    async with conn.transaction():
        if not await conn.fetchval("SELECT true FROM users WHERE user_id=imperia_account($1) AND NOT is_deleted FOR KEY SHARE", user_id):
            raise ValueError("Unknown user")
        changed = await conn.fetchval(
            """INSERT INTO draw_contacts(user_id,phone) VALUES (imperia_account($1),$2)
               ON CONFLICT (user_id) DO UPDATE SET phone=excluded.phone
               WHERE draw_contacts.phone<>excluded.phone RETURNING true""", user_id, phone,
        )
        if changed:
            await conn.execute(
                "INSERT INTO draw_contact_events(user_id,support_case) VALUES (imperia_account($1),$2)",
                user_id, support_case,
            )


async def campaigns(conn):
    rows = await conn.fetch(
        """SELECT d.code, d.allow_referral, d.extra_enabled, d.step_kopecks,
                  coalesce(sum(a.base_count + a.extra_count),0)::bigint AS tickets,
                  coalesce(sum(a.base_count + a.extra_count) FILTER (WHERE c.phone IS NOT NULL),0)::bigint AS eligible,
                  count(DISTINCT imperia_account(a.user_id)) AS participants,
                  count(DISTINCT imperia_account(a.user_id)) FILTER (WHERE c.phone IS NULL) AS missing
           FROM draw_policies d
           LEFT JOIN draw_awards a ON a.code=d.code AND (a.base_count>0 OR a.extra_count>0)
           LEFT JOIN draw_contacts c ON c.user_id=imperia_account(a.user_id)
           GROUP BY d.code ORDER BY d.code"""
    )
    return [dict(row) for row in rows]


async def snapshot(conn, code: str) -> tuple[Batch, ...]:
    # One statement, one MVCC snapshot. A concurrent phone edit cannot split the two exports.
    rows = await conn.fetch(
        """SELECT a.id, a.base_count + a.extra_count AS tickets, c.phone
           FROM draw_awards a JOIN subscription_orders o USING(order_id)
           JOIN draw_contacts c ON c.user_id=imperia_account(a.user_id)
           WHERE a.code=$1 AND (a.base_count>0 OR a.extra_count>0)
           ORDER BY o.confirmed_at, a.id""", code,
    )
    if not rows:
        raise ValueError("No tickets")
    return tuple(Batch(*row) for row in rows)


async def remind(conn, code: str, send):
    async with conn.transaction():
        active = await conn.fetchval("SELECT active_draw FROM billing_rules WHERE singleton FOR SHARE")
        if code != active:
            raise ValueError("Inactive draw")
        recipients = await conn.fetch(
            """SELECT DISTINCT imperia_account(a.user_id) AS user_id FROM draw_awards a
               LEFT JOIN draw_contacts c ON c.user_id=imperia_account(a.user_id)
               WHERE a.code=$1 AND c.phone IS NULL AND (a.base_count>0 OR a.extra_count>0)
               ORDER BY user_id""", code,
        )
    sent = 0
    for row in recipients:
        try:
            await send(row["user_id"], "У вас есть билеты VPN Imperia. Добавьте номер для связи в случае выигрыша.",
                       {"inline_keyboard": [[{"text": "Добавить номер телефона", "callback_data": "draw_phone"}]]})
        except (TimeoutError, ConnectionError):
            continue
        sent += 1
    return {"sent": sent, "failed": len(recipients) - sent}
