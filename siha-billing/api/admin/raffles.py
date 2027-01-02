"""Owner-only draw administration. All mutations and their audit records commit together."""
import asyncio
import logging
import re
from typing import Literal
from decimal import Decimal
import asyncpg
from fastapi import APIRouter,Request,Response,Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from api.admin._common import _is_authed, _need_login_json, audit_log
from stores import raffle, raffle_fraud, raffle_export
from stores.pricing import Invalid
from stores.subscriptions import audit

router=APIRouter(prefix="/admin/api/raffles")
log=logging.getLogger(__name__)
exports=asyncio.Semaphore(2)


class Policy(BaseModel):
    model_config=ConfigDict(extra="forbid")
    version: int=Field(gt=0)
    raffle_enabled: StrictBool
    accumulate_tickets: StrictBool
    partner_percent: Decimal=Field(ge=0,le=100,decimal_places=2)
    blacklist_action: Literal["block_raffle","block_raffle_and_reject_phone","flag_for_ban"]


async def settings(c,actor,data):
    policy=Policy.model_validate(data)
    updated=await c.fetchval("""
        UPDATE billing_settings SET raffle_enabled=$2,accumulate_tickets=$3,partner_percent=$4,
          blacklist_action=$5,version=version+1,updated_at=clock_timestamp() WHERE id=1 AND version=$1 RETURNING version
    """,policy.version,policy.raffle_enabled,policy.accumulate_tickets,policy.partner_percent,policy.blacklist_action)
    if not updated:
        raise Invalid("Настройки изменились. Обновите страницу.")
    await audit(c,actor,"raffle.settings","billing_settings",policy.model_dump(mode="json"))


async def summary(c):
    return dict(await c.fetchrow("""
        SELECT (SELECT count(*) FROM raffle_alerts WHERE resolved_at IS NULL) alerts,
               (SELECT count(*) FROM raffle_alerts WHERE resolved_at IS NULL AND urgent) urgent,
               h.updated_at,h.delivery_enabled,h.providers_enabled,
               coalesce(h.updated_at>clock_timestamp()-interval '15 seconds',false) healthy
        FROM (VALUES(1)) k(id) LEFT JOIN billing_heartbeat h USING(id)
    """))


async def draws(c,offset,limit):
    config=await c.fetchrow("""SELECT version,raffle_enabled,accumulate_tickets,partner_percent,
                                    ticket_step,blacklist_action FROM billing_settings WHERE id=1""")
    rows=await c.fetch("""
        WITH page AS (SELECT * FROM raffle_draws ORDER BY id DESC LIMIT $1 OFFSET $2),
        counts AS (
          SELECT t.draw_id,count(*) FILTER(WHERE void_at IS NULL) tickets,count(*) FILTER(WHERE void_at IS NOT NULL) voids,
            count(DISTINCT user_id) FILTER(WHERE void_at IS NULL) participants
          FROM page p JOIN raffle_tickets t ON p.id=t.draw_id JOIN raffle_draw_entries e ON e.order_id=t.order_id
          GROUP BY t.draw_id
        ), messages AS (
          SELECT draw_id,count(*) sent_total,count(*) FILTER(WHERE state='sent') sent,
            count(*) FILTER(WHERE state IN ('uncertain','skipped')) failures
          FROM billing_outbox b JOIN page p ON p.id=b.draw_id GROUP BY draw_id
        )
        SELECT p.*,coalesce(tickets,0) tickets,coalesce(voids,0) voids,coalesce(participants,0) participants,
               sent_total,sent,failures
        FROM page p LEFT JOIN counts c ON c.draw_id=p.id LEFT JOIN messages m ON m.draw_id=p.id ORDER BY p.id DESC
    """,limit,offset)
    telegram=await c.fetchrow("SELECT days,draws,reminders FROM telegram_preferences WHERE id=1")
    owners={r["id"]:[] for r in rows}
    for owner in await raffle.winner_owners(c,[(r["id"],r["winning_numbers"]) for r in rows]):
        owners[owner["draw_id"]].append(dict(owner))
    return dict(telegram=dict(telegram),settings=dict(config),items=[
        dict(r,winning_numbers=list(map(str,r["winning_numbers"])),owners=owners[r["id"]]) for r in rows],
        total=await c.fetchval("SELECT count(*) FROM raffle_draws"))


@router.get("")
async def list_data(request:Request,kind:str="draws",q:str="",page:int=Query(1,ge=1,le=1000000),
                    draw_id:int=0):
    if not _is_authed(request):
        return _need_login_json()
    limit=20
    offset=(page-1)*limit
    async with asyncio.timeout(12),request.app.state.db.acquire(timeout=4) as c:
        data=await summary(c)
        if kind=="draws":
            data.update(await draws(c,offset,limit))
        elif kind in ("alerts","blacklist"):
            data.update(await raffle_fraud.records(c,kind,q,offset,limit))
        elif kind in ("tickets","messages"):
            sql=("""
                SELECT t.id,t.number,t.kind,t.order_id,e.user_id,e.phone,t.void_at,count(*) OVER() total
                FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
                WHERE t.draw_id=$1 ORDER BY t.number,t.id LIMIT $2 OFFSET $3
            """ if kind=="tickets" else """
                SELECT user_id,state,error_code,updated_at,count(*) OVER() total FROM billing_outbox
                WHERE draw_id=$1 ORDER BY id DESC LIMIT $2 OFFSET $3
            """)
            items=await c.fetch(sql,draw_id,limit,offset)
            data.update(items=[dict(i) for i in items],total=items[0]["total"] if items else 0)
        elif kind!="summary":
            return JSONResponse({"msg":"Неизвестный список."},400)
    return dict(status="ok",page=page,limit=limit,**data)


