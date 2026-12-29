"""Individual panel credentials. Postgres serializes slot admission and revocation."""
import hashlib
import hmac
import json
import secrets
from uuid import uuid4

from core import config, crypto
from stores import subscriptions


def seal(value):
    encrypted = crypto.encrypt(value)
    if not encrypted or not encrypted.startswith("f1:") or encrypted == value:
        raise RuntimeError("slot encryption unavailable")
    return encrypted


def issue():
    return seal(json.dumps(dict(id=str(uuid4()), auth=secrets.token_hex(16),
                                password=secrets.token_hex(16), subId=secrets.token_hex(12))))


def eligible(title, template, assigned, types):
    from stores.bypass import parse_conn_marker
    marker=parse_conn_marker(title)
    if marker["kind"]=="pool":
        stream=template["streamSettings"]
        kind=template["protocol"]
        if kind=="vless":
            kind+="-"+("reality" if stream.get("security")=="reality" else stream["network"])
        return bool(types and (kind in types or "" in types))
    return marker["kind"]!="exit" or marker["exit_id"] in (assigned or [])


def digest(hwid):
    return hashlib.sha256(hwid.encode()).hexdigest()


def link(sid, version):
    if not config.SESSION_SECRET:
        raise RuntimeError("missing signing key")
    mac = hmac.new(config.SESSION_SECRET.encode(), f"sub-v2:{sid}:{version}".encode(),
                   hashlib.sha256).hexdigest()
    return f"s{sid}.{mac}"


async def link_for(c, did):
    r = await c.fetchrow("SELECT id,link_version FROM subscriptions WHERE device_id=$1 AND slot_mode", did)
    return link(*r) if r else did


async def _rotate(c, row, actor):
    generation = await c.fetchval("""
        UPDATE subscription_slots SET generation=generation+1, sealed=$3, rotated_at=clock_timestamp()
        WHERE id=$1 AND generation=$2 AND revoked_at IS NULL RETURNING generation
    """, row["id"], row["generation"], issue())
    if generation:
        await subscriptions.audit(c, actor, "slot.rotate", f"slot={row['id']}", {"generation": generation})
    return generation


async def rotate(c, uid, sid, actor, *, slot=None, expected=None, replace_link=False):
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'")
        sub = await c.fetchrow("""
            SELECT id,device_id,link_version FROM subscriptions
            WHERE id=$1 AND user_id=$2 AND slot_mode FOR UPDATE
        """, sid, uid)
        if not sub:
            raise ValueError("Подписка не найдена.")
        if not replace_link and slot is None and expected is not None:
            current=await c.fetchval("SELECT coalesce(sum(generation),0) FROM subscription_slots WHERE subscription_id=$1 AND revoked_at IS NULL",sid)
            if current!=expected:
                raise ValueError("Обновите список устройств.")
        rows = await c.fetch("""
            SELECT id,generation FROM subscription_slots WHERE subscription_id=$1
            AND revoked_at IS NULL AND ($2::bigint IS NULL OR id=$2) ORDER BY id FOR UPDATE
        """, sid, slot)
        if slot is not None and (not rows or (expected is not None and rows[0]["generation"] != expected)):
            raise ValueError("Устройство или ключ уже изменились. Обновите список.")
        if replace_link:
            version = await c.fetchval("""
                UPDATE subscriptions SET link_version=link_version+1,revision=revision+1
                WHERE id=$1 RETURNING link_version
            """, sid)
            await subscriptions.audit(c, actor, "subscription.relink", f"subscription={sid}", {"version": version})
        for row in rows:
            await _rotate(c, row, actor)
        return len(rows)


async def revoke_missing(c, did):
    # Both single-slot and multi-slot legacy projections are maintained for the cabinet.
    await c.execute("""
        UPDATE subscription_slots z SET revoked_at=now(),generation=generation+1
        FROM subscriptions s JOIN devices d ON s.device_id=d.id
        WHERE z.subscription_id=s.id AND s.device_id=$1 AND z.revoked_at IS NULL
          AND z.hwid_hash IS DISTINCT FROM encode(sha256(convert_to(d.hwid,'UTF8')),'hex')
          AND NOT EXISTS (SELECT FROM device_hwids h WHERE h.device_id=d.id AND
              encode(sha256(convert_to(h.hwid,'UTF8')),'hex')=z.hwid_hash)
    """, did)


RIGHTS = """
 SELECT s.id sid, s.device_id did,s.user_id,s.revision,s.link_version,s.sync_state,
        p.id period_id,p.tier,p.ends_at,d.panel_email,d.assigned_server_ids,
        b.slot_revision,b.slot_profile_hours,b.slot_force_hours,b.slot_rotate_hours,
        r.access,(r.access='FULL' AND s.sync_state IN ('ready','partial')) allowed
 FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
 JOIN devices d ON d.id=s.device_id JOIN users u ON u.user_id=d.user_id
 JOIN billing_settings b ON b.id=1
 JOIN subscription_rights r ON r.id=s.id
 WHERE s.id=$1 AND s.slot_mode
"""


