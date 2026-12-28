"""VPN Imperia catalogue and subscription transactions. No external I/O beyond PostgreSQL."""
from datetime import datetime
from uuid import UUID

from core import db
from core.billing import Payment, integer, normalize_code
from stores import fleet, subscription_billing as billing
from core.subscriptions import Order, Tariff, Tier, TrialSettings, quote, term


async def create_tariff(conn, tariff: Tariff, *, active: bool = False, description: str = "") -> int:
    """Owner-only creation. Publish a new version instead of repricing purchased tiers."""
    async with conn.transaction():
        tariff_id = await conn.fetchval(
            """INSERT INTO tariffs (name, description, duration_days, base_devices, is_active, base_tickets)
               VALUES ($1,$2,$3,$4,$5,$6) RETURNING id""",
            tariff.name.strip(), description, tariff.duration_days, tariff.tiers[0].device_limit, active,
            tariff.base_tickets,
        )
        await conn.executemany(
            "INSERT INTO tariff_tiers(tariff_id, device_limit, total_kopecks) VALUES ($1,$2,$3)",
            [(tariff_id, t.device_limit, t.total_kopecks) for t in tariff.tiers],
        )
        return tariff_id


async def catalogue(conn) -> list[dict]:
    rows = await conn.fetch(
        """SELECT t.id, t.name, t.description, t.duration_days, t.base_tickets, p.device_limit, p.total_kopecks
           FROM tariffs t JOIN tariff_tiers p ON p.tariff_id = t.id
           WHERE t.is_active AND NOT t.is_trial ORDER BY t.duration_days, t.id, p.device_limit"""
    )
    items = {}
    for row in rows:
        item = items.setdefault(row["id"], {
            "id": row["id"], "name": row["name"], "description": row["description"],
            "duration_days": row["duration_days"], "tiers": [], "base_tickets": row["base_tickets"],
        })
        item["tiers"].append(Tier(row["device_limit"], row["total_kopecks"]))
    return list(items.values())


async def _tariff(conn, tariff_id: int, *, upgrade=False) -> tuple[Tariff, bool]:
    rows = await conn.fetch(
        """SELECT t.name, t.base_tickets, t.is_trial, t.duration_days, p.device_limit, p.total_kopecks
           FROM tariffs t JOIN tariff_tiers p ON p.tariff_id = t.id
           WHERE t.id = $1 AND (t.is_active OR ($2 AND t.superseded))""", tariff_id, upgrade,
    )
    if not rows:
        raise ValueError("Tariff unavailable")
    return Tariff(rows[0]["name"], rows[0]["duration_days"],
                  tuple(Tier(r["device_limit"], r["total_kopecks"]) for r in rows),
                  rows[0]["base_tickets"]), rows[0]["is_trial"]


async def current_period(conn, user_id: int, at: datetime):
    if at.utcoffset() is None:
        raise ValueError("An explicit time zone is required")
    return await conn.fetchrow(
        """SELECT p.*, s.auto_renew, t.is_trial, t.name FROM subscription_periods p
           JOIN tariffs t ON t.id=p.tariff_id
           JOIN subscriptions s ON s.id=p.subscription_id
           WHERE s.user_id=$1 AND p.starts_at <= $2 AND p.ends_at > $2""", user_id, at,
    )


async def trial_settings(conn) -> tuple[int | None, TrialSettings]:
    row = await conn.fetchrow(
        """SELECT t.id, t.base_tickets, t.is_active, t.duration_days, p.total_kopecks
           FROM tariffs t JOIN tariff_tiers p ON p.tariff_id=t.id AND p.device_limit=1
           WHERE t.is_trial ORDER BY t.id DESC LIMIT 1"""
    )
    if not row:
        return None, TrialSettings()
    return row["id"], TrialSettings(row["is_active"], row["duration_days"], row["total_kopecks"],
                                    row["base_tickets"])


async def configure_trial(conn, settings: TrialSettings) -> int:
    return await conn.fetchval(
        "SELECT public.configure_trial($1,$2,$3,$4)",
        settings.enabled, settings.duration_days, settings.price_kopecks, settings.base_tickets,
    )


async def get_order(conn, user_id: int, order_id: UUID) -> Order | None:
    row = await conn.fetchrow(
        """SELECT c.*, o.confirmed_at FROM subscription_checkouts c
           LEFT JOIN subscription_orders o USING(order_id)
           WHERE c.user_id=$1 AND c.order_id=$2""", user_id, order_id,
    )
    return Order(**row) if row else None


async def pending_order(conn, user_id: int, at: datetime) -> Order | None:
    """Resume the same checkout from another channel without its UUID."""
    row = await conn.fetchrow(
        """SELECT c.* FROM subscription_checkouts c
           WHERE c.user_id=$1 AND c.cancelled_at IS NULL AND c.expires_at>$2
           AND NOT EXISTS (SELECT FROM subscription_orders o WHERE o.order_id=c.order_id)
           ORDER BY c.expires_at DESC LIMIT 1""", user_id, at,
    )
    return Order(**row) if row else None


