"""Isolated billing queues. No legacy cron jobs or Telegram polling."""
import asyncio
import logging
import os
from uuid import uuid4

from core import db, runtime_services
from stores import bot_phrases, checkout, payments, raffle
from stores.pricing import Invalid

log=logging.getLogger(__name__)
CONCURRENCY=6
PAYMENT_FIELDS="""o.id,o.provider,o.external,o.status,o.paid_at,
                  o.expires_at<=clock_timestamp() expired,p.provider_payment_id tx"""


def delivery_enabled():
    return os.environ.get("IMPERIA_RAFFLE_DELIVERY")=="1"


async def heartbeat(pool):
    await pool.execute("""
        INSERT INTO billing_heartbeat VALUES(1,clock_timestamp(),$1,$2)
        ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at,delivery_enabled=$1,providers_enabled=$2
    """,delivery_enabled(),checkout.providers_enabled(),timeout=3)


async def close_due(pool):
    async with pool.acquire(timeout=4) as c,c.transaction():
        if await c.fetchval("""SELECT id FROM raffle_draws WHERE stopped_at IS NULL
                    AND scheduled_end_at<=clock_timestamp() FOR UPDATE SKIP LOCKED"""):
            await raffle.current(c)


async def inspect_payment(pool,row,lookup=None):
    oid=row["id"]
    tx=row["tx"]
    if row["provider"]=="test":
        return row["status"]
    if row["provider"]=="referral":
        return await checkout.settle(pool,"referral","confirmed",0,oid=oid,source="reconcile")
    if row["expired"] and row["status"] in checkout.OPEN:
        async with pool.acquire(timeout=5) as c,c.transaction():
            locked=await checkout.lock_order(c,oid)
            if locked["status"] in checkout.OPEN and locked["expired"]:
                await checkout.referrals.finish(c,locked,False)
                return await checkout.transition(c,locked,"expired","timer")
            return locked["status"]
    if row["provider"]=="stars":
        return "await_telegram"
    if not lookup and not checkout.providers_enabled():
        raise Invalid("Внешние платежи отключены.")
    if not tx and row["provider"]!="lava":
        raise Invalid("Ожидается вебхук с ID заказа. Повторно счёт не создаётся.")
    data=await (lookup or payments.get_transaction)(tx or "",provider=row["provider"],order_id=str(oid))
    status=checkout.map_status(row["provider"],data.get("status"))
    details=data.get("paymentDetails") or data
    amount=details.get("amount",details.get("sum"))
    currency=details.get("currency","RUB")
    remote=data.get("transactionId") or data.get("invoiceId") or data.get("id") or tx
    if currency!="RUB" or (tx and remote!=tx) or (data.get("orderId") and data["orderId"]!=str(oid)):
        raise Invalid("Счёт не прошёл сверку.")
    if status=="pending":
        if not tx and remote and data.get("orderId")==str(oid):
            async with pool.acquire(timeout=5) as c,c.transaction():
                locked=await checkout.lock_order(c,oid)
                if locked["status"] in checkout.OPEN and not locked["tx"]:
                    await c.execute("UPDATE payments SET provider_payment_id=$2 WHERE id=$1",locked["payment_id"],remote)
                    return await checkout.transition(c,locked,"pending","reconcile")
        return row["status"]
    return await checkout.settle(pool,row["provider"],status,amount,oid=oid,tx=remote,source="reconcile")


async def reconcile(pool,*,lookup=None,limit=CONCURRENCY):
    lease=uuid4()
    rows=await pool.fetch(f"""
        WITH due AS (
          SELECT id FROM orders WHERE next_check IS NOT NULL AND
            (next_check<=clock_timestamp() OR (expires_at<=now() AND status IN ('pending','unknown','creating') AND lease IS NULL))
          ORDER BY next_check LIMIT $1 FOR UPDATE SKIP LOCKED
        ), claimed AS (
          UPDATE orders o SET lease=$2,next_check=clock_timestamp()+interval '60 seconds',attempts=attempts+1
          FROM due WHERE o.id=due.id RETURNING o.*
        )
        SELECT {PAYMENT_FIELDS} FROM claimed o JOIN payments p ON p.id=o.payment_id
    """,min(limit,CONCURRENCY),lease,timeout=5)

    async def one(row):
        error=None
        try:
            async with asyncio.timeout(22):
                state=await inspect_payment(pool,row,lookup)
        except Exception as exc:
            state="error"
            error="await_webhook" if not row["tx"] and row["provider"]=="platega" else type(exc).__name__
            log.error("reconcile order=%s error=%s",row["id"],error)
        await pool.execute("""
            UPDATE orders SET lease=NULL,error_code=coalesce($3,error_code),
             next_check=clock_timestamp()+least(600,15*(1+least(attempts,39)))*interval '1 second'
            WHERE id=$1 AND lease=$2
        """,row["id"],lease,error,timeout=4)
        return state
    return await report(rows,one)


