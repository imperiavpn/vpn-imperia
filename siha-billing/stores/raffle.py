"""Draw lifecycle and accounting. Caller owns the transaction."""
from datetime import datetime, UTC
from decimal import Decimal
import hashlib
from stores.subscriptions import audit, encode, unpack
from stores.pricing import Invalid


async def stop(c, draw, at, actor, sort=None):
    if draw["stopped_at"]:
        return
    sort = sort or draw["sort_by"]
    if sort not in ("phone", "user_id"):
        raise Invalid("Выберите порядок финализации.")
    # Freeze eligibility as well as numbers. Already issued numbers are never re-used.
    await c.execute("""
        UPDATE raffle_tickets t SET void_at=clock_timestamp()
        FROM raffle_draw_entries e JOIN users u ON e.user_id=u.user_id
        LEFT JOIN raffle_profiles p ON p.user_id=e.user_id
        WHERE t.order_id=e.order_id AND t.draw_id=$1 AND t.void_at IS NULL
          AND (p.blocked OR u.is_chargeback_banned OR u.is_deleted OR EXISTS(
             SELECT 1 FROM raffle_phone_blacklist b WHERE b.active AND b.phone IN (p.phone,e.phone)))
    """,draw["id"])
    if draw["mode"] == "grouped":
        await c.execute("""
            WITH numbered AS (
              SELECT t.id,row_number() OVER (ORDER BY CASE WHEN $2='phone' THEN
                     max_phone END NULLS LAST,e.user_id,t.id) AS n
              FROM raffle_tickets t JOIN (
                SELECT order_id,user_id,first_value(phone) OVER (PARTITION BY user_id ORDER BY created_at DESC,order_id) max_phone
                FROM raffle_draw_entries WHERE draw_id=$1
              ) e USING(order_id)
              WHERE t.draw_id=$1 AND t.void_at IS NULL
            )
            UPDATE raffle_tickets t SET number=n.n FROM numbered n WHERE t.id=n.id
        """,draw["id"],sort)
    await c.execute("""
        UPDATE raffle_draws SET stopped_at=$2,finalized_at=clock_timestamp(),sort_by=$3
        WHERE id=$1 AND stopped_at IS NULL
    """,draw["id"],at,sort)
    await audit(c,actor,"raffle.stop",str(draw["id"]),dict(end=at,sort=sort))


async def current(c):
    draw=await c.fetchrow("SELECT * FROM raffle_draws WHERE stopped_at IS NULL FOR UPDATE")
    if draw and draw["scheduled_end_at"] and await c.fetchval(
            "SELECT clock_timestamp() >= $1::timestamptz",draw["scheduled_end_at"]):
        await stop(c,draw,draw["scheduled_end_at"],"billing:timer")
        return None
    return draw


