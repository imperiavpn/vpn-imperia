"""Account-bound operations shared by HTTP, Mini App and the private bot adapters."""
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from core import db
from core.subscriptions import Order
from core.cabinet import Checkout, DeviceAction, Selection
from stores import draws, subscription_billing as billing, subscription_devices as devices, subscriptions
from stores.cabinet_support import Inbox


class OrderNotFound(LookupError):
    pass


async def catalogue(conn):
    trial_id, trial = await subscriptions.trial_settings(conn)
    return {"tariffs": await subscriptions.catalogue(conn),
            "trial": dict(asdict(trial), tariff_id=trial_id, device_limit=1) if trial.enabled else None}


async def telegram_user(conn, tg_id: int) -> int:
    """Only call after authenticating the sender. Never match accounts by name or username."""
    if type(tg_id) is not int or not 0 < tg_id < 2**52:
        raise PermissionError
    existing = await conn.fetchval("SELECT user_id FROM users WHERE tg_id=$1", tg_id)
    if existing is not None:
        return existing
    await conn.execute("INSERT INTO users(tg_id) VALUES ($1) ON CONFLICT (tg_id) DO NOTHING", tg_id)
    return await conn.fetchval("SELECT user_id FROM users WHERE tg_id=$1", tg_id)


async def account(conn, uid: int, *, channel="web"):
    row = await conn.fetchrow(
        """SELECT user_id,tg_id,email,full_name,invitation FROM users WHERE user_id=$1
           AND NOT is_deleted AND NOT is_frozen AND NOT is_chargeback_banned""", uid,
    )
    if not row:
        raise PermissionError
    return Cabinet(conn, uid, dict(row), Inbox(conn, uid, row["tg_id"], channel))


def order_view(order, now, *, preview=False):
    data = asdict(order)
    data.pop("user_id")
    data["status"] = "preview" if preview else order.status(now)
    data["cash_kopecks"] = order.cash_kopecks
    if preview:
        data.pop("order_id")
        data.pop("expires_at")
    elif order.cash_kopecks and data["status"] == "pending":
        data["invoice"] = asdict(order.invoice_at(now))
    return data


@dataclass(frozen=True)
class Cabinet:
    conn: object
    uid: int
    user: dict
    support: Inbox

    async def tariffs(self):
        return await catalogue(self.conn)

    async def profile(self):
        now = datetime.now(UTC)
        active = await subscriptions.current_period(self.conn, self.uid, now)
        tail = await self.conn.fetchrow(
            """SELECT p.ends_at,p.device_limit,p.tariff_id,t.is_trial FROM subscription_periods p
               JOIN subscriptions s ON s.id=p.subscription_id JOIN tariffs t ON t.id=p.tariff_id
               WHERE s.user_id=$1 ORDER BY p.ends_at DESC LIMIT 1""", self.uid,
        )
        pending = await subscriptions.pending_order(self.conn, self.uid, now)
        return {"user": {k: str(v) if k in ("user_id", "tg_id") and v is not None else v
                         for k, v in self.user.items() if k != "invitation"},
                "active": dict(active) if active else None, "last_period": dict(tail) if tail else None,
                "trial_eligible": tail is None and (await subscriptions.trial_settings(self.conn))[1].enabled,
                "pending": order_view(pending, now) if pending else None,
                "referrals": await self.referrals(), "draw": await self.draw()}

    async def price(self, selection: Selection):
        now = datetime.now(UTC)
        preview = not isinstance(selection, Checkout)
        args = selection.model_dump()
        if preview:
            args["order_id"] = uuid4()
        order = await subscriptions.create_order(self.conn, user_id=self.uid, at=now, preview=preview, **args)
        return order_view(order, now, preview=preview)

    async def order(self, order_id: UUID):
        order = await subscriptions.get_order(self.conn, self.uid, order_id)
        if not order:
            raise OrderNotFound
        return order_view(order, datetime.now(UTC))

    async def orders(self):
        rows = await self.conn.fetch(
            """SELECT c.*,o.confirmed_at FROM subscription_checkouts c
               LEFT JOIN subscription_orders o USING(order_id)
               WHERE c.user_id=$1 ORDER BY c.created_at DESC,c.order_id LIMIT 100""", self.uid,
        )
        now = datetime.now(UTC)
        return {"items": [order_view(Order(**row), now) for row in rows]}

    async def cancel(self, order_id: UUID):
        if not await subscriptions.cancel_order(
            self.conn, user_id=self.uid, order_id=order_id, at=datetime.now(UTC),
        ):
            raise ValueError("Order is not pending")
        return {"status": "cancelled"}

    async def renewal(self, enabled: bool):
        changed = await self.conn.fetchval(
            "UPDATE subscriptions SET auto_renew=$2 WHERE user_id=$1 RETURNING true", self.uid, enabled,
        )
        if not changed:
            raise ValueError("No subscription")
        return {"auto_renew": enabled}

    async def link(self, *, renew=False):
        async with self.conn.transaction():
            await db.lock_user(self.conn, self.uid)
            if not await subscriptions.current_period(self.conn, self.uid, datetime.now(UTC)):
                raise ValueError("Subscription inactive")
            return {"url": await devices.subscription_link(self.conn, self.uid, renew=renew)}

    async def devices(self):
        return {"items": [dict(row) for row in await devices.devices(self.conn, self.uid)]}

    async def manage(self, action: DeviceAction):
        await devices.manage(self.conn, self.uid, action.action, action.device_num)
        return {"status": "ok"}

    async def referrals(self):
        rules = await billing.rules(self.conn)
        count = await self.conn.fetchval("SELECT count(*) FROM users WHERE invited_by=$1", self.uid)
        return {"balance_kopecks": await billing.balance(self.conn, self.uid),
                "spending_allowed": rules.spending_allowed, "invitation": self.user["invitation"],
                "invited": count, "threshold_kopecks": rules.threshold_kopecks,
                "bonus_kopecks": rules.bonus_kopecks, "rate_bps": rules.rate_bps}

    async def invite(self, invitation: UUID):
        inviter = await self.conn.fetchval(
            """SELECT user_id FROM users WHERE invitation=$1 AND NOT is_deleted
               AND NOT is_frozen AND NOT is_chargeback_banned""", invitation,
        )
        if not inviter or not await billing.bind_referrer(self.conn, self.uid, inviter):
            raise ValueError("Cannot bind referrer")
        return {"status": "ok"}

    async def draw(self):
        data = await draws.profile(self.conn, self.uid)
        if data["code"]:
            rules = await self.conn.fetchrow(
                """SELECT extra_enabled, step_kopecks, allow_referral,
                   coalesce((SELECT remainder FROM draw_awards WHERE code=$1 AND user_id=$2
                             ORDER BY id DESC LIMIT 1),0) AS remainder_kopecks
                   FROM draw_policies WHERE code=$1""", data["code"], self.uid,
            )
            data.update(rules)
        data["needs_phone"] = bool(data["tickets"] and not data["phone"])
        return data

    async def phone(self, value: str):
        await draws.save_phone(self.conn, self.uid, value)
        return await self.draw()
