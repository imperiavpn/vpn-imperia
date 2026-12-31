"""Owner-only subscription controls, with optimistic locking and redacted audit events."""
import asyncio
import ipaddress
import json
import logging
import re
from typing import Literal
from fastapi import APIRouter,Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel,ConfigDict,Field,ValidationError
from api.admin._common import _is_authed,_need_login_json,audit_log
from stores import geo_files,subscription_policy as policy,subscriptions,monthly_traffic

router=APIRouter(prefix="/admin/api/subscription-policy")
log=logging.getLogger(__name__)
tasks=set()
gate=asyncio.Semaphore(5)


def failure(msg,status=400):
    return JSONResponse({"status":"error","msg":msg},status)


class Strict(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)


class Source(Strict):
    name: Literal["geoip.dat","geosite.dat"]
    url: str=Field(min_length=10,max_length=512)
    sha256: str=Field(pattern="^[a-f0-9]{64}$")
    priority: int=Field(ge=0,le=9999)
    enabled: bool


class Rule(Strict):
    target: Literal["ip","domain"]
    kind: Literal["direct","block","proxy","vpn"]
    value: str=Field(min_length=1,max_length=255)
    is_active: bool
    note: str=Field(default="",max_length=255)


class Profile(Strict):
    slot_month_gb: int=Field(ge=0,le=10000000)
    profile_web_enabled: bool
    profile_web_url: str=Field(max_length=1000)
    profile_telegram_enabled: bool=False
    profile_telegram_url: str=Field(default="",max_length=1000)
    profile_links: dict[str,list[str]]=Field(default_factory=dict)
    profile_support_enabled: bool
    profile_support_url: str=Field(max_length=1000)
    profile_announce_enabled: bool
    profile_announce: str=Field(max_length=500)


class Settings(Strict):
    profile: Profile|None=None
    policy_revision: int
    lifeline_mode: Literal["days","disabled","unlimited"]
    lifeline_days: int=Field(ge=1,le=3650)
    lifeline_domains: list[str] | str
    sub_decoy: str|None=None
    links_beta: bool
    confirm_beta: bool=False
    geo_mode: Literal["server","direct"]
    sources: list[Source]=Field(max_length=16)
    rules: list[Rule]=Field(max_length=256)


async def overview(c):
    settings=dict(await c.fetchrow("""SELECT policy_revision,lifeline_mode,lifeline_days,
        lifeline_domains,sub_decoy<>'' AS has_decoy,links_beta,geo_mode FROM billing_settings WHERE id=1"""))
    settings["profile"]=dict(await c.fetchrow("""SELECT slot_month_gb,profile_web_enabled,profile_web_url,
        profile_telegram_enabled,profile_telegram_url,profile_links,
        profile_support_enabled,profile_support_url,profile_announce_enabled,profile_announce
        FROM billing_settings WHERE id=1"""))
    settings["profile"]["profile_links"]=monthly_traffic.layout(settings["profile"]["profile_links"])
    settings["link_clients"]=monthly_traffic.client_links()
    settings["link_labels"]=monthly_traffic.LINK_LABELS
    for name,query in (
        ("sources","SELECT name,url,sha256,priority,enabled,error,checked_at FROM geo_sources ORDER BY name,priority,id"),
        ("rules","SELECT target,kind,value,is_active,coalesce(note,'') note FROM routing_rules ORDER BY sort_order,id"),
        ("geo","SELECT name,updated_at,checked_at,size_bytes FROM geo_artifacts ORDER BY name"),
        ("nodes","""SELECT e.server_id id,x.name,x.is_active,e.inbound_id,e.error,e.checked_at,
            e.ready AND e.checked_at>now()-interval '10 minutes' AS ready,
            CASE WHEN a.status='pending' AND a.updated_at<now()-interval '30 minutes'
                 THEN 'failed' ELSE a.status END result,a.updated_at,a.revision FROM lifeline_endpoints e JOIN servers x ON x.id=e.server_id
            LEFT JOIN lifeline_rollouts a ON a.server_id=x.id ORDER BY x.id""")):
        settings[name]=[dict(r) for r in await c.fetch(query)]
    settings["geo_worker"]=dict(await c.fetchrow("""SELECT updated_at,next_sync,error,
       coalesce(updated_at>now()-interval '20 seconds',false) healthy FROM geo_heartbeat WHERE id=1"""))
    settings["suggestions"]=[r[0] for r in await c.fetch("SELECT name FROM edge_domains WHERE enabled ORDER BY name")]
    return settings


