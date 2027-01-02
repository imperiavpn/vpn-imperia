"""Individual Lifeline grants. No shared UUID, panel call or secret in a public cache key."""
import asyncio
import hashlib
import json
import logging
import secrets
import time

from starlette.responses import Response
from core import crypto
from panel import xray_api, xray_json
from panel.slot_adapter import Change, PanelError
from stores import monthly_traffic, pool_store, slots, sub_cache, subscriptions, project_settings as project

log=logging.getLogger(__name__)
HEADERS={"Cache-Control":"no-store"}
HEALTHY="""e.ready AND e.applied_domains=b.lifeline_domains AND x.is_active
           AND e.checked_at>statement_timestamp()-interval '10 minutes'
           AND EXISTS(SELECT FROM pool_connections pc JOIN server_pools sp ON sp.id=pc.pool_id
                      WHERE pc.server_id=e.server_id AND sp.pool_kind='lifeline')"""


async def discover(pool, panel, sid):
    expected=await pool.fetchval("SELECT lifeline_domains FROM billing_settings WHERE id=1")
    verified=error=None
    try:
        async with asyncio.timeout(18):
            verified=await xray_api.inspect_lifeline(panel,expected)
    except Exception as exc:
        error=str(exc) if isinstance(exc,PanelError) else type(exc).__name__
        if error!="missing":
            log.warning("Lifeline discovery node=%d cause=%s",sid,error)
    async with pool.acquire() as c:
        return await pool_store.lifeline_record(c,sid,expected,verified,error)


async def request_grant(c, slot):
    # The caller locks the slot under the subscription lock. Never move a live key.
    if await c.fetchval("SELECT EXISTS(SELECT FROM lifeline_clients WHERE slot_id=$1)",slot):
        return True
    return bool(await c.fetchval(f"""
        INSERT INTO lifeline_clients(slot_id,server_id,email,sealed,generation,expires,ip_limit)
        SELECT z.id,x.id,$2,$3,z.generation,r.until_at,b.slot_ip_limit FROM slot_rights r
        JOIN subscription_slots z ON z.id=r.id JOIN billing_settings b ON b.id=1
        CROSS JOIN lifeline_endpoints e JOIN servers x ON x.id=e.server_id
        WHERE z.id=$1 AND r.access='LIFELINE' AND {HEALTHY}
        ORDER BY md5(x.id::text || ':' || z.id::text) LIMIT 1
        ON CONFLICT DO NOTHING RETURNING true""",slot,"lifeline-"+secrets.token_hex(12),slots.issue()))


async def archive_due(pool):
    """Retire only expired slot subscriptions. The billing timeline remains intact."""
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='5s'")
        mode,days=await c.fetchrow("SELECT lifeline_mode,lifeline_days FROM billing_settings WHERE id=1 FOR SHARE")
        if mode=="unlimited":
            return []
        # Lock the same subscription as a concurrent payment. Never archive a
        # prepaid next period, even when the ARQ period transition is delayed.
        rows=await c.fetch("""
            WITH due AS MATERIALIZED (
              SELECT s.id FROM subscriptions s
              JOIN devices d ON d.id=s.device_id
              JOIN subscription_periods p ON p.id=s.active_period_id
              WHERE s.slot_mode AND s.lifeline_archived_at IS NULL
                AND s.paid_until<=now()-make_interval(hours=>$1)
                AND d.expires_at<=now()-make_interval(hours=>$1) AND p.ends_at<=now()
                AND NOT EXISTS(SELECT FROM subscription_periods nx
                               WHERE nx.subscription_id=s.id AND nx.ends_at>now())
              ORDER BY s.paid_until,s.id LIMIT 64 FOR UPDATE OF s SKIP LOCKED
            )
            UPDATE subscriptions s SET lifeline_archived_at=now(),link_version=link_version+1
            FROM due WHERE s.id=due.id RETURNING s.id
        """,days*24 if mode=="days" else 0)
        ids=[r["id"] for r in rows]
        if ids:
            # Existing slot_changed and life_slot triggers enqueue both deletes.
            # A stale delivery cannot overwrite a newer generation / ticket.
            await c.execute("""UPDATE subscription_slots SET revoked_at=now(),generation=generation+1
                WHERE subscription_id=ANY($1::bigint[]) AND revoked_at IS NULL""",ids)
            await subscriptions.audit(c,"system","subscription.archive","lifeline",
                                      {"ids":ids,"mode":mode,"days":days if mode=="days" else 0})
        return ids


