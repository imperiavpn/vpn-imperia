"""Subscription access. Web, management, orders and cron share one per-account lock."""
from datetime import UTC, datetime
import hmac
import logging
import re
import secrets

from core import config, db
from core.device_access import (
    BLOCKED, COOLDOWN, FORCE_AFTER, FULL, REMOVED, TOKEN, UNSUPPORTED,
    Policy, hwid_hash, placeholder, sign_link,
)
from panel.imperia_local import LocalNodes
from panel.subscription_json import aggregate
from stores import fleet
from stores.subscriptions import current_period

log = logging.getLogger(__name__)
NODES = LocalNodes()


def _utc(at):
    if at is None:
        return datetime.now(UTC)
    if at.utcoffset() is None:
        raise ValueError("An explicit time zone is required")
    return at.astimezone(UTC)


async def policy(conn) -> Policy:
    row = await conn.fetchrow("SELECT ttl_hours, update_hours FROM device_policy WHERE singleton")
    return Policy(**row)


async def set_policy(conn, settings: Policy):
    await conn.execute(
        "UPDATE device_policy SET ttl_hours=$1, update_hours=$2 WHERE singleton",
        settings.ttl_hours, settings.update_hours,
    )


def _token(row):
    return sign_link(row["public_id"], row["link_version"], config.SESSION_SECRET)


async def subscription_link(conn, user_id: int, *, renew=False) -> str:
    """Trusted account operation. Reissuing the URL does not change any node keys."""
    async with conn.transaction():
        await db.lock_user(conn, user_id)
        sub = await conn.fetchrow(
            """SELECT s.id, trim(u.user_short) AS short_id FROM subscriptions s
               JOIN users u ON u.user_id=s.user_id WHERE s.user_id=$1""", user_id,
        )
        if not sub:
            raise ValueError("No subscription")
        sid = sub["id"]
        row = await conn.fetchrow("SELECT * FROM subscription_access WHERE subscription_id=$1", sid)
        if not row:
            short = sub["short_id"] or ""
            if not re.fullmatch(r"[A-Za-z0-9-]{1,24}", short):
                short = secrets.token_hex(4)
            row = await conn.fetchrow(
                """INSERT INTO subscription_access(subscription_id,short_id,public_id)
                   VALUES ($1,$2,$3) RETURNING *""", sid, short, secrets.token_hex(8),
            )
        elif renew:
            row = await conn.fetchrow(
                """UPDATE subscription_access SET link_version=gen_random_uuid()
                   WHERE subscription_id=$1 RETURNING *""", sid,
            )
        return "https://test.klac.website/sub/" + _token(row)


async def _access(conn, user_id):
    await db.lock_user(conn, user_id)
    return await conn.fetchrow(
        """SELECT a.* FROM subscription_access a JOIN subscriptions s ON s.id=a.subscription_id
           WHERE s.user_id=$1""", user_id,
    )


async def _schedule(conn, sid, period, at):
    row = await conn.fetchrow(
        """SELECT min(rotated_at) AS oldest, bool_or(sync_pending) AS retry
           FROM subscription_devices WHERE subscription_id=$1""", sid,
    )
    deadlines = []
    if row["oldest"] is not None and period:
        deadlines.extend((row["oldest"] + FORCE_AFTER, period["ends_at"]))
    if row["retry"]:
        deadlines.append(at)  # Due on the next worker pass, even under frequent GETs.
    await conn.execute(
        "UPDATE subscription_access SET next_check_at=$2 WHERE subscription_id=$1",
        sid, min(deadlines, default=None),
    )


async def _sync(conn, access, device, at, nodes, period=None):
    sources, complete = await nodes.sync(conn, access, device, period, at)
    # First successful installation anchors the clock. Retrying one missing node
    # never extends the lifetime of the keys that were already issued.
    await conn.execute(
        """UPDATE subscription_devices SET sync_pending=$3,
           rotated_at=coalesce(rotated_at,$4)
           WHERE subscription_id=$1 AND device_num=$2""",
        access["subscription_id"], device["device_num"], not complete,
        at if sources else None,
    )
    return sources


async def _disable(conn, access, number, state, at, nodes):
    row = await conn.fetchrow(
        """UPDATE subscription_devices SET state=$3, blocked_until=$4,
                  rotated_at=NULL, sync_pending=true
           WHERE subscription_id=$1 AND device_num=$2 RETURNING *""",
        access["subscription_id"], number, state, at + COOLDOWN if state == "removed" else None,
    )
    if not row:
        raise ValueError("Unknown device")
    await _sync(conn, access, row, at, nodes)


async def _enforce(conn, access, period, at, nodes):
    """Retain the most recently used devices when a lower tier takes effect."""
    limit = period["device_limit"] if period else 0
    active = await conn.fetch(
        """SELECT device_num FROM subscription_devices WHERE subscription_id=$1 AND state='active'
           ORDER BY last_seen_at DESC, device_num""", access["subscription_id"],
    )
    for row in active[limit:]:
        await _disable(conn, access, row["device_num"], "paused", at, nodes)
    return max(0, limit - len(active))


