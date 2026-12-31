"""Dedicated ARQ cron. Only retry an explicit Telegram refusal, never an ambiguous send."""
import asyncio
import logging
import os
from datetime import timezone

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from arq import cron
from core import arq_client, config, db, runtime_services
from stores import bot_phrases

log=logging.getLogger(__name__)
BATCH=12


async def prepare(pool):
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='5s'")
        if not await c.fetchval("SELECT pg_try_advisory_xact_lock(630063)"):
            return
        await c.execute("""UPDATE telegram_notices SET state='uncertain',error='expired_lease'
             WHERE state='sending' AND due<now()-interval '2 minutes'""")
        await c.execute("""WITH candidates AS (
           SELECT t.tg_id,s.id,s.paid_until,d,
            concat('expiry:',s.id,':',extract(epoch from s.paid_until),':',d) AS key
           FROM telegram_preferences p CROSS JOIN LATERAL unnest(p.days) AS days(d)
           JOIN subscriptions s ON s.slot_mode AND s.paid_until<=now()+make_interval(days=>d)
              AND s.paid_until>now()+make_interval(days=>d)-interval '60 minutes'
           JOIN users u ON u.user_id=s.user_id JOIN telegram_chats t ON t.tg_id=u.tg_id
           WHERE p.reminders AND NOT t.blocked AND NOT u.is_deleted AND NOT u.is_frozen
             AND NOT u.subscription_stopped AND NOT u.is_chargeback_banned)
          INSERT INTO telegram_notices(tg_id,event,kind,sid,expected_end,body)
          SELECT tg_id,key,'expiry',id,paid_until,
           CASE WHEN d=0 THEN 'Срок подписки закончился.' ELSE
           'Подписка скоро закончится. До окончания '||d||' дн.' END || ' Проверьте подписку в кабинете.'
          FROM candidates v WHERE NOT EXISTS(SELECT FROM telegram_notices n WHERE n.tg_id=v.tg_id AND n.event=v.key)
          LIMIT 500 ON CONFLICT DO NOTHING""")
        event=await c.fetchrow("SELECT * FROM telegram_campaigns WHERE NOT done ORDER BY created_at LIMIT 1 FOR UPDATE")
        if event:
            await c.execute("""WITH page AS (
                SELECT t.tg_id FROM telegram_chats t JOIN users u USING(tg_id)
                WHERE t.tg_id>$1 AND t.first_seen<=$2 AND NOT t.blocked AND NOT u.is_deleted
                  AND (SELECT draws FROM telegram_preferences WHERE id=1) ORDER BY t.tg_id LIMIT 500),
              enqueued AS (INSERT INTO telegram_notices(tg_id,event,kind,body)
                SELECT tg_id,$3,'draw',$4 FROM page ON CONFLICT DO NOTHING)
              UPDATE telegram_campaigns SET cursor_id=coalesce((SELECT max(tg_id) FROM page),cursor_id),
                done=(SELECT count(*)<500 FROM page) WHERE event=$3""",
                event["cursor_id"],event["created_at"],event["event"],event["body"])