async def admit(c, sid, token, fp):
    hwid = fp.get("hwid")
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'")
        row = await c.fetchrow(RIGHTS + " FOR UPDATE OF s,d", sid)
        if not row or not hmac.compare_digest(token, link(sid,row["link_version"])):
            return 404, None
        if not row["allowed"] and row["access"]!="LIFELINE":
            return 403, None
        did = row["did"]
        if not hwid or len(hwid)>64 or await c.fetchval("""
            SELECT EXISTS(SELECT FROM hwid_blacklist WHERE hwid=$2) OR EXISTS(
             SELECT FROM device_hwid_blocks WHERE device_id=$1 AND hwid=$2
             AND (permanent OR blocked_until>now()))
        """, did,hwid):
            return 0,None
        hashed = digest(hwid)
        item = await c.fetchrow("""
            SELECT id,generation, rotated_at + make_interval(hours=>$3) <= now() AS rotate
            FROM subscription_slots WHERE subscription_id=$1 AND hwid_hash=$2 AND revoked_at IS NULL
            FOR UPDATE
        """,sid,hashed,row["slot_rotate_hours"])
        if row["access"]=="LIFELINE":
            from stores import lifeline
            if not item:
                return 0,None
            if not await lifeline.request_grant(c,item["id"]):
                return 503,None
            return 202,(item["id"],row["link_version"])
        if item:
            slot = item["id"]
            if item["rotate"]:
                await _rotate(c,item,"subscription")
            await c.execute("""UPDATE subscription_slots SET last_seen_at=now()
                    WHERE id=$1 AND last_seen_at<now()-interval '1 minute'""",slot)
            if row["tier"] == 1:
                await c.execute("""UPDATE devices SET hwid_last_seen=now() WHERE id=$1 AND
                    (hwid_last_seen IS NULL OR hwid_last_seen<now()-interval '1 minute')""",did)
            else:
                await c.execute("""UPDATE device_hwids SET last_seen=now() WHERE device_id=$1
                    AND hwid=$2 AND (last_seen IS NULL OR last_seen<now()-interval '1 minute')""",did,hwid)
        else:
            count = await c.fetchval("""SELECT count(*) FROM subscription_slots
                WHERE subscription_id=$1 AND revoked_at IS NULL""",sid)
            if count >= row["tier"]:
                return 0,None
            n = await c.fetchval("SELECT coalesce(max(slot_num),0)+1 FROM subscription_slots WHERE subscription_id=$1",sid)
            email = f"{row['panel_email'].split('_')[0]}_{sid}_{n}"
            meta = [fp.get(k) for k in ("app_name","device_os","device_model","app_version","os_version")]
            if row["tier"] == 1:
                await c.execute("""UPDATE devices SET hwid=$2,app_name=$3,device_os=$4,device_model=$5,
                    app_version=$6,os_version=$7,hwid_bound_at=now(),hwid_last_seen=now() WHERE id=$1""",did,hwid,*meta)
            else:
                await c.execute("""INSERT INTO device_hwids(device_id,hwid,app_name,device_os,device_model,
                    app_version,os_version,last_seen) VALUES($1,$2,$3,$4,$5,$6,$7,now())
                    ON CONFLICT(device_id,hwid) DO UPDATE SET last_seen=now()""",did,hwid,*meta)
            slot = await c.fetchval("""INSERT INTO subscription_slots(subscription_id,slot_num,hwid_hash,
                panel_email,sealed) VALUES($1,$2,$3,$4,$5) RETURNING id""",sid,n,hashed,email,issue())
            await subscriptions.audit(c,"subscription","slot.create",f"subscription={sid}",{"slot":slot})
        return 200, (slot,row["link_version"])


async def rotate_due(pool):
    async with pool.acquire() as c, c.transaction():
        rows = await c.fetch("""
          SELECT z.id,z.generation FROM subscription_slots z JOIN subscriptions s ON s.id=z.subscription_id
          JOIN billing_settings b ON b.id=1 WHERE z.revoked_at IS NULL AND s.paid_until>now()
          AND z.rotated_at<=now()-make_interval(hours=>b.slot_force_hours)
          ORDER BY z.rotated_at,z.id LIMIT 64 FOR UPDATE OF z SKIP LOCKED
        """)
        for r in rows:
            await _rotate(c,r,"system")
        return len(rows)


async def overview(c, uid):
    rows = await c.fetch("""
      SELECT s.id sid,s.device_id,z.id,z.slot_num,z.generation,z.last_seen_at,z.revoked_at,
             coalesce(sum(n.up_sum+n.down_sum),0)::bigint bytes,
             count(*) FILTER(WHERE n.error IS NOT NULL) failed,
             count(*) FILTER(WHERE n.due_at IS NOT NULL) pending,
             count(*) FILTER(WHERE n.active AND n.generation=z.generation) ready
      FROM subscriptions s LEFT JOIN subscription_slots z ON z.subscription_id=s.id
      LEFT JOIN subscription_slot_nodes n ON n.slot_id=z.id
      WHERE s.slot_mode AND s.user_id=$1 GROUP BY s.id,z.id ORDER BY s.id,z.slot_num
    """,uid)
    result = {}
    for r in rows:
        rec = result.setdefault(r["sid"],dict(id=r["sid"],device_id=r["device_id"],slots=[],bytes=0))
        rec["bytes"] += r["bytes"]
        if r["id"] and not r["revoked_at"]:
            rec["slots"].append({k:r[k] for k in ("id","slot_num","generation","bytes","pending","ready","failed")})
    return list(result.values())