async def _rotate(conn, row):
    return await conn.fetchrow(
        """UPDATE subscription_devices SET generation=generation+1, rotated_at=NULL,
                  sync_pending=true WHERE subscription_id=$1 AND device_num=$2 RETURNING *""",
        row["subscription_id"], row["device_num"],
    )


async def _prepare(conn, access, fingerprint, free, settings, at, nodes, period):
    sid = access["subscription_id"]
    row = await conn.fetchrow(
        "SELECT * FROM subscription_devices WHERE subscription_id=$1 AND hwid_hash=$2",
        sid, fingerprint,
    )
    if row and row["state"] == "blocked":
        return BLOCKED
    if row and row["blocked_until"] and at < row["blocked_until"]:
        return REMOVED
    if not row or row["state"] != "active":
        if not free:
            return FULL
        if not row:
            number = await conn.fetchval(
                """UPDATE subscription_access SET next_device=next_device+1
                   WHERE subscription_id=$1 RETURNING next_device-1""", sid,
            )
            row = await conn.fetchrow(
                """INSERT INTO subscription_devices
                   (subscription_id,device_num,hwid_hash,state,bound_at,last_seen_at)
                   VALUES ($1,$2,$3,'active',$4,$4) RETURNING *""", sid, number, fingerprint, at,
            )
        else:
            row = await conn.fetchrow(
                """UPDATE subscription_devices SET state='active', blocked_until=NULL, bound_at=$3,
                          last_seen_at=$3, generation=generation+1, sync_pending=true
                   WHERE subscription_id=$1 AND device_num=$2 RETURNING *""",
                sid, row["device_num"], at,
            )
    elif row["rotated_at"] and settings.due(row["rotated_at"], at, requested=True):
        row = await _rotate(conn, row)
    sources = await _sync(conn, access, row, at, nodes, period)
    return row["device_num"], row["generation"], sources


async def _still_current(conn, user_id, token, number, generation, at, nodes, period_id, sources):
    # A reset, smaller tier, rotation or link replacement may have raced a slow fetch.
    access = await _access(conn, user_id)
    if not access or not hmac.compare_digest(token, _token(access)):
        return False
    period = await current_period(conn, user_id, at)
    await _enforce(conn, access, period, at, nodes)
    sid = access["subscription_id"]
    await _schedule(conn, sid, period, at)
    if not period or period["id"] != period_id:
        return False
    if sources and sources[0].node.startswith("n"):
        await conn.execute(fleet.LOCK)
        current = await conn.fetch(
            """SELECT c.node,c.client_uuid,p.label,n.revision,p.revision AS pool_revision FROM imperia_allocations a
               JOIN imperia_nodes n ON a.node_id=n.id JOIN imperia_pools p ON a.pool_id=p.id
               JOIN simulated_device_clients c ON c.node='n'||n.id AND c.device_num=a.device_num
               WHERE a.period_id=$1 AND a.device_num=$2 AND a.generation=$3 AND c.subscription_id=$4
                 AND n.enabled AND n.status NOT IN ('failed','isolated','disabled')""",
            period_id, number, generation, sid,
        )
        if {(r["node"], r["client_uuid"], r["label"],(r["revision"],r["pool_revision"])) for r in current} != {
                (s.node, s.client_uuid, s.label, s.versions) for s in sources}:
            return False
    return await conn.fetchval(
        """UPDATE subscription_devices SET last_seen_at=greatest(last_seen_at,$3)
           WHERE subscription_id=$1 AND device_num=$2 AND state='active' AND generation=$4
           RETURNING true""", sid, number, at, generation,
    )


async def fetch_subscription(conn, token: str, hwid: str | None, *, at=None, nodes=NODES,user_agent=""):
    """Prepare under lock, fetch without the account lock, verify again before delivery."""
    if not TOKEN.fullmatch(token):
        return None
    async with conn.transaction():
        public_id = token.split(".", 1)[0]
        user_id = await conn.fetchval(
            """SELECT s.user_id FROM subscriptions s JOIN subscription_access a
               ON a.subscription_id=s.id WHERE a.public_id=$1""", public_id,
        )
        if user_id is None:
            return None
        access = await _access(conn, user_id)
        if not access or not hmac.compare_digest(token, _token(access)):
            return None
        started = _utc(at)
        period = await current_period(conn, user_id, started)
        free = await _enforce(conn, access, period, started, nodes)
        if not period:
            await _schedule(conn, access["subscription_id"], period, started)
            fingerprint=hwid_hash(public_id,hwid)
            if type(nodes) is LocalNodes and fingerprint and await conn.fetchval(
                """SELECT true FROM subscription_devices WHERE subscription_id=$1
                   AND state='paused' AND hwid_hash=$2""",access["subscription_id"],fingerprint):
                limited=await nodes.lifeline(conn,started)
                if limited:
                    return limited,(await policy(conn)).update_hours
            return None
        settings = await policy(conn)
        fingerprint = hwid_hash(public_id, hwid)
        plan = (await _prepare(conn, access, fingerprint, free, settings, started, nodes, period)
                if fingerprint else UNSUPPORTED)
        await _schedule(conn, access["subscription_id"], period, started)
        if isinstance(plan, str):
            return placeholder(plan), settings.update_hours

    from stores.conn_templates import personalize
    number, generation, sources = plan
    await personalize(conn,sources,user_agent)
    profiles = await aggregate(sources, transport=nodes.transport(sources))
    if profiles:
        async with conn.transaction():
            if not await _still_current(conn, user_id, token, number, generation, _utc(at), nodes, period["id"], sources):
                return None
    return profiles, settings.update_hours