@router.get("")
async def state(request:Request):
    if not _is_authed(request):
        return _need_login_json()
    async with asyncio.timeout(6),request.app.state.db.acquire() as c,c.transaction(isolation="repeatable_read",readonly=True):
        return {"status":"ok","data":await overview(c)}


async def validate(p):
    if p.profile:
        from stores import project_settings
        a=p.profile
        a.profile_links=monthly_traffic.layout(a.profile_links)
        try:
            a.profile_telegram_url=project_settings.url(a.profile_telegram_url.strip(),"Telegram")
            a.profile_web_url=project_settings.url(a.profile_web_url.strip(),"Сайт")
            a.profile_support_url=project_settings.url(a.profile_support_url.strip(),"Поддержка")
        except project_settings.Invalid as exc:
            raise ValueError("header_url") from exc
        a.profile_announce=a.profile_announce.strip()
        if (a.profile_web_enabled and not a.profile_web_url or
            a.profile_telegram_enabled and not a.profile_telegram_url or
            a.profile_support_enabled and not a.profile_support_url or
            a.profile_announce_enabled and not a.profile_announce):
            raise ValueError("header_empty")
    p.lifeline_domains=policy.domains(p.lifeline_domains)
    if p.sub_decoy is not None:
        p.sub_decoy=policy.decoy(p.sub_decoy)
    for rule in p.rules:
        if rule.target=="ip":
            if not re.fullmatch("geoip:[a-z0-9_-]+",rule.value):
                ipaddress.ip_network(rule.value,strict=False)
        elif not re.fullmatch("geosite:[a-z0-9_-]+",rule.value):
            policy.domain(rule.value.removeprefix("full:").removeprefix("domain:"))
    seen=set()
    for s in p.sources:
        s.url=geo_files.source_url(s.url,s.name)
        if (s.name,s.url) in seen:
            raise ValueError("duplicate_source")
        seen.add((s.name,s.url))
    if p.geo_mode=="direct":
        # No fetch in direct mode. Reject targets resolving to private addresses.
        limit=asyncio.Semaphore(6)
        async def public(s):
            async with limit:
                await geo_files.pinned(s.url)
        checks=await asyncio.gather(*(public(s) for s in p.sources if s.enabled),return_exceptions=True)
        if any(isinstance(x,BaseException) for x in checks):
            raise ValueError("geo_destination")


