"""Bounded independent panel tasks. Never start the legacy billing/cron profile."""
import asyncio
import hashlib
import json
import logging
import time
import secrets

import httpx
from core import db
from panel import xray_api, xray_retry
from panel.slot_adapter import XUI, PanelError
from stores import monthly_traffic, lifeline, slots, server_store, conn_templates
from workers.traffic_collector import collect_slots

log=logging.getLogger(__name__)


def cause(exc):
    return str(exc) if isinstance(exc, PanelError) else type(exc).__name__


async def cleanup_probe(pool,sid,panel,email):
    # A crash/timeout leaves the exact random name in PostgreSQL for the next run.
    async with asyncio.timeout(18):
        await panel.cleanup(email)
        await pool.execute("""UPDATE subscription_node_sync SET probe_email=NULL,probe_started_at=NULL
             WHERE server_id=$1 AND probe_email=$2""",sid,email)


async def refresh(pool,sid,panel,requested,previous):
    inputs=await panel.metadata()
    async with pool.acquire() as c:
        rules=await conn_templates.client_stream_map(c)
    overrides=await xray_api.get_overrides_map()
    templates=[]
    revision=previous
    if inputs:
        email="imperia-probe-"+secrets.token_hex(12)
        acquired=await pool.fetchval("""UPDATE subscription_node_sync SET probe_email=$2,probe_started_at=now()
                  WHERE server_id=$1 AND probe_email IS NULL RETURNING true""",sid,email)
        if not acquired:
            raise PanelError("cleanup_required")
        token=xray_api._TEMPLATE_CS_MAP.set(rules)
        try:
            templates=await panel.probe(email,inputs,overrides)
        finally:
            xray_api._TEMPLATE_CS_MAP.reset(token)
            await cleanup_probe(pool,sid,panel,email)
        # Adding and deleting our own client changes structureRevision twice.
        revision=(await panel.snapshot(previous)).revision
        if await panel.metadata()!=inputs:
            raise PanelError("catalog_changed")
    snapshot=hashlib.sha256(json.dumps(templates,sort_keys=True).encode()).hexdigest()
    async with pool.acquire() as c,c.transaction():
        old=await c.fetchval("SELECT snapshot FROM subscription_node_sync WHERE server_id=$1 FOR UPDATE",sid)
        if old!=snapshot:
            await c.execute("DELETE FROM node_outbound_templates WHERE server_id=$1",sid)
            await c.executemany("INSERT INTO node_outbound_templates VALUES($1,$2,$3,$4::jsonb)",
                                [(sid,i,title,json.dumps(o)) for i,title,o in templates])
            await c.execute("""UPDATE subscription_slot_nodes n SET due_at=now(),ticket=ticket+1
                    FROM subscription_slots z WHERE n.slot_id=z.id AND n.server_id=$1
                    AND (n.active OR z.revoked_at IS NULL)""",sid)
        await c.execute("""UPDATE subscription_node_sync SET checked_at=now(),error=NULL,
            requested_at=CASE WHEN requested_at IS NOT DISTINCT FROM $3 THEN NULL ELSE requested_at END,
            snapshot=$2,structure_revision=$4,revision=revision+CASE WHEN snapshot IS DISTINCT FROM $2 THEN 1 ELSE 0 END
            WHERE server_id=$1""",sid,snapshot,requested,revision)
    return len(templates)


async def traffic(pool,sid,samples,at):
    async with pool.acquire() as c,c.transaction():
        await collect_slots(c,sid,samples,at)
        await monthly_traffic.life_samples(c,sid,samples,at)
        # Reinstallation can preserve identical inbound settings but erase the clients.
        # Only reconcile completely missing clients against a successful full panel list.
        names=[name for name,_,_ in samples]
        await c.execute("""UPDATE subscription_slot_nodes n SET ticket=ticket+1,due_at=now()
           FROM subscription_slots z JOIN subscriptions s ON s.id=z.subscription_id
           WHERE n.slot_id=z.id AND n.server_id=$1 AND n.active AND n.due_at IS NULL
           AND z.revoked_at IS NULL AND s.paid_until>now() AND NOT(z.panel_email=ANY($2::text[]))
           AND n.synced_at<now()-interval '2 minutes'""",sid,names)
        await c.execute("UPDATE subscription_node_sync SET traffic_at=now(),traffic_error=NULL WHERE server_id=$1",sid)