async def devices(conn, user_id: int, *, at=None, nodes=NODES):
    """Owner-scoped management view. No credentials or raw HWIDs."""
    async with conn.transaction():
        access = await _access(conn, user_id)
        if not access:
            return []
        at = _utc(at)
        period = await current_period(conn, user_id, at)
        await _enforce(conn, access, period, at, nodes)
        sid = access["subscription_id"]
        await _schedule(conn, sid, period, at)
        return await conn.fetch(
            """SELECT device_num,state,bound_at,last_seen_at,blocked_until,rotated_at,sync_pending
               FROM subscription_devices WHERE subscription_id=$1 ORDER BY device_num""", sid,
        )


async def manage(conn, user_id: int, action: str, number: int | None = None, *, at=None, nodes=NODES):
    """Reset active/paused slots without clearing explicit bans."""
    if action not in {"remove", "block", "unblock", "reset", "rotate"}:
        raise ValueError("Unknown device action")
    if (action == "reset" and number is not None) or (
            action != "reset" and (type(number) is not int or number < 1)):
        raise ValueError("Invalid device selection")
    async with conn.transaction():
        access = await _access(conn, user_id)
        if not access:
            raise ValueError("Unknown subscription")
        at = _utc(at)
        sid = access["subscription_id"]
        period = await current_period(conn, user_id, at)
        await _enforce(conn, access, period, at, nodes)
        rows = await conn.fetch(
            """SELECT device_num,state FROM subscription_devices
               WHERE subscription_id=$1 AND ($2::integer IS NULL OR device_num=$2)""", sid, number,
        )
        if number and not rows:
            raise ValueError("Unknown device")
        for row in rows:
            if action == "rotate":
                if row["state"] != "active" or not period:
                    raise ValueError("No active device")
                updated = await _rotate(conn, {"subscription_id": sid, "device_num": number})
                await _sync(conn, access, updated, at, nodes, period)
                continue
            if action == "reset" and row["state"] not in {"active", "paused"}:
                continue
            if action == "remove" and row["state"] == "blocked":
                raise ValueError("Explicit unblock required")
            if action == "unblock" and row["state"] != "blocked":
                raise ValueError("Device is not blocked")
            state = {"block": "blocked", "unblock": "paused"}.get(action, "removed")
            await _disable(conn, access, row["device_num"], state, at, nodes)
        await _schedule(conn, sid, period, at)


async def maintain(conn, user_id: int, *, at=None, nodes=NODES):
    async with conn.transaction():
        access = await _access(conn, user_id)
        at = _utc(at)
        if not access or not access["next_check_at"] or access["next_check_at"] > at:
            return
        sid = access["subscription_id"]
        period = await current_period(conn, user_id, at)
        await _enforce(conn, access, period, at, nodes)
        rows = await conn.fetch(
            """SELECT * FROM subscription_devices WHERE subscription_id=$1
               AND (sync_pending OR rotated_at <= $2)""", sid, at - FORCE_AFTER,
        )
        for row in rows:
            if row["rotated_at"] and row["rotated_at"] <= at - FORCE_AFTER:
                row = await _rotate(conn, row)
            await _sync(conn, access, row, at, nodes, period)
        await _schedule(conn, sid, period, at)


async def sweep(pool, *, at=None, nodes=NODES, user_id=None):
    """Process due accounts once per pass. Failed transactions remain due for retry."""
    at = _utc(at)
    users = await pool.fetch(
        """SELECT s.user_id FROM subscription_access a JOIN subscriptions s ON s.id=a.subscription_id
           WHERE a.next_check_at <= $1 AND ($2::bigint IS NULL OR s.user_id=$2)
           ORDER BY a.next_check_at""", at, user_id,
    )
    failed = 0
    for user in users:
        try:
            async with pool.acquire() as conn:
                await maintain(conn, user["user_id"], at=at, nodes=nodes)
        except Exception as exc:
            failed += 1
            log.warning("Device maintenance failed (%s), will retry", type(exc).__name__)
    return {"checked": len(users), "failed": failed}