@router.post("/{action}")
async def change(request:Request,action:str,data:dict):
    if not _is_authed(request):
        return _need_login_json()
    actor=audit_log.admin_who(request)
    try:
        async with asyncio.timeout(50),request.app.state.db.acquire(timeout=4) as c,c.transaction():
            await c.execute("SET LOCAL lock_timeout='4s'; SET LOCAL statement_timeout='42s'")
            result={}
            if action=="winner_preview":
                did=int(data["draw_id"])
                numbers=raffle.ticket_numbers(data["numbers"])
                if not await c.fetchval("""SELECT 1 FROM raffle_draws WHERE id=$1
                        AND stopped_at IS NOT NULL AND finalized_at IS NOT NULL""",did):
                    raise Invalid("Сначала завершите тираж.")
                result={"owners":[dict(r) for r in await raffle.winner_owners(c,[(did,numbers)])]}
            elif action=="settings":
                await settings(c,actor,data)
            elif action=="telegram":
                days=data["days"]
                if (type(days)!=list or len(days)>8 or any(type(d)!=int or not 0<=d<=90 for d in days)
                        or type(data["draws"])!=bool or type(data["reminders"])!=bool
                        or (data["reminders"] and not days)):
                    raise Invalid("Укажите до 8 интервалов от 0 до 90 дней.")
                days=sorted(set(days),reverse=True)
                await c.execute("UPDATE telegram_preferences SET days=$1,draws=$2,reminders=$3 WHERE id=1",
                                days,data["draws"],data["reminders"])
                await audit(c,actor,"telegram.preferences","telegram",dict(days=days,draws=data["draws"],reminders=data["reminders"]))
            elif action=="media":
                file=str(data.get("file_id","")).strip()
                kind=data.get("kind","animation")
                if kind not in ("animation","video") or file and not re.fullmatch(r"[a-zA-Z0-9_-]{10,512}",file):
                    raise Invalid("Проверьте file_id видео или анимации этого бота.")
                did=await c.fetchval("""UPDATE raffle_draws SET bot_file_id=$2,bot_media_kind=$3 WHERE id=$1
                    AND ($2::text IS NULL OR (stopped_at IS NULL AND (scheduled_end_at IS NULL OR scheduled_end_at>now())))
                    RETURNING id""",int(data["draw_id"]),file or None,kind)
                if not did:
                    raise Invalid("Выберите действующий тираж.")
                await audit(c,actor,"telegram.draw_media",str(did),dict(custom=bool(file),kind=kind))
            elif action in ("blacklist","remove","ban","both","suspend","restore","resolve"):
                await raffle_fraud.review(c,actor,action,data)
            else:
                result=await raffle.lifecycle(c,actor,action,data)
        return {"status":"ok","result":result}
    except Invalid as exc:
        return JSONResponse({"msg":str(exc)},409)
    except (ValueError,TypeError,KeyError,ValidationError,asyncpg.DataError,asyncpg.IntegrityConstraintViolationError):
        return JSONResponse({"msg":"Проверьте поля и текущее состояние тиража."},422)
    except Exception as exc:
        log.error("raffle event=%s failed=%s",action,type(exc).__name__)
        return JSONResponse({"msg":"Операция не выполнена. Проверьте журнал."},503)


@router.get("/{draw_id}/export")
async def export(request:Request,draw_id:int,fmt:Literal["csv","xlsx"]="csv",header:bool=False):
    if not _is_authed(request):
        return _need_login_json()
    try:
        async with asyncio.timeout(60),exports:
            async with request.app.state.db.acquire(timeout=5) as c:
                if not await c.fetchval("""SELECT 1 FROM raffle_draws WHERE id=$1
                        AND (mode='instant' OR finalized_at IS NOT NULL)""",draw_id):
                    raise Invalid("Дождитесь финализации номеров.")
                rows=await c.fetch("""
                    SELECT t.number,e.user_id,e.phone,t.void_at
                    FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
                    WHERE t.draw_id=$1 AND t.number IS NOT NULL ORDER BY t.number
                """,draw_id)
            content=await asyncio.to_thread(raffle_export.build,rows,header,fmt)
            await audit(request.app.state.db,audit_log.admin_who(request),"raffle.export",str(draw_id),
                        {"rows":len(rows),"header":header,"format":fmt})
            mime="text/csv" if fmt=="csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            return Response(content,media_type=mime,headers={"Cache-Control":"no-store",
                            "Content-Disposition":f'attachment; filename="tickets-{draw_id}.{fmt}"'})
    except Invalid as exc:
        return JSONResponse({"msg":str(exc)},409)