async def service_node(pool,server,client,adapter=XUI):
    sid=server["id"]
    panel=adapter(server,client)
    if not server.get("is_active",True):
        await lifeline.deliver(pool,panel,sid)
        return
    state=await pool.fetchrow("""
      SELECT y.requested_at,y.structure_revision,y.probe_email,
        EXISTS(SELECT FROM lifeline_endpoints e WHERE e.server_id=y.server_id AND e.next_check<=now()) discover,
        y.requested_at IS NOT NULL OR y.checked_at IS NULL OR
        y.checked_at<now()-make_interval(mins=>CASE WHEN y.error IS NULL THEN b.template_minutes ELSE 1 END) templates,
        y.traffic_at IS NULL OR y.traffic_at<=now()-make_interval(secs=>b.traffic_seconds) stats
      FROM subscription_node_sync y JOIN billing_settings b ON b.id=1 WHERE server_id=$1
    """,sid)
    if state.get("discover") or state["requested_at"]:
        await lifeline.discover(pool,panel,sid)
    await lifeline.deliver(pool,panel,sid)
    if state["templates"] or state["stats"]:
        stage="snapshot"
        try:
            async with asyncio.timeout(48):
                if state["probe_email"]:
                    stage="cleanup"
                    await cleanup_probe(pool,sid,panel,state["probe_email"])
                stage="snapshot"
                at=await pool.fetchval("SELECT clock_timestamp()") if state["stats"] else None
                observed=await panel.snapshot(state["structure_revision"])
                if (observed.revision!=state["structure_revision"] and
                        not state.get("discover") and not state["requested_at"]):
                    await lifeline.discover(pool,panel,sid)
                # A template-only snapshot must not write counters or postpone their next collection.
                if state["stats"]:
                    stage="traffic"
                    await traffic(pool,sid,observed.samples,at)
                stage="templates"
                if (state["requested_at"] or state["probe_email"] or
                        observed.revision!=state["structure_revision"]):
                    await refresh(pool,sid,panel,state["requested_at"],observed.revision)
                elif state["templates"]:
                    await pool.execute("""UPDATE subscription_node_sync SET checked_at=now(),error=NULL
                        WHERE server_id=$1""",sid)
        except Exception as exc:
            code=cause(exc)
            log.error("node=%s %s failed: %s",sid,stage,code)
            if stage in ("snapshot","cleanup"):
                await pool.execute("""UPDATE lifeline_endpoints SET ready=false,error=$2,
                    next_check=now()+interval '1 minute' WHERE server_id=$1""",sid,code)
            if stage!="traffic":
                await pool.execute("""UPDATE subscription_node_sync SET error=$2,checked_at=now(),
                    requested_at=CASE WHEN requested_at IS NOT DISTINCT FROM $3 THEN NULL ELSE requested_at END,
                    structure_revision=NULL WHERE server_id=$1""",sid,code,state["requested_at"])
            if state["stats"] and stage!="templates":
                await pool.execute("UPDATE subscription_node_sync SET traffic_error=$2,traffic_at=now() WHERE server_id=$1",sid,code)
            if stage=="cleanup":
                return
    jobs=await pool.fetch("""
      SELECT slot_id,ticket FROM subscription_slot_nodes WHERE server_id=$1 AND due_at<=now()
      ORDER BY due_at,slot_id LIMIT 16
    """,sid)
    if not jobs:
        return
    try:
        async with asyncio.timeout(24):
            errors,_=await xray_retry.deliver_slots(pool,panel,sid,jobs)
    except Exception as exc:
        errors={job["slot_id"]:cause(exc) for job in jobs}
    if errors:
        log.error("node=%s delivery failed slots=%s",sid,errors)
        await pool.executemany("""
            UPDATE subscription_slot_nodes SET attempts=attempts+1,error=$4,
              due_at=now()+make_interval(secs=>least(300,3*power(2,least(attempts,7)))+random()*2)
            WHERE server_id=$1 AND slot_id=$2 AND ticket=$3
        """,[(sid,*j,errors[j["slot_id"]]) for j in jobs if j["slot_id"] in errors])