async def save(c,p,actor):
    old=await c.fetchrow("SELECT * FROM billing_settings WHERE id=1 FOR UPDATE")
    if p.policy_revision!=old["policy_revision"]:
        raise ValueError("revision")
    if p.links_beta and not old["links_beta"] and not p.confirm_beta:
        raise ValueError("beta")
    rev=await c.fetchval("""UPDATE billing_settings SET lifeline_mode=$1,lifeline_days=$2,
       lifeline_domains=$3,sub_decoy=coalesce($4,sub_decoy),links_beta=$5,geo_mode=$6,
       updated_at=now(),policy_revision=policy_revision+1 WHERE id=1 RETURNING policy_revision""",
       p.lifeline_mode,p.lifeline_days,p.lifeline_domains,p.sub_decoy,p.links_beta,p.geo_mode)
    if p.profile:
        a=p.profile
        await c.execute("""UPDATE billing_settings SET slot_month_gb=$1,profile_web_enabled=$2,
            profile_web_url=$3,profile_support_enabled=$4,profile_support_url=$5,
            profile_announce_enabled=$6,profile_announce=$7,profile_telegram_enabled=$8,
            profile_telegram_url=$9,profile_links=$10::jsonb WHERE id=1""",a.slot_month_gb,
            a.profile_web_enabled,a.profile_web_url,a.profile_support_enabled,a.profile_support_url,
            a.profile_announce_enabled,a.profile_announce,a.profile_telegram_enabled,a.profile_telegram_url,
            json.dumps(monthly_traffic.layout(a.profile_links)))
    if old["lifeline_domains"]!=p.lifeline_domains:
        await c.execute("UPDATE lifeline_endpoints SET ready=false,error='rules_mismatch',next_check=now()")
    await c.executemany("""INSERT INTO geo_sources(name,url,sha256,priority,enabled) VALUES($1,$2,$3,$4,$5)
        ON CONFLICT(name,url) DO UPDATE SET sha256=excluded.sha256,priority=excluded.priority,enabled=excluded.enabled""",
        [(s.name,s.url,s.sha256,s.priority,s.enabled) for s in p.sources])
    await c.execute("""DELETE FROM geo_sources g WHERE NOT EXISTS(SELECT FROM unnest($1::text[],$2::text[]) t(n,u)
                    WHERE t.n=g.name AND t.u=g.url)""",[s.name for s in p.sources],[s.url for s in p.sources])
    await c.execute("UPDATE geo_heartbeat SET next_sync=now() WHERE id=1")
    rows=[(r.kind,r.target,r.value,r.is_active,r.note) for r in p.rules]
    current=await c.fetch("SELECT kind,target,value,is_active,coalesce(note,'') FROM routing_rules ORDER BY sort_order,id")
    if rows!=[tuple(r) for r in current]:
        await c.execute("DELETE FROM routing_rules")
        await c.executemany("""INSERT INTO routing_rules(kind,target,value,is_active,note,sort_order)
            VALUES($1,$2,$3,$4,$5,$6)""",[(*r,i) for i,r in enumerate(rows)])
    old=dict(old)
    old["profile_links"]=monthly_traffic.layout(old["profile_links"])
    await subscriptions.audit(c,actor,"subscription.policy","billing_settings",
        dict(revision=rev,profile_fields=[k for k,v in p.profile.model_dump().items() if old[k]!=v] if p.profile else [],
             month_gb=p.profile.slot_month_gb if p.profile else old["slot_month_gb"],mode=p.lifeline_mode,days=p.lifeline_days,domains=len(p.lifeline_domains),
             links_beta=p.links_beta,geo=p.geo_mode,sources=len(p.sources),rules=len(rows),
             decoy_changed=p.sub_decoy is not None))
    return rev


@router.post("/save")
async def update(request:Request,data:dict):
    if not _is_authed(request):
        return _need_login_json()
    try:
        p=Settings.model_validate(data)
        async with asyncio.timeout(16):
            await validate(p)
        async with asyncio.timeout(6),request.app.state.db.acquire() as c,c.transaction():
            rev=await save(c,p,audit_log.admin_who(request))
        return {"status":"ok","revision":rev}
    except policy.DomainListError as exc:
        return JSONResponse({"status":"error","field":"lifeline_domains","line":exc.line,
                             "position":exc.position,"msg":str(exc)},400)
    except ValueError as exc:
        msg=str(exc) if not isinstance(exc,ValidationError) else "schema"
        if msg=="header_layout":
            return failure("Проверьте назначение кнопок приложений.")
        if msg=="header_url":
            return failure("Укажите публичные ссылки HTTPS без пробелов и секретов.")
        if msg=="header_empty":
            return failure("Заполните включённые ссылки и объявление или отключите их.")
        if msg=="beta":
            return failure("Подтвердите бета-режим. Возможны сбои.")
        if msg=="revision":
            return failure("Параметры изменились. Обновите страницу.",409)
        if msg.startswith("geo_") or msg=="duplicate_source":
            return failure("Проверьте HTTPS-источники Geo, публичный адрес и отсутствие дублей.")
        return failure("Проверьте поля, домены, правила и контрольные суммы SHA-256.")
    except Exception as exc:
        log.error("Policy save cause=%s",type(exc).__name__)
        return failure("Сохранение не подтверждено. Обновите страницу.",503)