async def _tail(conn, user_id: int):
    return await conn.fetchrow(
        """SELECT p.ends_at, p.device_limit, t.is_trial FROM subscription_periods p
           JOIN subscriptions s ON p.subscription_id=s.id JOIN tariffs t ON p.tariff_id=t.id
           WHERE s.user_id=$1 ORDER BY p.ends_at DESC LIMIT 1""", user_id,
    )


async def lock_billing(conn, user_id: int):
    # Lock the individual contract first (same order as merge), then the shared spending pool.
    await db.lock_user(conn, user_id)
    await conn.execute("SELECT pg_advisory_xact_lock(604185, hashint8(imperia_account($1)))", user_id)


async def create_order(conn, *, order_id: UUID, user_id: int, operation: str,
                       tariff_id: int, devices: int, at: datetime,
                       promo_code: str | None = None, referral_kopecks: int = 0,
                       preview: bool = False, account_id: int | None = None) -> Order:
    """Price under the same locks for previews and checkout. Previews never reserve or activate."""
    promo_code = normalize_code(promo_code) if promo_code is not None else None
    integer(referral_kopecks, 0, 2**63 - 1)
    if type(devices) is not int or type(tariff_id) is not int:
        raise ValueError("Invalid selection")
    async with conn.transaction():
        await lock_billing(conn, user_id)
        if account_id is not None and not await conn.fetchval(
            "SELECT imperia_account($1)=$2", user_id, account_id,
        ):
            raise PermissionError
        existing = await get_order(conn, user_id, order_id)
        if existing:
            if (existing.operation, existing.tariff_id, existing.device_limit,
                    existing.promo_code, existing.referral_kopecks) != (
                    operation, tariff_id, devices, promo_code, referral_kopecks):
                raise ValueError("Order ID already used with different parameters")
            return existing
        if await conn.fetchval(
            """SELECT EXISTS (SELECT FROM subscription_orders WHERE order_id=$1)
                   OR EXISTS (SELECT FROM subscription_checkouts WHERE order_id=$1)""", order_id,
        ):
            raise ValueError("Order ID unavailable")
        if await conn.fetchval(
            """SELECT EXISTS(SELECT FROM subscription_checkouts c
               WHERE user_id=ANY(imperia_members($1)) AND cancelled_at IS NULL AND expires_at>$2
               AND NOT EXISTS(SELECT FROM subscription_orders o WHERE o.order_id=c.order_id))""", user_id, at,
        ):
            raise ValueError("Complete or cancel the pending order first")

        tariff, is_trial = await _tariff(conn, tariff_id, upgrade=operation == "upgrade")
        if operation in ("trial", "purchase") and await conn.fetchval(
            """SELECT EXISTS(SELECT FROM subscriptions WHERE user_id=ANY(imperia_members($1))
               AND user_id<>$1) AND NOT EXISTS(SELECT FROM subscriptions WHERE user_id=$1)""", user_id,
        ):
            raise ValueError("Choose subscription")
        tail = await _tail(conn, user_id)
        current = await current_period(conn, user_id, at) if operation == "upgrade" else None
        order = quote(
            order_id=order_id, user_id=user_id, operation=operation, tariff_id=tariff_id,
            tariff=tariff, devices=devices, at=at, is_trial=is_trial,
            tail=tail, current=current,
        )
        order = await billing.price_order(conn, order, promo_code, referral_kopecks)
        if preview:
            return order
        await conn.execute(
            """INSERT INTO subscription_checkouts
               (order_id, user_id, operation, tariff_id, duration_days, device_limit,
                total_kopecks, due_kopecks, created_at, expires_at,
                upgrade_period_id, previous_limit, previous_end,
                promo_code, discount_kopecks, referral_kopecks, draw_code, base_tickets)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18)""",
            order_id, user_id, operation, tariff_id, tariff.duration_days, devices,
            order.total_kopecks, order.due_kopecks, order.created_at, order.expires_at,
            order.upgrade_period_id, order.previous_limit, order.previous_end,
            promo_code, order.discount_kopecks, referral_kopecks, order.draw_code, order.base_tickets,
        )
        if not order.cash_kopecks:
            await _activate(conn, order, at)
            await billing.settle(conn, order, await billing.rules(conn))
            return await get_order(conn, user_id, order_id)
        return order