async def lifecycle(c, actor, action, data):
    draw=await current(c)
    did=data.get("draw_id")
    end=data.get("scheduled_end_at")
    if end:
        end=datetime.fromisoformat(end)
        if end.utcoffset() is None or end <= datetime.now(UTC):
            raise Invalid("Укажите будущее время с часовым поясом.")
    else:
        end=None
    sort=data.get("sort_by")
    if sort and sort not in ("phone","user_id"):
        raise Invalid("Проверьте сортировку.")
    if action=="start":
        cfg=await c.fetchrow("SELECT * FROM billing_settings WHERE id=1 FOR SHARE")
        if not cfg["raffle_enabled"] or draw:
            raise Invalid("Включите розыгрыши и завершите предыдущий тираж.")
        name=data.get("name")
        if name is None:
            name=""
        if not isinstance(name,str) or len(name.strip())>120 or data.get("mode") not in ("instant","grouped"):
            raise Invalid("Выберите режим тиража и проверьте название (до 120 символов).")
        period=data.get("show_history_period",False)
        if type(period) is not bool:
            raise Invalid("Укажите видимость периода в истории.")
        did=await c.fetchval("""
            INSERT INTO raffle_draws(name,mode,started_at,scheduled_end_at,sort_by,numbers_visible,step,show_history_period)
            VALUES($1,$2,clock_timestamp(),$3,$4,$2='instant',$5,$6) RETURNING id
        """,name.strip(),data["mode"],end,sort or "user_id",cfg["ticket_step"] if cfg["accumulate_tickets"] else None,period)
    elif action=="history_period":
        period=data.get("show_history_period")
        if type(period) is not bool or not await c.fetchval("""
            UPDATE raffle_draws SET show_history_period=$2 WHERE id=$1 RETURNING id
        """,did,period):
            raise Invalid("Проверьте тираж и видимость периода.")
    elif action in ("stop","schedule","preview","catchup"):
        if not draw or draw["id"]!=did:
            if action=="stop" and await c.fetchval("SELECT stopped_at FROM raffle_draws WHERE id=$1",did):
                return {"draw_id":did}
            raise Invalid("Тираж уже завершён или изменился. Обновите список.")
        if action=="stop":
            await stop(c,draw,await c.fetchval("SELECT clock_timestamp()"),actor,sort)
            return {"draw_id":did}
        if action=="schedule":
            await c.execute("UPDATE raffle_draws SET scheduled_end_at=$2,sort_by=coalesce($3,sort_by) WHERE id=$1",
                            did,end,sort)
        else:
            return await allocate(c,draw,actor,preview=action=="preview",expected=data.get("digest"))
    elif action in ("visible","notify"):
        row=await c.fetchrow("SELECT * FROM raffle_draws WHERE id=$1 AND finalized_at IS NOT NULL FOR UPDATE",did)
        if not row or row["mode"]!="grouped":
            raise Invalid("Сначала завершите тираж с отложенной нумерацией.")
        if action=="visible":
            if type(data.get("visible")) is not bool:
                raise Invalid("Нужно указать видимость.")
            await c.execute("UPDATE raffle_draws SET numbers_visible=$2 WHERE id=$1",did,data["visible"])
        else:
            if data.get("confirmed") is not True:
                raise Invalid("Подтвердите отправку номеров.")
            if not await c.fetchval("""SELECT delivery_enabled AND updated_at>now()-interval '15 seconds'
                                       FROM billing_heartbeat WHERE id=1"""):
                raise Invalid("Рассылка отключена или нет сигнала от службы биллинга.")
            result=await c.execute("""
                INSERT INTO billing_outbox(draw_id,user_id)
                SELECT DISTINCT t.draw_id,e.user_id FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
                WHERE t.draw_id=$1 AND t.void_at IS NULL AND t.number IS NOT NULL ON CONFLICT DO NOTHING
            """,did)
            await audit(c,actor,"raffle.notify",str(did),dict(queued=result))
            return {"queued":int(result.split()[-1])}
    else:
        raise Invalid("Неизвестная операция тиража.")
    details={"end":end,"sort":sort,"visible":data.get("visible")}
    if action in ("start","history_period"):
        details["show_history_period"]=period
    await audit(c,actor,"raffle."+action,str(did),details)
    return {"draw_id":did}


