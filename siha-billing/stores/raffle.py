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


def ticket_numbers(raw):
    if not isinstance(raw,list) or any(not isinstance(n,str) or not n.isascii() or not n.isdigit()
                                      or not 1<=len(n)<=19 or not 0<int(n)<2**63 for n in raw):
        raise Invalid("Введите положительные целые номера билетов.")
    return list(map(int,raw))


async def winner_owners(c, draws):
    """One indexed lookup batch for the whole administration page or an unsaved draft."""
    pairs=[(did,n) for did,nums in draws for n in nums]
    if not pairs:
        return []
    ids,numbers=zip(*pairs)
    return await c.fetch("""
        SELECT w.did AS draw_id,w.num::text AS number,t.void_at IS NOT NULL AS voided,
            u.user_id::text AS user_id,u.primary_identity,u.email,u.google_email,
            u.username,u.first_name,u.last_name,u.full_name,u.login,u.user_short,u.tg_id::text AS tg_id,
            u.is_deleted OR u.merged_into_user_id IS NOT NULL OR coalesce(ch.blocked,false) AS unavailable,
            n.state AS delivery
        FROM unnest($1::bigint[],$2::bigint[]) WITH ORDINALITY AS w(did,num,ord)
        LEFT JOIN raffle_tickets t ON t.draw_id=w.did AND t.number=w.num
        LEFT JOIN raffle_draw_entries e ON e.order_id=t.order_id
        LEFT JOIN users u ON u.user_id=e.user_id
        LEFT JOIN telegram_chats ch ON ch.tg_id=u.tg_id
        LEFT JOIN raffle_winner_state s ON s.ticket_id=t.id
        LEFT JOIN telegram_notices n ON n.id=s.notice_id
        ORDER BY w.ord""",ids,numbers,timeout=5)


async def queue_winners(c, actor, did, numbers):
    # Caller holds the draw lock. The ticket ledger deduplicates even when
    # a publication is corrected, reordered or a Telegram account is linked later.
    if not await c.fetchval("""SELECT delivery_enabled AND updated_at>clock_timestamp()-interval '15 seconds'
                               FROM billing_heartbeat WHERE id=1"""):
        raise Invalid("Рассылка отключена или нет сигнала от службы биллинга.")
    await c.execute("""
        INSERT INTO telegram_chats(tg_id)
        SELECT DISTINCT u.tg_id FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
        JOIN users u USING(user_id)
        WHERE t.draw_id=$1 AND t.number=ANY($2::bigint[]) AND t.void_at IS NULL
          AND u.tg_id>0 AND NOT u.is_deleted AND u.merged_into_user_id IS NULL
        ON CONFLICT DO NOTHING""",did,numbers)
    count=await c.fetchval("""
        WITH eligible AS MATERIALIZED (
          SELECT t.id,u.tg_id,n.id AS skipped FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
          JOIN users u USING(user_id) JOIN telegram_chats ch USING(tg_id)
          LEFT JOIN raffle_winner_state s ON s.ticket_id=t.id
          LEFT JOIN telegram_notices n ON n.id=s.notice_id
          WHERE t.draw_id=$1 AND t.number=ANY($2::bigint[]) AND t.void_at IS NULL
            AND u.tg_id>0 AND NOT ch.blocked AND NOT u.is_deleted AND u.merged_into_user_id IS NULL
            AND (s.notice_id IS NULL OR n.state='skipped')
        ), notices AS (
          INSERT INTO telegram_notices(tg_id,event,kind,body)
          SELECT tg_id,concat('winner:', $1::bigint, ':',min(id),':',coalesce(max(skipped),0)),'winner',''
          FROM eligible GROUP BY tg_id RETURNING tg_id,id
        ), marked AS (
          INSERT INTO raffle_winner_state AS s(ticket_id,notice_id)
          SELECT e.id,n.id FROM eligible e JOIN notices n USING(tg_id)
          ON CONFLICT(ticket_id) DO UPDATE SET notice_id=excluded.notice_id
        ) SELECT count(*) FROM notices""",did,numbers,timeout=5)
    await audit(c,actor,"raffle.notify_winners",str(did),dict(queued=count))
    return {"queued":count}