async def report(rows,fn):
    async def run(row):
        try:
            return dict(id=str(row["id"]),status=await fn(row))
        except Exception as exc:
            log.error("billing item=%s failed=%s",row["id"],type(exc).__name__)
            return dict(id=str(row["id"]),status="error",error=type(exc).__name__)
    return await asyncio.gather(*(run(row) for row in rows))


async def telegram(chat_id,text):
    import aiohttp
    from core import service_routes,services
    from stores import proxy_pool
    node=await service_routes.select("bot",override="master_proxy")
    token=await asyncio.to_thread(services.setting,"BOT_TOKEN")
    if not node or not token:
        raise Invalid("Нет прокси или бот отключён.")
    try:
        async with aiohttp.ClientSession(trust_env=False,timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.post(f"https://api.telegram.org/bot{token}/sendMessage",
                    proxy=node.url,proxy_auth=aiohttp.BasicAuth(node.user,node.password),
                    json={"chat_id":chat_id,"text":text},allow_redirects=False) as response:
                result=await response.json() if response.status==200 else {}
                if not result.get("ok"):
                    raise Invalid("Telegram не подтвердил доставку.")
                return result["result"]["message_id"]
    except (aiohttp.ClientConnectionError,aiohttp.ClientHttpProxyError,TimeoutError):
        await proxy_pool.failed(node)
        raise


def ranges(numbers):
    groups=[]
    for n in numbers:
        if groups and groups[-1][1]==n-1:
            groups[-1][1]=n
        else:
            groups.append([n,n])
    return ", ".join(str(a) if a==b else f"{a}–{b}" for a,b in groups)


async def dispatch(pool,*,send=None):
    # Telegram lacks an idempotency key. A crash after sending requires operator review.
    await pool.execute("""UPDATE billing_outbox SET state='uncertain',error_code='worker_lost'
                     WHERE state='sending' AND updated_at<now()-interval '2 minutes'""",timeout=4)
    if not send and not delivery_enabled():
        return []
    lease=uuid4()
    rows=await pool.fetch("""
        WITH due AS (
            SELECT id FROM billing_outbox WHERE state='pending' ORDER BY id LIMIT $1 FOR UPDATE SKIP LOCKED
        ), sent AS (
            UPDATE billing_outbox b SET state='sending',lease=$2,updated_at=clock_timestamp()
            FROM due WHERE due.id=b.id RETURNING b.*
        )
        SELECT s.id,s.draw_id,s.user_id,u.tg_id,
          array_agg(t.number ORDER BY t.number) FILTER(WHERE t.number IS NOT NULL) numbers
        FROM sent s JOIN users u ON u.user_id=s.user_id
        LEFT JOIN raffle_draw_entries e ON e.draw_id=s.draw_id AND e.user_id=s.user_id
        LEFT JOIN raffle_tickets t ON t.order_id=e.order_id AND t.void_at IS NULL
        GROUP BY s.id,s.user_id,s.draw_id,u.tg_id
    """,CONCURRENCY,lease,timeout=6)

    async def one(row):
        state,error="sent",None
        if not row["tg_id"] or not row["numbers"]:
            state,error="skipped","no_chat" if not row["tg_id"] else "no_valid_tickets"
        else:
            try:
                async with asyncio.timeout(20):
                    message=f"Тираж №{row['draw_id']}. Ваши билеты: "+ranges(row["numbers"])
                    if len(message)>4096:
                        raise Invalid("Слишком длинное сообщение")
                    sent=await (send or telegram)(row["tg_id"],message)
                    await bot_phrases.track_delivery(row["tg_id"],getattr(sent,"message_id",sent),pool)
            except Exception as exc:
                state,error="uncertain",type(exc).__name__
                log.error("delivery id=%s failed=%s",row["id"],error)
        await pool.execute("""
            UPDATE billing_outbox SET state=$3,error_code=$4,updated_at=clock_timestamp()
            WHERE id=$1 AND lease=$2
        """,row["id"],lease,state,error,timeout=4)
        return state
    return await report(rows,one)


async def loop(pool,fn,delay,timeout):
    while True:
        started=asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(timeout):
                await fn(pool)
        except Exception as exc:
            log.error("billing task=%s failed=%s",fn.__name__,type(exc).__name__)
        await asyncio.sleep(max(0.1,delay-(asyncio.get_running_loop().time()-started)))


async def main():
    logging.basicConfig(level=logging.INFO)
    profiles = await runtime_services.start()
    pool=await asyncio.wait_for(db.create_pool(min_size=2,max_size=14),timeout=15)
    try:
        async with asyncio.TaskGroup() as group:
            for fn,delay,deadline in ((heartbeat,5,4),(close_due,2,60),(reconcile,3,40),(dispatch,3,40)):
                group.create_task(loop(pool,fn,delay,deadline))
    finally:
        await runtime_services.stop(profiles)
        await asyncio.wait_for(pool.close(),10)


if __name__=="__main__":
    asyncio.run(main())