async def apply_one(pool,sid,rev,domains,actor):
    from stores import node_orchestrator
    async with gate:
        try:
            async with asyncio.timeout(75):
                result=await node_orchestrator.make_lifeline(sid,actor=actor,intended=domains)
            code="ok" if result.get("ok") else "failed"
        except Exception as exc:
            code="failed"
            log.error("Whitelist node=%s cause=%s",sid,type(exc).__name__)
        async with asyncio.timeout(5),pool.acquire() as c,c.transaction():
            await c.execute("""UPDATE lifeline_rollouts SET status=$2,updated_at=now()
                WHERE server_id=$1 AND revision=$3""",sid,code,rev)
            await subscriptions.audit(c,actor,"lifeline.apply",f"server={sid}",dict(revision=rev,result=code))


async def rollout(pool,ids,rev,domains,actor):
    results=await asyncio.gather(*(apply_one(pool,i,rev,domains,actor) for i in ids),return_exceptions=True)
    for sid,result in zip(ids,results):
        if isinstance(result,BaseException):
            log.error("Whitelist report node=%d cause=%s",sid,type(result).__name__)


@router.post("/apply")
async def apply(request:Request,data:dict):
    if not _is_authed(request):
        return _need_login_json()
    pool=request.app.state.db
    actor=audit_log.admin_who(request)
    async with asyncio.timeout(5),pool.acquire() as c,c.transaction():
        rev,domains=await c.fetchrow("SELECT policy_revision,lifeline_domains FROM billing_settings WHERE id=1 FOR UPDATE")
        ids=[r[0] for r in await c.fetch("""SELECT e.server_id FROM lifeline_endpoints e JOIN servers x
            ON x.id=e.server_id WHERE x.is_active AND e.inbound_id IS NOT NULL AND e.error IS DISTINCT FROM 'missing'
            ORDER BY e.server_id""")]
        if not ids or data.get("revision")!=rev or data.get("ids")!=ids or data.get("confirm") is not True:
            return failure("Проверьте список нод и подтвердите применение.",409)
        if await c.fetchval("""SELECT EXISTS(SELECT FROM lifeline_rollouts WHERE status='pending'
              AND updated_at>now()-interval '30 minutes')"""):
            return failure("Обновление уже выполняется.",409)
        await c.execute("""INSERT INTO lifeline_rollouts(server_id,revision,status)
            SELECT unnest($1::int[]),$2,'pending' ON CONFLICT(server_id) DO UPDATE SET
            revision=excluded.revision,status='pending',updated_at=now()""",ids,rev)
        await subscriptions.audit(c,actor,"lifeline.start","nodes",dict(revision=rev,nodes=ids))
    task=asyncio.create_task(rollout(pool,ids,rev,domains,actor))
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return {"status":"ok","queued":len(ids)}


@router.post("/refresh")
async def refresh(request:Request):
    if not _is_authed(request):
        return _need_login_json()
    async with asyncio.timeout(5),request.app.state.db.acquire() as c,c.transaction():
        await c.execute("UPDATE geo_heartbeat SET next_sync=now() WHERE id=1")
        await c.execute("UPDATE lifeline_endpoints SET next_check=now()")
        await subscriptions.audit(c,audit_log.admin_who(request),"subscription.refresh","nodes",{})
    return {"status":"ok"}
