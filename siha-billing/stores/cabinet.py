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

    async def contracts(self):
        return await self.conn.fetch(
            """SELECT id,user_id,auto_renew FROM subscriptions WHERE user_id=ANY(imperia_members($1))
               ORDER BY (user_id=$1) DESC,id""", self.uid,
        )

    async def owner(self, subscription_id):
        rows = await self.contracts()
        if subscription_id is not None:
            for row in rows:
                if row["id"] == subscription_id:
                    return row["user_id"]
            raise OrderNotFound
        if len(rows) > 1:
            raise ValueError("Choose subscription")
        return rows[0]["user_id"] if rows else self.uid

    async def profile(self):
        now = datetime.now(UTC)
        plans = []
        contracts = await self.contracts()
        for row in contracts:
            active = await subscriptions.current_period(self.conn, row["user_id"], now)
            tail = await self.conn.fetchrow(
                """SELECT p.starts_at,p.ends_at,p.device_limit,p.tariff_id,t.is_trial,t.name FROM subscription_periods p
                   JOIN tariffs t ON t.id=p.tariff_id
                   WHERE p.subscription_id=$1 ORDER BY p.ends_at DESC LIMIT 1""", row["id"],
            )
            # Several renewals may already be paid. Show the next change, not just the final tier.
            upcoming = None
            if active and tail and active["ends_at"] < tail["ends_at"]:
                upcoming = await self.conn.fetchrow(
                    """SELECT p.starts_at,p.ends_at,p.device_limit,p.tariff_id,t.is_trial,t.name
                       FROM subscription_periods p JOIN tariffs t ON t.id=p.tariff_id
                       WHERE p.subscription_id=$1 AND p.starts_at=$2""", row["id"], active["ends_at"],
                )
            # Older contracts can still upgrade at their original prices.
            upgrade_tiers = []
            if active and not active["is_trial"]:
                upgrade_tiers = [dict(t) for t in await self.conn.fetch(
                    """SELECT device_limit,total_kopecks FROM tariff_tiers
                       WHERE tariff_id=$1 AND device_limit>$2 ORDER BY device_limit""",
                    active["tariff_id"], active["device_limit"],
                )]
            plans.append({"upgrade_tiers": upgrade_tiers, "subscription_id": row["id"], "auto_renew": row["auto_renew"],
                          "next_period": dict(upcoming) if upcoming else None,
                          "active": dict(active) if active else None, "last_period": dict(tail) if tail else None})
        primary = plans[0] if plans else {}
        pending = await self.conn.fetch(
            """SELECT c.* FROM subscription_checkouts c WHERE c.user_id=ANY(imperia_members($1))
               AND c.cancelled_at IS NULL AND expires_at>$2
               AND NOT EXISTS(SELECT FROM subscription_orders o WHERE o.order_id=c.order_id)
               ORDER BY c.expires_at,c.order_id""", self.uid, now,
        )
        by_user = {row["user_id"]: row["id"] for row in contracts}
        pending = [dict(order_view(Order(**r), now), subscription_id=by_user.get(r["user_id"])) for r in pending]
        return {"user": {k: str(v) if k in ("user_id", "tg_id") and v is not None else v
                         for k, v in self.user.items() if k != "invitation"},
                "subscriptions": plans, "active": primary.get("active"), "last_period": primary.get("last_period"),
                "trial_eligible": not plans and (await subscriptions.trial_settings(self.conn))[1].enabled,
                "pending": pending[0] if pending else None, "pending_orders": pending,
                "referrals": await self.referrals(), "draw": await self.draw()}

    async def price(self, selection: Selection, subscription_id=None):
        now = datetime.now(UTC)
        preview = not isinstance(selection, Checkout)
        args = selection.model_dump()
        if preview:
            args["order_id"] = uuid4()
        uid = await self.owner(subscription_id)
        order = await subscriptions.create_order(self.conn, user_id=uid, account_id=self.uid,
                                                 at=now, preview=preview, **args)
        return order_view(order, now, preview=preview)

    async def order_owner(self, order_id: UUID):
        return await self.conn.fetchval(
            """SELECT user_id FROM subscription_checkouts
               WHERE order_id=$1 AND user_id=ANY(imperia_members($2))""", order_id, self.uid,
        )

    async def order(self, order_id: UUID):
        uid = await self.order_owner(order_id)
        order = await subscriptions.get_order(self.conn, uid, order_id) if uid else None
        if not order:
            raise OrderNotFound
        return order_view(order, datetime.now(UTC))

    async def orders(self, offset=0):
        rows = await self.conn.fetch(
            """SELECT c.*,o.confirmed_at,s.id AS subscription_id FROM subscription_checkouts c
               LEFT JOIN subscription_orders o USING(order_id)
               LEFT JOIN subscriptions s ON s.user_id=c.user_id
               WHERE c.user_id=ANY(imperia_members($1)) ORDER BY c.created_at DESC,c.order_id
               LIMIT 101 OFFSET $2""", self.uid, offset,
        )
        now = datetime.now(UTC)
        items = []
        for row in rows[:100]:
            values = dict(row)
            sid = values.pop("subscription_id")
            items.append(dict(order_view(Order(**values), now), subscription_id=sid))
        total = await self.conn.fetchval(
            """SELECT coalesce(sum(o.paid_kopecks),0) FROM subscription_orders o
               JOIN subscriptions s ON s.id=o.subscription_id WHERE s.user_id=ANY(imperia_members($1))""",
            self.uid,
        )
        return {"items": items, "paid_kopecks": int(total), "next_offset": offset + 100 if len(rows) > 100 else None}

    async def cancel(self, order_id: UUID):
        uid = await self.order_owner(order_id)
        if not uid or not await subscriptions.cancel_order(
            self.conn, user_id=uid, order_id=order_id, at=datetime.now(UTC),
        ):
            raise ValueError("Order is not pending")
        return {"status": "cancelled"}

    async def renewal(self, enabled: bool, subscription_id=None):
        changed = await self.conn.fetchval(
            "UPDATE subscriptions SET auto_renew=$2 WHERE user_id=$1 RETURNING true", await self.owner(subscription_id), enabled,
        )
        if not changed:
            raise ValueError("No subscription")
        return {"auto_renew": enabled}

    async def link(self, *, renew=False, subscription_id=None):
        uid = await self.owner(subscription_id)
        async with self.conn.transaction():
            await db.lock_user(self.conn, uid)
            if not await subscriptions.current_period(self.conn, uid, datetime.now(UTC)):
                raise ValueError("Subscription inactive")
            return {"url": await devices.subscription_link(self.conn, uid, renew=renew)}

    async def devices(self, subscription_id=None):
        return {"items": [dict(row) for row in await devices.devices(self.conn, await self.owner(subscription_id))]}

    async def manage(self, action: DeviceAction, subscription_id=None):
        await devices.manage(self.conn, await self.owner(subscription_id), action.action, action.device_num)
        return {"status": "ok"}

    async def referrals(self):
        rules = await billing.rules(self.conn)
        count = await self.conn.fetchval("SELECT count(*) FROM users WHERE invited_by=ANY(imperia_members($1)) AND NOT is_deleted", self.uid)
        sums = await self.conn.fetchrow(
            """SELECT coalesce(sum(amount_kopecks) FILTER (WHERE kind<>'spend'),0) AS earned,
                      coalesce(-sum(amount_kopecks) FILTER (WHERE kind='spend'),0) AS spent
               FROM referral_entries WHERE user_id=ANY(imperia_members($1))""", self.uid,
        )
        return {"balance_kopecks": int(sums["earned"] - sums["spent"]),
                "earned_kopecks": int(sums["earned"]), "spent_kopecks": int(sums["spent"]),
                "spending_allowed": rules.spending_allowed, "invitation": self.user["invitation"],
                "invited": count, "threshold_kopecks": rules.threshold_kopecks,
                "bonus_kopecks": rules.bonus_kopecks, "rate_bps": rules.rate_bps}

    async def referral_history(self, offset=0):
        # The payment belongs to another account. Only expose the ledger entry.
        rows = await self.conn.fetch(
            """SELECT e.kind,e.amount_kopecks,o.confirmed_at
               FROM referral_entries e JOIN subscription_orders o USING(order_id)
               WHERE e.user_id=ANY(imperia_members($1))
               ORDER BY o.confirmed_at DESC,e.order_id,e.kind LIMIT 51 OFFSET $2""", self.uid, offset,
        )
        return {"items": [dict(row) for row in rows[:50]], "next_offset": offset + 50 if len(rows) > 50 else None}

    async def invite(self, invitation: UUID):
        inviter = await self.conn.fetchval(
            """SELECT a.user_id FROM users u JOIN users a ON a.user_id=imperia_account(u.user_id)
               WHERE u.invitation=$1 AND NOT a.is_deleted AND NOT a.is_frozen AND NOT a.is_chargeback_banned""", invitation,
        )
        if not inviter or not await billing.bind_referrer(self.conn, self.uid, inviter):
            raise ValueError("Cannot bind referrer")
        return {"status": "ok"}

    async def draw(self):
        data = await draws.profile(self.conn, self.uid)
        if data["code"]:
            rules = await self.conn.fetchrow(
                """SELECT extra_enabled, step_kopecks, allow_referral,
                   imperia_remainder($2,$1) AS remainder_kopecks
                   FROM draw_policies WHERE code=$1""", data["code"], self.uid,
            )
            data.update(rules)
        data["needs_phone"] = bool(data["tickets"] and not data["phone"])
        return data

    async def phone(self, value: str):
        await draws.save_phone(self.conn, self.uid, value)
        return await self.draw()
