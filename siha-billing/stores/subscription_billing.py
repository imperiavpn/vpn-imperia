"""PostgreSQL operations for subscription pricing and referral accounting."""
from dataclasses import replace
from datetime import datetime

from core import db
from core.billing import Promo, Rules, integer, normalize_code
from core.subscriptions import Order
from core.draws import Policy
from stores import draws


async def rules(conn, *, lock=False) -> Rules:
    if lock:
        await conn.execute("SELECT FROM billing_rules WHERE singleton FOR SHARE")
    row = await conn.fetchrow(
        """SELECT b.threshold_kopecks, b.bonus_kopecks, b.rate_bps, b.active_draw,
                  coalesce(d.allow_referral, false) AS allow_referral
           FROM billing_rules b LEFT JOIN draw_policies d ON d.code=b.active_draw
           WHERE b.singleton"""
    )
    return Rules(**row)


async def save_rules(conn, settings: Rules, policy: Policy | None = None):
    async with conn.transaction():
        await conn.execute("SELECT FROM billing_rules WHERE singleton FOR UPDATE")
        if settings.active_draw:
            await conn.execute(
                """INSERT INTO draw_policies(code, allow_referral) VALUES ($1,$2)
                   ON CONFLICT (code) DO UPDATE SET allow_referral=excluded.allow_referral""",
                settings.active_draw, settings.allow_referral,
            )
            if policy:
                await conn.execute(
                    "UPDATE draw_policies SET extra_enabled=$2, step_kopecks=$3 WHERE code=$1",
                    settings.active_draw, policy.extra_enabled, policy.step_kopecks,
                )
        await conn.execute(
            """UPDATE billing_rules SET threshold_kopecks=$1, bonus_kopecks=$2,
               rate_bps=$3, active_draw=$4 WHERE singleton""",
            settings.threshold_kopecks, settings.bonus_kopecks,
            settings.rate_bps, settings.active_draw,
        )


async def issue_promo(conn, promo: Promo, at: datetime):
    if promo.expires_at <= at:
        raise ValueError("Expiration must be in the future")
    code = await conn.fetchval(
        """INSERT INTO subscription_promos(code,kind,value,max_uses,expires_at,enabled)
           VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING RETURNING code""",
        promo.code, promo.kind, promo.value, promo.max_uses, promo.expires_at, promo.enabled,
    )
    if not code:
        raise ValueError("Code already exists")


async def disable_promo(conn, code: str):
    if not await conn.fetchval(
        "UPDATE subscription_promos SET enabled=false WHERE code=$1 RETURNING code",
        normalize_code(code),
    ):
        raise ValueError("Unknown promo")


async def promos(conn):
    rows = await conn.fetch(
        """SELECT p.*, count(o.order_id) AS redeemed
           FROM subscription_promos p
           LEFT JOIN subscription_checkouts c ON c.promo_code=p.code AND c.cancelled_at IS NULL
           LEFT JOIN subscription_orders o ON o.order_id=c.order_id
           GROUP BY p.code ORDER BY p.expires_at DESC, p.code"""
    )
    return [dict(row) for row in rows]


async def _claim(conn, code: str, user_id: int, at: datetime, *, exclude=None) -> Promo:
    # Serialize claims for the last use. Cancellation/expiry releases unpaid claims.
    row = await conn.fetchrow("SELECT * FROM subscription_promos WHERE code=$1 FOR UPDATE", code)
    if not row:
        raise ValueError("Unknown promo")
    used = await conn.fetchrow(
        """SELECT count(*) AS claims, bool_or(c.user_id=ANY(imperia_members($2))) AS mine
           FROM subscription_checkouts c LEFT JOIN subscription_orders o USING(order_id)
           WHERE c.promo_code=$1 AND c.cancelled_at IS NULL AND c.order_id IS DISTINCT FROM $4
             AND (o.order_id IS NOT NULL OR c.expires_at>$3)""", code, user_id, at, exclude,
    )
    if used["mine"] or used["claims"] >= row["max_uses"]:
        raise ValueError("Promo limit reached")
    return Promo(**row)