async def run():
    pool=await db.get_pool()
    client=httpx.AsyncClient(trust_env=False,timeout=8,limits=httpx.Limits(max_connections=12))
    running={}
    gate=asyncio.Semaphore(8)
    async def one(srv):
        async with gate,asyncio.timeout(120):
            await service_node(pool,srv,client)
    # A dedicated connection holds the singleton lease, never an open transaction.
    async with client, pool.acquire() as lease:
        if not await lease.fetchval("SELECT pg_try_advisory_lock(510051)"):
            raise RuntimeError("subscriptions worker already active")
        last=last_mv=0
        while True:
            try:
                async with asyncio.timeout(10):
                    error=None
                    for sid,task in list(running.items()):
                        if task.done():
                            del running[sid]
                            if task.cancelled() or task.exception():
                                error="node:"+str(sid)
                                log.error("node=%s task failed: %s",sid,"cancelled" if task.cancelled() else type(task.exception()).__name__)
                    await lease.execute("UPDATE subscription_worker_heartbeat SET updated_at=now(),last_error=$1 WHERE id=1",error)
                    if -2 not in running:
                        running[-2]=asyncio.create_task(monthly_traffic.reconcile(pool))
                    await lifeline.retire(pool)
                    if time.monotonic()-last>4:
                        if -3 not in running:
                            running[-3]=asyncio.create_task(lifeline.archive_due(pool))
                        await slots.rotate_due(pool)
                        await pool.execute("""INSERT INTO subscription_node_sync(server_id)
                            SELECT id FROM servers WHERE is_active ON CONFLICT DO NOTHING""")
                        last=time.monotonic()
                    due=await pool.fetch("""
                      SELECT x.* FROM servers x JOIN subscription_node_sync y ON y.server_id=x.id
                      JOIN billing_settings b ON b.id=1 WHERE NOT(x.id=ANY($1::int[]))
                      AND (EXISTS(SELECT FROM lifeline_clients l WHERE l.server_id=x.id AND l.due_at<=now())
                      OR (x.is_active
                      AND (EXISTS(SELECT FROM lifeline_endpoints e WHERE e.server_id=x.id AND e.next_check<=now())
                      OR y.requested_at IS NOT NULL OR y.checked_at IS NULL OR y.traffic_at IS NULL
                      OR y.checked_at<now()-make_interval(mins=>CASE WHEN y.error IS NULL THEN b.template_minutes ELSE 1 END)
                      OR y.traffic_at<now()-make_interval(secs=>b.traffic_seconds)
                      OR EXISTS (SELECT FROM subscription_slot_nodes n WHERE n.server_id=x.id AND n.due_at<=now()))))
                      ORDER BY y.requested_at NULLS LAST,y.traffic_at NULLS FIRST,x.id LIMIT 64
                    """,list(running))
                    for r in due:
                        running[r["id"]]=asyncio.create_task(one(dict(server_store._row_to_server(r),_token_configured=bool(r["api_token"]))))
                    if time.monotonic()-last_mv>300 and -1 not in running:
                        running[-1]=asyncio.create_task(pool.execute(
                            "REFRESH MATERIALIZED VIEW CONCURRENTLY user_traffic_total",timeout=60))
                        last_mv=time.monotonic()
            except Exception as exc:
                log.error("worker tick failed: %s",type(exc).__name__)
                if lease.is_closed():
                    raise
            await asyncio.sleep(1)


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO,format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
