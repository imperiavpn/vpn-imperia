"""Bounded access delivery, isolated from the payment path. PostgreSQL owns all deadlines."""
import asyncio
import logging
from datetime import timedelta

from stores import server_store, subscriptions, sub_cache
from panel import xray_api

log = logging.getLogger(__name__)


async def _prepare(conn, sid):
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='2s'")
        now = await conn.fetchval("SELECT clock_timestamp()")
        await subscriptions.advance(conn,sid,now)
        row = await conn.fetchrow("""
            SELECT s.slot_mode,s.revision,s.id,s.device_id,s.plan_id,s.sync_attempts,s.sync_state,
                   d.panel_email,d.client_uuid,d.assigned_server_ids,d.synced_server_ids,
                   u.user_short,d.device_short,p.terms,p.ends_at,
                   (statement_timestamp()>=p.starts_at AND statement_timestamp()<p.ends_at AND NOT coalesce(d.is_paused,false)
                     AND NOT d.term_blocked AND NOT coalesce(u.is_deleted,false)
                     AND NOT u.is_frozen AND NOT u.subscription_stopped
                     AND NOT u.is_chargeback_banned) enabled
              FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
              JOIN devices d ON d.id=s.device_id JOIN users u ON u.user_id=d.user_id
             WHERE s.id=$1 AND s.sync_at<=now() FOR UPDATE OF s,d SKIP LOCKED
        """,sid)
        if not row:
            return
        terms = subscriptions.unpack(row["terms"])
        old = set(row["assigned_server_ids"] or []) | set(row["synced_server_ids"] or [])
        wanted = set()
        if row["enabled"] and not old:
            wanted = set(await server_store.resolve_servers_for_plan(
                conn,row["plan_id"] or 0,pool_ids=terms["pools"]))
            if not wanted:
                raise RuntimeError("no_active_servers")
        elif row["enabled"]:
            wanted = set(await server_store.resolve_servers_for_plan_sticky(
                conn,row["plan_id"] or 0,row["assigned_server_ids"] or [],pool_ids=terms["pools"]))
            if not wanted:
                raise RuntimeError("no_active_servers")
        # A lease survives restart. Remember every attempted destination for expiry cleanup.
        await conn.execute("""
            UPDATE subscriptions SET sync_at=now()+interval '2 minutes' WHERE id=$1
        """,sid)
        if wanted:
            await conn.execute("UPDATE devices SET assigned_server_ids=$2 WHERE id=$1",
                               row["device_id"],sorted(old|wanted))
        return dict(row,old=old,wanted=wanted,title=terms["name"])


async def _deliver(ctx, item):
    if item.get("slot_mode"):
        # The assignment remains on the subscription. Slot delivery is a durable per-node job.
        return {}
    old,wanted = item["old"],item["wanted"]
    did = item["device_id"]
    email = item["panel_email"]
    if not email:
        raise RuntimeError("missing_panel_identity")
    errors = {}
    servers = {s["id"]:s for s in await xray_api.get_active_servers()}

    async def one(sid):
        try:
            if sid not in servers:
                errors[sid]="inactive"
                return
            enable = sid in wanted
            async with asyncio.timeout(35):
                if enable:
                    failures = []
                    with xray_api.assignment_panels(ctx["panel_slots"],failures,ctx["panel_locks"]):
                        links,failed = await xray_api.add_client_to_all_servers(
                            item["client_uuid"] or did,email,tariff=item["title"],servers_filter={sid})
                    if failed or failures or not links:
                        errors[sid] = failures[0]["step"] if failures else "add"
                        return
                lock = ctx["panel_locks"].setdefault(sid,asyncio.Lock())
                async with lock, ctx["panel_slots"], asyncio.timeout(15):
                    ok,detail = await xray_api.toggle_client_enable(servers[sid],email,enable)
                if not ok or (enable and detail=="client absent"):
                    errors[sid]="enable" if enable else "disable"
        except Exception as exc:
            errors[sid]=type(exc).__name__

    await asyncio.gather(*(one(sid) for sid in sorted(old|wanted)))
    return errors