async def bind_referrer(conn, user_id: int, inviter: int) -> bool:
    """Bind the existing account field once, before the first checkout."""
    if user_id == inviter:
        raise ValueError("Self-referral")
    async with conn.transaction():
        await db.lock_two_users(conn, user_id, inviter)
        return bool(await conn.fetchval(
            """UPDATE users SET invited_by=$2 WHERE user_id=$1 AND NOT is_deleted AND invited_by IS NULL
               AND EXISTS (SELECT FROM users WHERE user_id=$2 AND NOT is_deleted AND imperia_account(invited_by) IS DISTINCT FROM $1)
               AND NOT EXISTS (SELECT FROM subscription_checkouts WHERE user_id=ANY(imperia_members($1)))
               RETURNING true""", user_id, inviter,
        ))


async def balance(conn, user_id: int) -> int:
    return int(await conn.fetchval(
        "SELECT coalesce(sum(amount_kopecks),0) FROM referral_entries WHERE user_id=ANY(imperia_members($1))", user_id,
    ))


async def price_order(conn, order: Order, promo_code: str | None, referral_kopecks: int) -> Order:
    """Called under payer lock. A single pending checkout reserves the chosen credit."""
    settings = await rules(conn, lock=True)
    discount = 0
    if promo_code:
        promo = await _claim(conn, promo_code, order.user_id, order.created_at)
        discount = promo.discount(order.due_kopecks, order.created_at)
    integer(referral_kopecks, 0, order.due_kopecks - discount)
    if referral_kopecks:
        if not settings.spending_allowed:
            raise ValueError("Referral spending disabled for this draw")
        if referral_kopecks > await balance(conn, order.user_id):
            raise ValueError("Insufficient referral balance")
    return replace(order, promo_code=promo_code, discount_kopecks=discount,
                   referral_kopecks=referral_kopecks, draw_code=settings.active_draw)


async def check_reservation(conn, order: Order, settings: Rules, at: datetime):
    # Recheck under the same promo lock as checkout, including at the expiry boundary.
    # A disabled code keeps its quoted price for the duration of a valid reservation.
    if order.promo_code:
        await _claim(conn, order.promo_code, order.user_id, at, exclude=order.order_id)
    if order.referral_kopecks and (not settings.spending_allowed
                                  or order.referral_kopecks > await balance(conn, order.user_id)):
        raise ValueError("Cannot spend reserved credit")


async def settle(conn, order: Order, settings: Rules):
    """Same transaction as activation. Only external money earns rewards."""
    if order.referral_kopecks:
        await conn.execute(
            """INSERT INTO referral_entries(order_id,user_id,payer_id,kind,amount_kopecks)
               VALUES ($1,$2,$2,'spend',$3)""",
            order.order_id, order.user_id, -order.referral_kopecks,
        )
    if settings.active_draw:
        await draws.award(conn, settings.active_draw, order)
    if not order.cash_kopecks:
        return
    inviter = await conn.fetchval(
        """SELECT i.user_id FROM users u JOIN users i ON i.user_id=imperia_account(u.invited_by)
           WHERE u.user_id=imperia_account($1) AND i.user_id<>u.user_id""", order.user_id,
    )
    if inviter is None:
        return
    qualified = await conn.fetchval(
        "SELECT EXISTS (SELECT FROM referral_entries WHERE payer_id=ANY(imperia_members($1)) AND kind='first')",
        order.user_id,
    )
    award = settings.reward(order.cash_kopecks, qualified=qualified)
    if award:
        kind, amount = award
        await conn.execute(
            """INSERT INTO referral_entries(order_id,user_id,payer_id,kind,amount_kopecks)
               VALUES ($1,$2,$3,$4,$5)""", order.order_id, inviter, order.user_id, kind, amount,
        )