async def winner_action(c,actor,action,data):
    did=int(data["draw_id"])
    row=await c.fetchrow("""SELECT winning_numbers,winners_published_at,mode,numbers_visible
        FROM raffle_draws WHERE id=$1 AND stopped_at IS NOT NULL AND finalized_at IS NOT NULL
        FOR UPDATE""",did)
    if not row:
        raise Invalid("Сначала завершите тираж.")
    published=row["winners_published_at"] is not None
    numbers=row["winning_numbers"]
    if data.get("expected")!=list(map(str,numbers)) or data.get("published") is not published:
        raise Invalid("Результат изменился. Обновите список тиражей.")
    if action=="notify_winners":
        if not published or not numbers or data.get("confirmed") is not True:
            raise Invalid("Опубликуйте результат и подтвердите отправку победителям.")
        if row["mode"]=="grouped" and not row["numbers_visible"]:
            raise Invalid("Сначала покажите участникам номера билетов.")
        return await queue_winners(c,actor,did,numbers)
    if action=="save_winners":
        if published:
            raise Invalid("Перед изменением снимите результаты с публикации.")
        numbers=ticket_numbers(data.get("numbers"))
        if len(set(numbers))!=len(numbers):
            raise Invalid("Один и тот же билет указан дважды.")
    elif action=="publish_winners":
        if not numbers or published or data.get("confirmed") is not True:
            raise Invalid("Сохраните номера и подтвердите публикацию.")
        if row["mode"]=="grouped" and not row["numbers_visible"]:
            raise Invalid("Сначала покажите участникам номера билетов.")
    elif not published or data.get("confirmed") is not True:
        raise Invalid("Подтвердите снятие результатов с публикации.")
    if action!="hide_winners" and numbers:
        valid=set(r["number"] for r in await c.fetch("""SELECT number FROM raffle_tickets
            WHERE draw_id=$1 AND number=ANY($2::bigint[]) AND void_at IS NULL FOR SHARE""",did,numbers))
        missing=next((n for n in numbers if n not in valid),None)
        if missing is not None:
            raise Invalid(f"Билет №{missing} не выдавался в этом тираже или аннулирован.")
    await c.execute("""UPDATE raffle_draws SET winning_numbers=$2,
         winners_published_at=CASE WHEN $3 THEN clock_timestamp() END WHERE id=$1""",
         did,numbers,action=="publish_winners")
    await audit(c,actor,"raffle."+action,str(did),dict(numbers=numbers))
    return {"draw_id":did}


async def lifecycle(c, actor, action, data):
    if action in ("save_winners","publish_winners","hide_winners","notify_winners"):
        return await winner_action(c,actor,action,data)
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


DRAW_PAGE = 5
NUMBER_PAGE = 18
WINNER_PAGE = 8

# Participation and live visibility are separate. A draft result is never returned.
_LIVE = """(d.stopped_at IS NULL AND (d.scheduled_end_at IS NULL OR d.scheduled_end_at>now())
             AND (SELECT raffle_enabled FROM billing_settings WHERE id=1))"""


async def participant_draws(c, uid, page=0):
    """Fetch counts for this page only, without collecting the entire ticket history."""
    return await c.fetch(f"""
        WITH eligible AS (
            SELECT DISTINCT e.draw_id AS id FROM raffle_draw_entries e
            WHERE e.user_id=$1 AND EXISTS(SELECT FROM raffle_tickets t
                WHERE t.order_id=e.order_id AND t.void_at IS NULL)
            UNION SELECT d.id FROM raffle_draws d WHERE {_LIVE}
        ), page AS (
            SELECT d.id,{_LIVE} AS active,d.started_at,count(*) OVER() AS total
            FROM eligible JOIN raffle_draws d USING(id)
            ORDER BY d.started_at DESC,d.id DESC LIMIT $2 OFFSET $3
        )
        SELECT page.*,(SELECT count(*) FROM raffle_draw_entries e JOIN raffle_tickets t USING(order_id)
            WHERE e.user_id=$1 AND e.draw_id=page.id AND t.void_at IS NULL) AS tickets
        FROM page ORDER BY started_at DESC,id DESC""",uid,DRAW_PAGE,page*DRAW_PAGE,timeout=4)


async def participant_draw(c, uid, did, page, winners):
    row=await c.fetchrow(f"""
        WITH mine AS MATERIALIZED (
            SELECT t.number FROM raffle_draw_entries e JOIN raffle_tickets t USING(order_id)
            WHERE e.draw_id=$2 AND e.user_id=$1 AND t.void_at IS NULL
        ), selected AS (
            SELECT d.id,{_LIVE} AS active,d.finalized_at,
                   (d.mode='instant' OR (d.finalized_at IS NOT NULL AND d.numbers_visible)) AS visible,
                   CASE WHEN d.finalized_at IS NOT NULL AND d.winners_published_at IS NOT NULL
                            AND (d.mode='instant' OR d.numbers_visible)
                        THEN d.winning_numbers ELSE '{{}}'::bigint[] END AS results
            FROM raffle_draws d WHERE d.id=$2
        )
        SELECT id,active,finalized_at,visible,(SELECT count(*) FROM mine) AS tickets,
            CASE WHEN visible THEN ARRAY(SELECT number FROM mine WHERE number IS NOT NULL
                ORDER BY number LIMIT $3 OFFSET $4) END AS numbers,
            cardinality(results) AS winners,results[$5:$6] AS winning_numbers,
            ARRAY(SELECT number FROM mine WHERE number=ANY(results)) AS matches
        FROM selected WHERE active OR EXISTS(SELECT FROM mine)
    """,uid,did,NUMBER_PAGE,page*NUMBER_PAGE,winners*WINNER_PAGE+1,(winners+1)*WINNER_PAGE,timeout=4)
    if not row:
        raise Invalid("Тираж недоступен. Обновите список.")
    return row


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