def ticket_award(base, prices, total, external, *, tier_step, draw_step, balance):
    """Return guaranteed tickets, earned steps and the unspent balance in rubles."""
    if external <= 0:
        return 0, 0, balance
    if draw_step is not None:
        # Accumulation uses only external payments. Never add a tier bonus twice.
        available = balance + external
        earned = max(0, int(available // draw_step))
        return base, earned, available - earned * draw_step
    first = Decimal(str(prices[min(prices, key=int)]))
    bonus = int(max(Decimal(0), total - first) // tier_step) if tier_step else 0
    return base + bonus, 0, balance


async def ticket_context(c, uid):
    """Read-only preview. Scheduled expiry must not wait for the worker."""
    return await c.fetchrow("""
        SELECT s.ticket_step AS tier_step,d.step AS draw_step,
          coalesce(b.amount,0) balance,
          (coalesce(p.blocked,false) OR coalesce(u.is_chargeback_banned,false) OR
           coalesce(u.is_deleted,false) OR EXISTS(SELECT FROM raffle_phone_blacklist x
             WHERE x.active AND x.phone=p.phone)) restricted
        FROM raffle_draws d CROSS JOIN billing_settings s
        LEFT JOIN users u ON u.user_id=$1::bigint
        LEFT JOIN raffle_profiles p ON p.user_id=u.user_id
        LEFT JOIN raffle_balances b ON b.user_id=u.user_id
        WHERE s.id=1 AND s.raffle_enabled AND d.stopped_at IS NULL
          AND (d.scheduled_end_at IS NULL OR d.scheduled_end_at>now())
    """,uid,timeout=3)


def preview_tickets(context, base, prices, total, referral=Decimal(0)):
    if context is None:
        return None
    if context["restricted"]:
        return 0
    fixed, extra, _ = ticket_award(base, prices, total, total-referral,
        tier_step=context["tier_step"], draw_step=context["draw_step"], balance=context["balance"])
    return fixed + extra


def catalog_tickets(plans, context):
    if context is None:
        return {}
    return {p["id"]:{tier:preview_tickets(context, p["base_tickets"], p["price_tiers"], Decimal(str(price)))
                     for tier,price in p["price_tiers"].items()} for p in plans}


# One indexed window for payment and catch-up. Only the balance at the start
# of the batch comes from the DB. Subsequent orders use the preceding result.
CANDIDATES = """
 SELECT o.id,o.user_id,o.paid_at,p.phone,coalesce(b.amount,0) balance,
        o.total,o.external,o.terms->'prices' prices,(o.terms->>'tickets')::bigint base,
        (o.policy->>'ticket_step')::numeric tier_step
 FROM orders o JOIN users u ON u.user_id=o.user_id
 LEFT JOIN raffle_profiles p ON p.user_id=o.user_id
 LEFT JOIN raffle_balances b ON b.user_id=o.user_id
 WHERE o.status='confirmed' AND o.external>0 AND o.operation IN ('grant','renew')
 AND ((o.id=$1 AND o.paid_at >= $3) OR
      ($1::uuid IS NULL AND o.paid_at > $2::timestamptz AND o.paid_at < $3))
 AND NOT u.is_deleted AND NOT u.is_chargeback_banned AND NOT coalesce(p.blocked,false)
 AND NOT EXISTS(SELECT 1 FROM raffle_phone_blacklist x WHERE x.active AND x.phone=p.phone)
 AND NOT EXISTS(SELECT 1 FROM raffle_draw_entries e WHERE e.order_id=o.id)
 ORDER BY o.paid_at,o.id
"""


async def allocate(c,draw,actor,order=None,*,preview=False,expected=None):
    did,step=draw["id"],draw["step"]
    cfg=await c.fetchrow("SELECT raffle_enabled,ticket_step FROM billing_settings WHERE id=1 FOR SHARE")
    if not cfg["raffle_enabled"]:
        if order:
            return
        raise Invalid("Розыгрыши выключены.")
    previous=None if order else await c.fetchval(
        "SELECT stopped_at FROM raffle_draws WHERE id<$1 ORDER BY id DESC LIMIT 1",did)
    rows=await c.fetch(CANDIDATES,order,previous,draw["started_at"])
    batch=[]
    cursor=draw["next_no"]
    balances={}
    for row in rows:
        uid=row["user_id"]
        base,extra,after=ticket_award(row["base"],unpack(row["prices"]),row["total"],row["external"],
            tier_step=row["tier_step"] if row["tier_step"] is not None else cfg["ticket_step"],
            draw_step=step,balance=balances.get(uid,row["balance"]))
        if step is None and not base:
            continue
        batch.append(dict(id=row["id"],user_id=uid,phone=row["phone"],paid_at=row["paid_at"],
                          first=cursor,base=base,extra=extra,credit=row["external"] if step else 0,
                          balance_after=after))
        balances[uid]=after
        cursor+=base+extra
    if order and not batch:
        return
    raw=encode(batch)
    digest=hashlib.sha256((str(did)+raw).encode()).hexdigest()
    stats=dict(tickets=cursor-draw["next_no"],orders=len(batch),users=len(balances),digest=digest)
    if preview:
        return stats
    if not order and (not expected or expected!=digest):
        raise Invalid("Состав изменился. Повторите предварительный расчёт.")
    if not batch:
        return stats
    # Wall clock, even when the transaction started before the deadline and waited for the lock.
    valid=await c.fetchval("""
        UPDATE raffle_draws SET next_no=$2 WHERE id=$1 AND stopped_at IS NULL
        AND (scheduled_end_at IS NULL OR (now()<scheduled_end_at AND clock_timestamp()<scheduled_end_at))
        RETURNING id
    """,did,cursor)
    if not valid:
        if order:
            return
        raise Invalid("Срок тиража истёк.")
    await c.execute("""
        WITH x AS (SELECT * FROM jsonb_to_recordset($1::jsonb) AS a(id uuid,user_id bigint,
          phone text,credit numeric,base bigint,extra bigint,first bigint,balance_after numeric)),
        entries AS (
          INSERT INTO raffle_draw_entries(order_id,draw_id,user_id,phone,source,credit)
          SELECT id,$2,user_id,phone,$3,credit FROM x RETURNING order_id
        ), history AS (
          INSERT INTO raffle_phone_history(phone,user_id,source,draw_id)
          SELECT phone,user_id,'entry',$2 FROM x WHERE phone IS NOT NULL
        ), journal AS (
          INSERT INTO raffle_ledger(order_id,kind,delta,balance_after)
          SELECT x.id,'award',credit-extra*coalesce($4::numeric,0),balance_after FROM x JOIN entries ON x.id=entries.order_id
        )
        INSERT INTO raffle_tickets(order_id,draw_id,kind,ordinal,number)
        SELECT x.id,$2,CASE WHEN n<=base THEN 'base' ELSE 'step' END,n,
               CASE WHEN $5::boolean THEN first+n-1 END
        FROM x JOIN entries ON entries.order_id=x.id CROSS JOIN LATERAL generate_series(1,base+extra) n
    """,raw,did,"payment" if order else "catchup",step,draw["mode"]=="instant")
    if step:
        await c.execute("""
            INSERT INTO raffle_balances SELECT key::bigint,value::numeric FROM jsonb_each_text($1::jsonb)
            ON CONFLICT(user_id) DO UPDATE SET amount=excluded.amount
        """,encode(balances))
    if not order:
        await audit(c,actor,"raffle.catchup",str(did),stats)
    return stats


async def reverse(c,oid,status):
    entry=await c.fetchrow("SELECT * FROM raffle_draw_entries WHERE order_id=$1",oid)
    if not entry or entry["reversed_at"]:
        return
    await current(c)
    did,uid=entry["draw_id"],entry["user_id"]
    draw=await c.fetchrow("SELECT * FROM raffle_draws WHERE id=$1 FOR UPDATE",did)
    await c.execute("UPDATE raffle_draw_entries SET reversed_at=clock_timestamp() WHERE order_id=$1",oid)
    late=draw["stopped_at"] is not None
    step=draw["step"]
    voided=await c.fetch("""
        UPDATE raffle_tickets SET void_at=clock_timestamp(),void_order=$1
        WHERE order_id=$1 AND void_at IS NULL RETURNING kind
    """,oid)
    if step:
        balance=await c.fetchval("SELECT amount FROM raffle_balances WHERE user_id=$1 FOR UPDATE",uid)
        value=balance-entry["credit"]+step*sum(r["kind"]=="step" for r in voided)
        if value<0 and not late:
            removed=await c.fetch("""
                UPDATE raffle_tickets SET void_at=clock_timestamp(),void_order=$1 WHERE id IN (
                  SELECT t.id FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
                  WHERE e.user_id=$2 AND t.draw_id=$3 AND t.kind='step' AND t.void_at IS NULL
                  ORDER BY t.id DESC LIMIT $4)
                RETURNING id
            """,oid,uid,did,int((-value/step).to_integral_value(rounding='ROUND_CEILING')))
            value+=step*len(removed)
        await c.execute("UPDATE raffle_balances SET amount=$2 WHERE user_id=$1",uid,value)
        await c.execute("INSERT INTO raffle_ledger(order_id,kind,delta,balance_after) VALUES($1,'reverse',$2,$3)",
                        oid,value-balance,value)
    phone=entry["phone"] or await c.fetchval("SELECT phone FROM raffle_profiles WHERE user_id=$1",uid)
    await c.execute("""
        INSERT INTO raffle_alerts(user_id,order_id,draw_id,phone,urgent,event,reason)
        VALUES($1,$2,$3,$4,$5,$6,$7)
    """,uid,oid,did,phone,late,status,
        "После остановки тиража. Проверьте выигрыш и выдачу приза." if late else "Возврат оплаты участника тиража.")