async def retire(pool):
    # A durable tombstone survives an offline panel and any ambiguous deletion.
    return await pool.execute("""
        WITH due AS MATERIALIZED (
            SELECT slot_id FROM lifeline_clients WHERE NOT retiring AND verify_at<=now()
            ORDER BY verify_at,slot_id LIMIT 256 FOR UPDATE SKIP LOCKED
        ), checked AS (
            SELECT l.slot_id, NOT x.is_active OR r.access<>'LIFELINE'
             OR l.expires IS DISTINCT FROM r.until_at OR z.generation<>l.generation
             OR l.ip_limit<>b.slot_ip_limit AS stale
            FROM due JOIN lifeline_clients l USING(slot_id)
            JOIN slot_rights r ON r.id=l.slot_id JOIN subscription_slots z ON z.id=r.id
            JOIN billing_settings b ON b.id=1 JOIN servers x ON x.id=l.server_id)
        UPDATE lifeline_clients l SET retiring=q.stale,ready=l.ready AND NOT q.stale,
          verify_at=least(l.expires,now()+interval '5 minutes'),
          ticket=ticket+q.stale::int,due_at=CASE WHEN q.stale THEN now() ELSE l.due_at END,
          attempts=CASE WHEN q.stale THEN 0 ELSE l.attempts END
        FROM checked q WHERE l.slot_id=q.slot_id""")


async def deliver(pool,panel,sid):
    rows=await pool.fetch(f"""
      SELECT l.*,z.subscription_id,e.inbound_id,e.outbound,
        (r.access='LIFELINE' AND NOT l.retiring AND l.generation=z.generation
          AND l.expires IS NOT DISTINCT FROM r.until_at AND l.ip_limit=b.slot_ip_limit
          AND {HEALTHY}) wanted
      FROM lifeline_clients l JOIN slot_rights r ON r.id=l.slot_id
      JOIN subscription_slots z ON z.id=l.slot_id JOIN lifeline_endpoints e ON e.server_id=l.server_id
      JOIN servers x ON x.id=e.server_id JOIN billing_settings b ON b.id=1
      WHERE l.server_id=$1 AND l.due_at<=now() ORDER BY l.retiring DESC,l.due_at LIMIT 12""",sid)
    if not rows:
        return
    changes=[]
    errors={}
    for row in rows:
        try:
            want=row["wanted"]
            changes.append(Change(row["email"],json.loads(crypto.decrypt(row["sealed"])) if want else {},
                [(row["inbound_id"],json.loads(row["outbound"]))] if want else [],
                row["ip_limit"],int(row["expires"].timestamp()*1000) if row["expires"] else 0,
                "upsert" if want else "delete",row["subscription_id"]))
        except Exception as exc:
            errors[row["email"]]=type(exc).__name__
    if changes:
        try:
            async with asyncio.timeout(23):
                errors.update(await panel.apply_batch(changes))
        except Exception as exc:
            errors.update({ch.email:type(exc).__name__ for ch in changes})
    if errors:
        log.error("Lifeline node=%d failed=%d codes=%s",sid,len(errors),sorted(set(errors.values())))
    async with pool.acquire() as c,c.transaction():
        await c.executemany("""UPDATE lifeline_clients SET error=$4,attempts=attempts+1,
            due_at=now()+make_interval(secs=>least(300,3*power(2,least(attempts,7)))+random()*2)
            WHERE slot_id=$1 AND ticket=$2 AND email=$3""",
            [(r["slot_id"],r["ticket"],r["email"],errors[r["email"]]) for r in rows if r["email"] in errors])
        for wanted,sql in [(True,"UPDATE lifeline_clients SET ready=true,error=NULL,due_at=NULL,attempts=0"),
                            (False,"DELETE FROM lifeline_clients")]:
            await c.executemany(sql+" WHERE slot_id=$1 AND ticket=$2 AND email=$3",
                [(r["slot_id"],r["ticket"],r["email"]) for r in rows
                 if r["wanted"]==wanted and r["email"] not in errors])


