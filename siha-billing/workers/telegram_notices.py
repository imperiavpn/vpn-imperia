"""Dedicated ARQ cron. Only retry an explicit Telegram refusal, never an ambiguous send."""
import asyncio
import logging
import os
from datetime import timezone

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from arq import cron
from core import arq_client, config, db, runtime_services
from bot import imperial
from stores import bot_phrases, project_settings as project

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


def congratulations(row):
    from aiogram.types import InlineKeyboardMarkup
    did=row["winning_draw"]
    numbers=row["winning_tickets"]
    label="Ваш выигрышный билет" if len(numbers)==1 else "Ваши выигрышные билеты"
    listed=", ".join(f"№{n}" for n in numbers[:100])
    if len(numbers)>100:
        listed+=f" и ещё {len(numbers)-100} в тираже"
    text=f"🎉 Поздравляем с выигрышем!\n\nТираж №{did}\n{label} · {listed}"
    button=imperial.choice("Открыть тираж",f"receipt:tickets:{did}:0")
    return text,InlineKeyboardMarkup(inline_keyboard=[[button]])


async def deliver(pool,send,*,bot=None):
    rows=await pool.fetch("""WITH ready AS (
       SELECT DISTINCT ON(tg_id) tg_id,id FROM (
         SELECT tg_id,due,id FROM telegram_notices WHERE state='pending' AND due<=now()
         ORDER BY due,id LIMIT 240) due_page ORDER BY tg_id,due,id), batch AS (
       SELECT n.id FROM telegram_notices n JOIN ready USING(id)
       WHERE n.state='pending' ORDER BY n.due,n.id LIMIT $1 FOR UPDATE OF n SKIP LOCKED),
      leased AS (UPDATE telegram_notices SET state='sending',attempts=attempts+1,due=now()
       WHERE id IN (SELECT id FROM batch) RETURNING *)
      SELECT l.*,wins.winning_draw,wins.winning_tickets,o.provider AS order_provider,o.operation AS order_operation,
        o.total,o.external,o.reserved,o.tier,f.result->>'days' AS days,stars.stars,
        f.result->>'until' AS until,sub.id AS paid_sid,sub.link_version,
        CASE WHEN l.kind='paid' THEN (SELECT count(*) FROM subscriptions x
           WHERE x.user_id=u.user_id AND x.slot_mode
           AND (x.created_at,x.id)<=(sub.created_at,sub.id)) END AS sub_number,
        NOT t.blocked AND NOT u.is_deleted AND u.merged_into_user_id IS NULL
        AND (l.kind<>'paid' OR (o.user_id=u.user_id AND sub.user_id=u.user_id AND sub.slot_mode))
        AND (l.order_id IS NULL OR o.status='confirmed')
        AND (l.kind<>'draw' OR p.draws)
        AND (l.kind<>'winner' OR (wins.winning_draw IS NOT NULL AND
          (SELECT delivery_enabled AND updated_at>clock_timestamp()-interval '15 seconds'
           FROM billing_heartbeat WHERE id=1)))
        AND (l.kind<>'expiry' OR (p.reminders AND s.paid_until=l.expected_end AND s.user_id=u.user_id
         AND NOT u.is_frozen AND NOT u.is_chargeback_banned AND NOT u.subscription_stopped
         AND split_part(l.event,':',4)::int=ANY(p.days)
         AND l.expected_end>now()+make_interval(days=>split_part(l.event,':',4)::int)-interval '60 minutes')) AS eligible,
       (SELECT count(*) FROM raffle_tickets b WHERE b.order_id=l.order_id AND b.void_at IS NULL) tickets
      FROM leased l JOIN telegram_chats t USING(tg_id) LEFT JOIN users u USING(tg_id)
      LEFT JOIN LATERAL (
         SELECT d.id AS winning_draw,array_agg(t.number ORDER BY array_position(d.winning_numbers,t.number))
             AS winning_tickets
         FROM raffle_winner_state w JOIN raffle_tickets t ON t.id=w.ticket_id
         JOIN raffle_draw_entries e ON e.order_id=t.order_id JOIN raffle_draws d ON d.id=t.draw_id
         WHERE l.kind='winner' AND w.notice_id=l.id AND e.user_id=u.user_id AND t.void_at IS NULL
           AND d.finalized_at IS NOT NULL AND d.winners_published_at IS NOT NULL
           AND (d.mode='instant' OR d.numbers_visible) AND t.number=ANY(d.winning_numbers)
         GROUP BY d.id
         -- Never mark an entire group sent after only a subset remained valid.
         HAVING count(*)=(SELECT count(*) FROM raffle_winner_state x WHERE x.notice_id=l.id)
      ) wins ON true
      LEFT JOIN orders o ON o.id=l.order_id LEFT JOIN subscriptions s ON s.id=l.sid
      LEFT JOIN order_fulfillments f ON l.kind='paid' AND f.order_id=o.id
      LEFT JOIN subscriptions sub ON sub.id=f.subscription_id
      LEFT JOIN telegram_stars stars ON stars.order_id=f.order_id
      CROSS JOIN telegram_preferences p""",BATCH,timeout=5)
    limit=asyncio.Semaphore(4)

    async def one(row):
        state,error,delay="skipped",None,0
        if row["eligible"]:
            prepared=False
            try:
                async with limit,asyncio.timeout(10):
                    if row["kind"] in ("paid","winner"):
                        message,keyboard=(imperial.receipt(row) if row["kind"]=="paid" else congratulations(row))
                        prepared=True
                        sent=await send(row["tg_id"],message,parse_mode="HTML",
                            disable_web_page_preview=True,reply_markup=keyboard,request_timeout=8)
                    else:
                        prepared=True
                        sent=await send(row["tg_id"],row["body"])
                state="sent"
            except TelegramForbiddenError:
                state,error="blocked","403"
            except TelegramRetryAfter as exc:
                delay=max(1,int(exc.retry_after))
                state,error=("pending" if row["attempts"]<5 else "failed"),"429"
            except Exception as exc:
                error=type(exc).__name__
                if prepared:
                    state="uncertain"
                else:
                    # Only local preparation failed. Telegram has not seen this message.
                    state,delay=("pending" if row["attempts"]<5 else "failed"),30
        async with pool.acquire(timeout=3) as c,c.transaction():
            if state=="sent":
                await bot_phrases.note_message(c,row["tg_id"],getattr(sent,"message_id",None))
            if state=="blocked":
                await c.execute("UPDATE telegram_chats SET blocked=true WHERE tg_id=$1",row["tg_id"])
            await c.execute("""UPDATE telegram_notices SET state=$2,error=$3,due=now()+make_interval(secs=>$4)
                 WHERE id=$1 AND state='sending'""",row["id"],state,error,delay)
        # A failed cleanup must never turn a delivered receipt into a retry.
        if state=="sent" and row["kind"]=="paid" and bot is not None:
            try:
                async with limit:
                    await imperial.retire_payment(pool,bot,row["tg_id"],row["order_id"])
            except Exception as exc:
                log.warning("Paid menu cleanup id=%d error=%s",row["id"],type(exc).__name__)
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
    return await deliver(ctx["pool"],bot.send_message,bot=bot)


async def start(ctx):
    if os.getenv("IMPERIA_TELEGRAM_DELIVERY")!="1":
        raise RuntimeError("Telegram delivery is disabled")
    ctx["profiles"] = await runtime_services.start()
    ctx["pool"]=await db.get_pool()
    ctx["project"]=await project.start(ctx["pool"])
    ctx["bot"]=None


async def stop(ctx):
    listener=ctx.get("project")
    if listener:
        listener.cancel()
        await asyncio.gather(listener,return_exceptions=True)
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
