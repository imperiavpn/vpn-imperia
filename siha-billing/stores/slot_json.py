"""Panel-independent JSON subscription. All I/O is local Postgres and Redis."""
import asyncio
import base64
import copy
import hashlib
import json
import logging
import re
import time

from starlette.responses import Response
from core import crypto
from panel import xray_json
from stores import monthly_traffic, slots, sub_cache, subscriptions, project_settings as project

log=logging.getLogger(__name__)
_locks=[asyncio.Lock() for _ in range(128)]
_HEADERS={"Cache-Control":"no-store"}
_TOKEN=re.compile(r"s([1-9][0-9]{0,17})\.[0-9a-f]{64}")

# Resolve eligibility and the cache identity in one statement, including membership and routing.
STATE="""
 SELECT s.id,s.device_id,s.user_id,s.revision,s.link_version,p.id period,p.ends_at,s.paid_until,
   m.uploaded,m.downloaded,m.cap,b.profile_web_enabled,b.profile_web_url,
   b.profile_support_enabled,b.profile_support_url,b.profile_announce_enabled,b.profile_announce,
    b.profile_telegram_enabled,b.profile_telegram_url,b.profile_links,
   z.generation,b.slot_revision,b.slot_profile_hours,b.policy_revision,b.sub_decoy,b.geo_mode,
   (SELECT jsonb_object_agg(k,jsonb_build_array(
       (SELECT url FROM geo_sources WHERE name=k AND enabled ORDER BY priority,id LIMIT 1),
       a.sha256,extract(epoch from a.updated_at)))
     FROM unnest(ARRAY['geosite.dat','geoip.dat']) k LEFT JOIN geo_artifacts a ON a.name=k) releases,
   least(p.ends_at,d.expires_at,s.paid_until,z.rotated_at+make_interval(hours=>b.slot_force_hours)) deadline,
   (SELECT jsonb_agg(jsonb_build_array(x.id,y.revision,x.name,x.display_name,x.sort_order, (SELECT array_agg(pc.conn_type ORDER BY pc.id) FROM pool_connections pc JOIN subscription_period_pools pp ON pp.pool_id=pc.pool_id JOIN server_pools sp ON sp.id=pc.pool_id WHERE pp.period_id=p.id AND pc.server_id=x.id AND sp.pool_kind IN ('connection','split')))
            ORDER BY x.sort_order,x.id)
    FROM subscription_slot_nodes n JOIN servers x ON x.id=n.server_id
    JOIN subscription_node_sync y ON y.server_id=n.server_id
    WHERE n.slot_id=z.id AND n.active AND x.is_active AND x.id=ANY(d.assigned_server_ids)
     AND n.generation=z.generation AND n.template_revision=y.revision) nodes,
   (SELECT jsonb_agg(jsonb_build_array(kind,target,value) ORDER BY sort_order,id)
      FROM routing_rules WHERE is_active) rules,
   (SELECT jsonb_agg(to_jsonb(sp)||jsonb_build_object('members',
      (SELECT array_agg(ps.server_id ORDER BY ps.server_id) FROM pool_servers ps
       WHERE ps.pool_id=sp.id AND ps.server_id=ANY(d.assigned_server_ids))) ORDER BY sp.sort_order,sp.id)
      FROM subscription_period_pools pp JOIN server_pools sp ON sp.id=pp.pool_id
      WHERE pp.period_id=p.id AND coalesce(sp.pool_kind,'server')='server') pools
 FROM subscription_slots z JOIN subscriptions s ON z.subscription_id=s.id
 JOIN subscription_meter m ON m.sid=s.id
 JOIN devices d ON s.device_id=d.id JOIN users u ON u.user_id=d.user_id
 JOIN subscription_periods p ON p.id=s.active_period_id JOIN billing_settings b ON b.id=1
 WHERE z.id=$1 AND s.link_version=$2 AND z.revoked_at IS NULL
 AND EXISTS(SELECT FROM slot_rights r WHERE r.id=z.id AND r.access='FULL')
 AND s.slot_mode AND s.sync_state IN ('ready','partial')
 AND NOT coalesce(d.is_paused,false) AND NOT coalesce(u.is_deleted,false)
 AND NOT u.is_frozen AND NOT u.subscription_stopped AND NOT u.is_chargeback_banned
 AND p.starts_at<=statement_timestamp() AND p.ends_at>statement_timestamp()
 AND z.rotated_at+make_interval(hours=>b.slot_force_hours)>statement_timestamp()
 AND NOT EXISTS(SELECT FROM hwid_blacklist WHERE hwid=$3)
 AND NOT EXISTS(SELECT FROM device_hwid_blocks WHERE device_id=d.id AND hwid=$3
     AND (permanent OR blocked_until>statement_timestamp()))
"""