async def serve(pool,slot,version,kind,ua):
    from stores.slot_json import revoked
    async def current():
        return await pool.fetchrow(f"""
          SELECT l.email,l.sealed,l.expires,e.outbound,b.slot_profile_hours,
                 b.lifeline_domains,b.policy_revision,z.generation,m.uploaded,m.downloaded,m.cap,b.profile_web_enabled,b.profile_web_url,
   b.profile_support_enabled,b.profile_support_url,b.profile_announce_enabled,b.profile_announce,
    b.profile_telegram_enabled,b.profile_telegram_url,b.profile_links
          FROM lifeline_clients l JOIN slot_rights r ON r.id=l.slot_id
          JOIN subscription_slots z ON z.id=l.slot_id JOIN subscriptions s ON s.id=z.subscription_id
          JOIN subscription_meter m ON m.sid=s.id
          JOIN lifeline_endpoints e ON e.server_id=l.server_id JOIN servers x ON x.id=e.server_id
          JOIN billing_settings b ON b.id=1
          WHERE l.slot_id=$1 AND s.link_version=$2 AND l.generation=z.generation
            AND l.ready AND NOT l.retiring AND r.access='LIFELINE'
            AND l.expires IS NOT DISTINCT FROM r.until_at AND l.ip_limit=b.slot_ip_limit
            AND {HEALTHY}""",slot,version)
    row=await current()
    for delay in (.2,.4,.7,1,1.3,1.4):
        if row:
            break
        await asyncio.sleep(delay)
        row=await current()
    if not row:
        if await revoked(pool,slot,version):
            return Response(status_code=404,headers=HEADERS)
        return Response(status_code=503,headers={**HEADERS,"Retry-After":"3"})
    expiry=row["expires"]
    signature=hashlib.sha256(subscriptions.encode([row["email"],row["outbound"],row["generation"],
              row["policy_revision"],kind,version,project.revision()]).encode()).hexdigest()
    key=f"sub:resp:slot:life:{slot}:{signature}"
    body=await sub_cache.slot_get(key)
    if body is None:
        from stores.slot_json import personalize
        ob=personalize(json.loads(row["outbound"]),json.loads(crypto.decrypt(row["sealed"])))
        profile=await asyncio.to_thread(xray_json.build_connection_profile,
            "Lifeline · продлите подписку","",kind,telegram_only=True,user_agent=ua,prepared=ob)
        rule=profile["routing"]["rules"][0]
        from stores.subscription_policy import domains
        rule["domain"]=list(dict.fromkeys(domains(row["lifeline_domains"])+rule["domain"]))
        body=json.dumps([profile],ensure_ascii=False)
        await sub_cache.slot_put(key,body,expiry.timestamp() if expiry else time.time()+300)
    latest=await current()
    if not latest or any(latest[k]!=row[k] for k in row.keys() if k not in ("uploaded","downloaded")) or (expiry and expiry.timestamp()<=time.time()):
        return Response(status_code=404 if await revoked(pool,slot,version) else 403,headers=HEADERS)
    return Response(body,media_type="application/json",headers={**HEADERS,**project.headers("profile_title_lifeline",kind=kind),
        "profile-update-interval":str(row["slot_profile_hours"]),
        **monthly_traffic.headers(latest,expiry,kind=kind,ua=ua)})
