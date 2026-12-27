"""VPN Imperia catalogue and subscription transactions. No external I/O beyond PostgreSQL."""
from datetime import datetime
from uuid import UUID

from core import db
from core.subscriptions import Period, Tariff, Tier, next_period


async def create_tariff(conn, tariff: Tariff, *, active: bool = False, description: str = "") -> int:
    """Owner-only creation. Publish a new version instead of repricing purchased tiers."""
    async with conn.transaction():
        tariff_id = await conn.fetchval(
            """INSERT INTO tariffs (name, description, duration_days, base_devices, is_active)
               VALUES ($1,$2,$3,$4,$5) RETURNING id""",
            tariff.name.strip(), description, tariff.duration_days, tariff.tiers[0].device_limit, active,
        )
        await conn.executemany(
            "INSERT INTO tariff_tiers(tariff_id, device_limit, total_kopecks) VALUES ($1,$2,$3)",
            [(tariff_id, t.device_limit, t.total_kopecks) for t in tariff.tiers],
        )
        return tariff_id


async def catalogue(conn) -> list[dict]:
    rows = await conn.fetch(
        """SELECT t.id, t.name, t.description, t.duration_days, p.device_limit, p.total_kopecks
           FROM tariffs t JOIN tariff_tiers p ON p.tariff_id = t.id
           WHERE t.is_active ORDER BY t.duration_days, t.id, p.device_limit"""
    )
    items = {}
    for row in rows:
        item = items.setdefault(row["id"], {
            "id": row["id"], "name": row["name"], "description": row["description"],
            "duration_days": row["duration_days"], "tiers": [],
        })
        item["tiers"].append(Tier(row["device_limit"], row["total_kopecks"]))
    return list(items.values())


async def _tariff(conn, tariff_id: int) -> Tariff:
    rows = await conn.fetch(
        """SELECT t.name, t.duration_days, p.device_limit, p.total_kopecks
           FROM tariffs t JOIN tariff_tiers p ON p.tariff_id = t.id
           WHERE t.id = $1 AND t.is_active""", tariff_id,
    )
    if not rows:
        raise ValueError("Tariff unavailable")
    return Tariff(rows[0]["name"], rows[0]["duration_days"],
                  tuple(Tier(r["device_limit"], r["total_kopecks"]) for r in rows))


async def current_period(conn, user_id: int, at: datetime):
    if at.utcoffset() is None:
        raise ValueError("An explicit time zone is required")
    return await conn.fetchrow(
        """SELECT p.*, s.auto_renew FROM subscription_periods p
           JOIN subscriptions s ON s.id=p.subscription_id
           WHERE s.user_id=$1 AND p.starts_at <= $2 AND p.ends_at > $2""", user_id, at,
    )


async def apply_confirmed_order(conn, *, order_id: UUID, user_id: int, operation: str,
                                tariff_id: int, devices: int, paid_kopecks: int,
                                at: datetime) -> bool:
    """Internal use after confirmation. A matching replay returns False without side effects."""
    if operation not in {"purchase", "renew", "upgrade"}:
        raise ValueError("Unknown operation")
    if type(paid_kopecks) is not int or paid_kopecks < 0:
        raise ValueError("Invalid payment amount")
    async with conn.transaction():
        await db.lock_user(conn, user_id)
        previous = await conn.fetchrow(
            """SELECT s.user_id, o.operation, o.tariff_id, o.device_limit, o.paid_kopecks
               FROM subscription_orders o JOIN subscriptions s ON s.id=o.subscription_id
               WHERE o.order_id=$1""", order_id,
        )
        if previous:
            if tuple(previous) != (user_id, operation, tariff_id, devices, paid_kopecks):
                raise ValueError("Order ID already used with different parameters")
            return False

        tariff = await _tariff(conn, tariff_id)
        current = await current_period(conn, user_id, at)
        if operation == "upgrade":
            if not current or current["tariff_id"] != tariff_id:
                raise ValueError("No matching current tariff")
            old = Period(current["starts_at"], current["ends_at"],
                         Tier(current["device_limit"], current["total_kopecks"]))
            period, expected = old.upgrade(tariff, devices, at)
            sub_id, period_id = current["subscription_id"], current["id"]
        else:
            sub_id = await conn.fetchval("SELECT id FROM subscriptions WHERE user_id=$1", user_id)
            if operation == "purchase" and sub_id is not None:
                raise ValueError("Existing subscriptions must be renewed")
            if operation == "renew" and sub_id is None:
                raise ValueError("Missing subscription")
            tail = await conn.fetchval(
                "SELECT max(ends_at) FROM subscription_periods WHERE subscription_id=$1", sub_id,
            )
            period = next_period(tariff, devices, at, paid_until=tail)
            expected = period.tier.total_kopecks
        if paid_kopecks != expected:
            raise ValueError("Payment amount does not match the order")

        if operation == "upgrade":
            await conn.execute(
                "UPDATE subscription_periods SET device_limit=$2, total_kopecks=$3 WHERE id=$1",
                period_id, devices, period.tier.total_kopecks,
            )
        else:
            if sub_id is None:
                sub_id = await conn.fetchval(
                    "INSERT INTO subscriptions(user_id) VALUES ($1) RETURNING id", user_id,
                )
            period_id = await conn.fetchval(
                """INSERT INTO subscription_periods
                   (subscription_id, starts_at, ends_at, tariff_id, duration_days,
                    device_limit, total_kopecks) VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id""",
                sub_id, period.starts_at, period.ends_at, tariff_id, tariff.duration_days,
                devices, period.tier.total_kopecks,
            )
        await conn.execute(
            """INSERT INTO subscription_orders
               (order_id, subscription_id, period_id, tariff_id, operation,
                device_limit, total_kopecks, paid_kopecks, confirmed_at)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
            order_id, sub_id, period_id, tariff_id, operation,
            devices, period.tier.total_kopecks, paid_kopecks, at,
        )
        return True