async def deliver(pool,send):
    rows=await pool.fetch("""WITH ready AS (
       SELECT DISTINCT ON(tg_id) tg_id,id FROM (
         SELECT tg_id,due,id FROM telegram_notices WHERE state='pending' AND due<=now()
         ORDER BY due,id LIMIT 240) due_page ORDER BY tg_id,due,id), batch AS (
       SELECT n.id FROM telegram_notices n JOIN ready USING(id)
       WHERE n.state='pending' ORDER BY n.due,n.id LIMIT $1 FOR UPDATE OF n SKIP LOCKED),
      leased AS (UPDATE telegram_notices SET state='sending',attempts=attempts+1,due=now()
       WHERE id IN (SELECT id FROM batch) RETURNING *)
      SELECT l.*,o.provider AS order_provider,o.operation AS order_operation, NOT t.blocked AND NOT u.is_deleted AND u.merged_into_user_id IS NULL
        AND (l.order_id IS NULL OR o.status='confirmed')
        AND (l.kind<>'draw' OR p.draws)
        AND (l.kind<>'expiry' OR (p.reminders AND s.paid_until=l.expected_end AND s.user_id=u.user_id
         AND NOT u.is_frozen AND NOT u.is_chargeback_banned AND NOT u.subscription_stopped
         AND split_part(l.event,':',4)::int=ANY(p.days)
         AND l.expected_end>now()+make_interval(days=>split_part(l.event,':',4)::int)-interval '60 minutes')) AS eligible,
       (SELECT count(*) FROM raffle_tickets b WHERE b.order_id=l.order_id AND b.void_at IS NULL) tickets
      FROM leased l JOIN telegram_chats t USING(tg_id) LEFT JOIN users u USING(tg_id)
      LEFT JOIN orders o ON o.id=l.order_id LEFT JOIN subscriptions s ON s.id=l.sid
      CROSS JOIN telegram_preferences p""",BATCH,timeout=5)
    limit=asyncio.Semaphore(4)

    async def one(row):
        state,error,delay="skipped",None,0
        if row["eligible"]:
            message=row["body"]
            if row["kind"]=="paid" and row["order_provider"]=="test":
                action={"grant":"Подписка оформлена","renew":"Подписка продлена",
                        "upgrade":"Лимит устройств увеличен","trial":"Пробный доступ подключён"}
                message=action[row["order_operation"]]+". Тестовая оплата без списания денег."
            if row["kind"]=="paid" and row["tickets"]:
                message+=f" Билетов начислено: {row['tickets']}."
            try:
                async with limit,asyncio.timeout(10):
                    sent=await send(row["tg_id"],message)
                state="sent"
            except TelegramForbiddenError:
                state,error="blocked","403"
            except TelegramRetryAfter as exc:
                delay=max(1,int(exc.retry_after))
                state,error=("pending" if row["attempts"]<5 else "failed"),"429"
            except Exception as exc:
                state,error="uncertain",type(exc).__name__
        async with pool.acquire(timeout=3) as c,c.transaction():
            if state=="sent":
                await bot_phrases.note_message(c,row["tg_id"],getattr(sent,"message_id",None))
            if state=="blocked":
                await c.execute("UPDATE telegram_chats SET blocked=true WHERE tg_id=$1",row["tg_id"])
            await c.execute("""UPDATE telegram_notices SET state=$2,error=$3,due=now()+make_interval(secs=>$4)
                 WHERE id=$1 AND state='sending'""",row["id"],state,error,delay)
        if error:
            log.warning("Telegram notice id=%d outcome=%s error=%s",row["id"],state,error)
        return state

    results=await asyncio.gather(*(one(r) for r in rows),return_exceptions=True)
    report={}
    for row,status in zip(rows,results):
        if isinstance(status,BaseException):
            log.error("Telegram outbox id=%d failure=%s",row["id"],type(status).__name__)
            status="error"
        report[row["id"]]=status
    return report


async def rates(ctx):
    from stores import star_rates
    return await star_rates.refresh(ctx["pool"])


async def schedule(ctx):
    await prepare(ctx["pool"])


async def dispatch(ctx):
    from bot.tg_session import make_bot
    token = config.BOT_TOKEN
    bot = ctx.get("bot")
    if bot and bot.token != token:
        await bot.session.close()
        ctx["bot"] = bot = None
    if not token:
        return {}
    if not bot:
        ctx["bot"] = bot = await make_bot(token)
    return await deliver(ctx["pool"], bot.send_message)


async def start(ctx):
    if os.getenv("IMPERIA_TELEGRAM_DELIVERY")!="1":
        raise RuntimeError("Telegram delivery is disabled")
    ctx["profiles"] = await runtime_services.start()
    ctx["pool"]=await db.get_pool()
    ctx["bot"]=None


async def stop(ctx):
    if ctx.get("bot"):
        await ctx["bot"].session.close()
    await runtime_services.stop(ctx.get("profiles"))
    await db.close_pool()


class WorkerSettings:
    functions=[]
    queue_name="imperia:telegram:outbox"
    redis_settings=arq_client._redis_settings()
    health_check_key=queue_name+":health"
    health_check_interval=5
    cron_jobs=[cron(rates,minute=set(range(0,60,5)),second=0,run_at_startup=True,unique=True),
               cron(schedule,second={0,15,30,45},unique=True),
               cron(dispatch,second=set(range(60)),unique=True)]
    max_jobs=2
    max_tries=1
    job_timeout=45
    keep_result=0
    timezone=timezone.utc
    on_startup=start
    on_shutdown=stop