async def cancel_order(conn, *, order_id: UUID, user_id: int, at: datetime) -> bool:
    async with conn.transaction():
        await lock_billing(conn, user_id)
        order = await get_order(conn, user_id, order_id)
        if not order or at < order.created_at or order.status(at) != "pending":
            return False
        await conn.execute(
            "UPDATE subscription_checkouts SET cancelled_at=$2 WHERE order_id=$1", order_id, at,
        )
        return True


async def record_payment(conn, *, order_id: UUID, payment: Payment, at: datetime) -> str:
    """Process a verified provider result once. The payer is derived from the invoice."""
    if at.utcoffset() is None:
        raise ValueError("An explicit time zone is required")
    async with conn.transaction():
        user_id = await conn.fetchval(
            "SELECT user_id FROM subscription_checkouts WHERE order_id=$1", order_id,
        )
        if user_id is None:
            raise ValueError("Unknown invoice")
        await lock_billing(conn, user_id)
        await conn.execute("SELECT pg_advisory_xact_lock(604184, hashtext($1))", payment.payment_id)
        previous = await conn.fetch(
            """SELECT order_id, amount_kopecks, successful FROM subscription_payments
               WHERE payment_id=$1""", payment.payment_id,
        )
        for event in previous:
            if (event["order_id"], event["amount_kopecks"]) != (order_id, payment.amount_kopecks):
                raise ValueError("Payment ID conflict")
            if event["successful"] == payment.successful:
                return "duplicate"

        order = await get_order(conn, user_id, order_id)
        if not order.cash_kopecks or at < order.created_at:
            raise ValueError("Invalid invoice")
        if not payment.successful:
            if payment.amount_kopecks != order.cash_kopecks:
                raise ValueError("Invalid invoice amount")
            await cancel_order(conn, order_id=order_id, user_id=user_id, at=at)
            result = "failed"
        else:
            result = await _accept_payment(conn, order, payment.amount_kopecks, at)
        await conn.execute(
            """INSERT INTO subscription_payments
               (payment_id, order_id, amount_kopecks, successful, result, received_at)
               VALUES ($1,$2,$3,$4,$5,$6)""",
            payment.payment_id, order_id, payment.amount_kopecks, payment.successful, result, at,
        )
        return result


async def _accept_payment(conn, order: Order, amount: int, at: datetime) -> str:
    # Preserve unallocated money for reconciliation. Never reactivate an expired reservation.
    try:
        if not order.check_confirmation(amount, at):
            return "review"
    except ValueError:
        return "review"
    settings = await billing.rules(conn, lock=True)
    try:
        await billing.check_reservation(conn, order, settings, at)
    except ValueError:
        await cancel_order(conn, order_id=order.order_id, user_id=order.user_id, at=at)
        return "review"
    await _activate(conn, order, at)
    await billing.settle(conn, order, settings)
    return "settled"


async def _activate(conn, order: Order, at: datetime):
    """Caller holds the account lock. Never reprice a pending order."""
    if order.operation == "upgrade":
        row = await current_period(conn, order.user_id, at)
        if not row or (row["id"], row["device_limit"], row["ends_at"]) != (
                order.upgrade_period_id, order.previous_limit, order.previous_end):
            raise ValueError("Upgrade no longer matches the current period")
        sub_id, period_id = row["subscription_id"], row["id"]
        await conn.execute(
            "UPDATE subscription_periods SET device_limit=$2, total_kopecks=$3 WHERE id=$1",
            period_id, order.device_limit, order.total_kopecks,
        )
    else:
        tail = await _tail(conn, order.user_id)
        if (tail["ends_at"] if tail else None) != order.previous_end:
            raise ValueError("Subscription changed since checkout")
        sub_id = await conn.fetchval("SELECT id FROM subscriptions WHERE user_id=$1", order.user_id)
        if sub_id is None:
            sub_id = await conn.fetchval(
                "INSERT INTO subscriptions(user_id) VALUES ($1) RETURNING id", order.user_id,
            )
        tier = Tier(order.device_limit, order.total_kopecks)
        period = term(order.duration_days, tier, at, order.previous_end)
        period_id = await conn.fetchval(
            """INSERT INTO subscription_periods
               (subscription_id, starts_at, ends_at, tariff_id, duration_days,
                device_limit, total_kopecks) VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id""",
            sub_id, period.starts_at, period.ends_at, order.tariff_id,
            order.duration_days, order.device_limit, order.total_kopecks,
        )
        await fleet.allocate(conn, period_id, order.tariff_id, period.starts_at)
    await conn.execute(
        """INSERT INTO subscription_orders
           (order_id, subscription_id, period_id, tariff_id, operation,
            device_limit, total_kopecks, paid_kopecks, confirmed_at, discount_kopecks, referral_kopecks)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)""",
        order.order_id, sub_id, period_id, order.tariff_id, order.operation,
        order.device_limit, order.total_kopecks, order.cash_kopecks, at,
        order.discount_kopecks, order.referral_kopecks,
    )