def personalize(template,keys):
    # JSON values only. Never interpolate JSON text or change keys.
    identity={"{uuid}":keys["id"],"{password}":keys["password"],"{auth}":keys["auth"],
              "{flow}":"xtls-rprx-vision"}
    def visit(value):
        if isinstance(value,dict):
            return {k:visit(v) for k,v in value.items() if k!="_alternatives"}
        if isinstance(value,list):
            return [visit(v) for v in value]
        return identity.get(value,value) if isinstance(value,str) else value
    return visit(template)


def render(state, rows, kind, ua):
    nodes=json.loads(state["nodes"])
    by_server={n[0]:[] for n in nodes}
    pools={}
    for pool in json.loads(state["pools"] or "[]"):
        for member in pool.pop("members") or []:
            pools.setdefault(member,pool)
    creds=json.loads(crypto.decrypt(rows[0]["sealed"]))
    from stores.bypass import parse_conn_marker
    separate=[]
    types={n[0]:n[5] for n in nodes}
    for r in rows:
        template=json.loads(r["outbound"])
        if slots.eligible(r["title"],template,by_server,types[r["server_id"]]):
            marker=parse_conn_marker(r["title"])
            for variant in [template,*template.get("_alternatives",[])]:
                obj=personalize(variant,creds)
                if marker["kind"] in ("only","double","pool"):
                    separate.append((r["server_id"],marker["name"],copy.deepcopy(obj)))
                if marker["kind"] not in ("only","pool"):
                    by_server[r["server_id"]].append(obj)
    profiles=[]
    routes={}
    containers=[(node,display or name,by_server[node]) for node,_,name,display,_,_ in nodes]
    containers.extend((node,name,[outbound]) for node,name,outbound in separate)
    for node,name,proxies in containers:
        options=pools.get(node) or {}
        ref=options.get("routing_ref")
        if ref not in routes:
            routes[ref]=xray_json.load_routing_config(ref)
        profile=xray_json.build_profile(name,[],kind,happ_routing=routes[ref],
            user_agent=ua,overrides=options,prepared=proxies,decoy_uri=state['sub_decoy'])
        if not profile:
            continue
        extra=[]
        for action,target,value in json.loads(state["rules"] or "[]"):
            if target not in ("domain","ip") or action not in ("block","direct","proxy","vpn"):
                raise ValueError("unsupported routing rule")
            dest=({"outboundTag":action} if action in ("block","direct") else
                  {k:v for k,v in profile["routing"]["rules"][-1].items() if k.endswith("Tag")})
            extra.append({"type":"field",target:[value],**dest})
        profile["routing"]["rules"][:0]=extra
        profiles.append(profile)
    if not profiles:
        raise ValueError("empty profiles")
    return json.dumps(profiles,ensure_ascii=False,separators=(",",":"))


async def revoked(pool,slot,version):
    return not await pool.fetchval("""SELECT EXISTS(SELECT FROM subscription_slots z
        JOIN subscriptions s ON s.id=z.subscription_id WHERE z.id=$1 AND s.slot_mode
        AND s.link_version=$2)""",slot,version,timeout=3)


def _encoded(value):
    return "base64:"+base64.b64encode(value.encode("utf-8")).decode("ascii")


def limited_profile(kind,settings,ua=""):
    """Report a restriction without routing a single connection to a working node."""
    title=project.title("profile_title_stopped").strip()
    short=title
    message="Проверьте устройство и свободные места"
    if kind in {"happ","incy"} and len(title)>25:
        suffix=title.rpartition(" · ")[2].strip()
        short=suffix if suffix and len(suffix)<=25 else "Доступ ограничен"
    profile=xray_json.build_notice_profile(message,kind)
    # A probe sent through this *local* block gets an explicit denial. The subscription itself is HTTP 200.
    profile["outbounds"][0]["settings"]={"response":{"type":"http"}}
    if settings["sub_decoy"]:
        profile["outbounds"].append(xray_json._build_decoy("notice",settings["sub_decoy"]))
    headers={**_HEADERS,"profile-update-interval":str(settings["slot_profile_hours"]),
             "content-disposition":'attachment; filename="subscription.json"'}
    headers.update(monthly_traffic.publication(settings,kind,ua))
    if short:
        headers["profile-title"]=_encoded(short)
    if kind=="happ":
        headers.update({"subscription-ping-onopen-enabled":"0","proxy-ping-timeout":"5"})
    if kind=="incy" and title!=short:
        headers["profile-description"]=_encoded(title)
    body=json.dumps([profile],ensure_ascii=False,separators=(",",":")).encode("utf-8")
    return Response(body,media_type="application/json",headers=headers)