async def _finish(conn, item, errors):
    async with conn.transaction():
        row = await conn.fetchrow("SELECT revision FROM subscriptions WHERE id=$1 FOR UPDATE",item["id"])
        if not row or row["revision"]!=item["revision"]:
            # An expiry or edit overtook a network call. Reconcile the newest state promptly.
            await conn.execute("UPDATE subscriptions SET sync_at=now() WHERE id=$1",item["id"])
            return
        ready = item["wanted"] - set(errors)
        state = ("partial" if ready else "error") if errors else ("ready" if ready else "disabled")
        delay = min(300,5 * 2**min(6,item["sync_attempts"]))
        await conn.execute("""
            UPDATE subscriptions SET sync_state=$2,sync_errors=$3::jsonb,
                sync_attempts=CASE WHEN $4 THEN sync_attempts+1 ELSE 0 END,
                sync_at=CASE WHEN $4 THEN now()+$5::interval END WHERE id=$1
        """,item["id"],state,subscriptions.encode(errors),bool(errors),timedelta(seconds=delay))
        if item["enabled"]:
            await conn.execute("""
                UPDATE devices SET assigned_server_ids=$2,synced_server_ids=$3,key_string=NULL
                WHERE id=$1
            """,item["device_id"],sorted(item["wanted"] | set(errors)),sorted(ready))
        await subscriptions.audit(conn,"system","subscription.sync",f"subscription={item['id']}",
                                  {"state":state,"ready":sorted(ready),"errors":errors})


async def process(ctx,row):
    pool = ctx["db"]
    sid = row["id"]
    try:
        lock = ctx["device_locks"].setdefault(row["device_id"],asyncio.Lock())
        async with asyncio.timeout(60),lock,ctx["device_slots"]:
            async with pool.acquire() as conn:
                item = await _prepare(conn,sid)
            if not item:
                return
            await sub_cache.invalidate_device(item["device_id"])
            errors = await _deliver(ctx,item)
            async with pool.acquire() as conn:
                await _finish(conn,item,errors)
            if errors:
                log.error("subscription=%d delivery issues=%s",sid,errors)
            return {"id":sid,"errors":errors}
    except Exception as exc:
        cause = str(exc) if str(exc) in ("no_active_servers","missing_panel_identity") else type(exc).__name__
        log.error("subscription=%d sync failed cause=%s",sid,cause)
        async with asyncio.timeout(5):
            await pool.execute("""
                UPDATE subscriptions SET sync_at=now()+interval '30 seconds',sync_state='error',
                    sync_errors=jsonb_build_object('worker',$2::text) WHERE id=$1
            """,sid,cause)
        return {"id":sid,"error":cause}


async def monitor(ctx):
    """Keep fetching work when a panel hangs. Bound both running and queued tasks."""
    pool = ctx["db"]
    pending = {}
    try:
        while True:
            try:
                for sid, task in list(pending.items()):
                    if task.done():
                        del pending[sid]
                        if task.cancelled():
                            log.warning("subscription=%d delivery cancelled",sid)
                        elif task.exception():
                            log.error("subscription=%d report failure=%s",sid,type(task.exception()).__name__)
                if len(pending)<10:
                    async with asyncio.timeout(5):
                        rows = await pool.fetch("""
                            SELECT id,device_id FROM subscriptions
                            WHERE (transition_at<=now() OR sync_at<=now()) AND NOT (id=ANY($1::bigint[]))
                            ORDER BY least(transition_at,sync_at),id LIMIT $2
                        """,list(pending),10-len(pending))
                    for row in rows:
                        pending[row["id"]] = asyncio.create_task(process(ctx,row))
            except Exception as exc:
                log.error("subscription queue unavailable cause=%s",type(exc).__name__)
            await asyncio.sleep(2)
    finally:
        for task in pending.values():
            task.cancel()
        await asyncio.gather(*pending.values(),return_exceptions=True)