async def serve(pool, token, fp, ua, variant):
    match=_TOKEN.fullmatch(token)
    if not match:
        return Response(status_code=404,headers=_HEADERS)
    async with pool.acquire() as c:
        code, identity=await slots.admit(c,int(match[1]),token,fp)
    if code==202:
        from stores import lifeline
        return await lifeline.serve(pool,*identity,xray_json.client_kind_from_ua(ua),ua)
    if code==0:
        cfg=await pool.fetchrow("""SELECT sub_decoy,slot_profile_hours,profile_announce_enabled,profile_announce,
            profile_web_enabled,profile_web_url,profile_telegram_enabled,profile_telegram_url,
            profile_support_enabled,profile_support_url,profile_links FROM billing_settings WHERE id=1""",timeout=3)
        return limited_profile(xray_json.client_kind_from_ua(ua),cfg,ua)
    if code!=200:
        return Response(status_code=code,headers=_HEADERS)
    slot,version=identity
    async def current():
        return await pool.fetchrow(STATE,slot,version,fp["hwid"])
    state=await current()
    # Initial provisioning is asynchronous. Never fetch panel JSON on the request path.
    for delay in (.15,.35,.65,1,1.25,1.5):
        if not state or state["nodes"]:
            break
        await asyncio.sleep(delay)
        state=await current()
    if not state or not state["nodes"]:
        if await revoked(pool,slot,version):
            return Response(status_code=404,headers=_HEADERS)
        return Response(status_code=503,headers={**_HEADERS,"Retry-After":"3"})
    def cache_state(row):
        return {k:v for k,v in row.items() if k not in ("uploaded","downloaded")} if row else None
    signature=hashlib.sha256(subscriptions.encode([cache_state(state),variant,project.revision()]).encode()).hexdigest()
    key=f"sub:resp:slot:{slot}:{state['generation']}:{signature}"
    kind=xray_json.client_kind_from_ua(ua)
    async with _locks[slot%len(_locks)]:
        body=await sub_cache.slot_get(key)
        if body is None:
            rows=await pool.fetch("""
              SELECT t.server_id,t.title,t.outbound,z.sealed FROM node_outbound_templates t
              JOIN subscription_slots z ON z.id=$1 AND z.generation=$2 AND z.revoked_at IS NULL
              WHERE t.server_id=ANY($3::int[]) ORDER BY t.server_id,t.inbound_id
            """,slot,state["generation"],[n[0] for n in json.loads(state["nodes"])])
            if not rows:
                return Response(status_code=404 if await revoked(pool,slot,version) else 503,headers=_HEADERS)
            body=await asyncio.to_thread(render,state,rows,kind,ua)
            await sub_cache.slot_put(key,body,state["deadline"].timestamp())
    latest=await current()
    if cache_state(state)!=cache_state(latest) or state["deadline"].timestamp()<=time.time():
        return Response(status_code=404 if await revoked(pool,slot,version) else 503,headers=_HEADERS)
    extra={}
    if xray_json.client_supports_routing_header(ua):
        from core import config
        from stores import geo_files
        releases=json.loads(state["releases"])
        if any(v[0] or v[1] for v in releases.values()):
            profile=await asyncio.to_thread(xray_json.load_routing_config)
            profile=geo_files.routing(profile,state["geo_mode"],releases,
                "https://"+config.MAIN_DOMAIN if config.MAIN_DOMAIN else "")
            raw=base64.b64encode(json.dumps(profile).encode()).decode()
            if len(raw)<7600:
                extra["routing"]=kind+"://routing/onadd/"+raw
            else:
                log.error("Routing header exceeds size limit")
    if extra and await revoked(pool,slot,version):
        return Response(status_code=404,headers=_HEADERS)
    return Response(body,media_type="application/json",headers={**_HEADERS,**extra,**project.headers(kind=kind),
        "profile-update-interval":str(state["slot_profile_hours"]),
        **monthly_traffic.headers(latest,latest["paid_until"],kind=kind,ua=ua)})
