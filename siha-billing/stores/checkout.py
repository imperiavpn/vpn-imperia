"""One DB-first order for browser, Mini App and bot. No network inside the transaction."""
import asyncio
import logging
import os
from datetime import datetime
import re
from decimal import Decimal
from uuid import UUID, uuid4
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from core import db
from stores import payments, pricing, raffle, referrals, subscriptions as subs
from stores.pricing import Invalid
from stores.subscriptions import audit, encode, unpack

log=logging.getLogger(__name__)
OPEN=("creating","unknown","pending")
REVERSED=("refunded","chargebacked")


def providers_enabled():
    return os.environ.get("IMPERIA_EXTERNAL_PAYMENTS")=="1"


class Purchase(BaseModel):
    model_config=ConfigDict(extra="forbid")
    request_id: UUID
    operation: Literal["grant","renew","trial","upgrade"]
    plan_id: int | None=Field(None,gt=0)
    sid: int | None=Field(None,gt=0)
    tier: int | None=Field(None,gt=0)
    referral: Decimal=Field(Decimal(0),ge=0,decimal_places=2,max_digits=12,allow_inf_nan=False)
    method: str | None=Field(None,max_length=64)


async def price(c,uid,p):
    plan,sid,tier=p.plan_id,p.sid,p.tier
    revision=None
    quote={}
    if p.operation in ("upgrade","renew"):
        if not sid or plan:
            raise Invalid("Выберите подписку.")
        sub=await subs._locked(c,uid,sid)
        if sub["is_trial"]:
            raise Invalid("Пробный доступ нельзя продлить.")
        plan,revision=sub["plan_id"],sub["revision"]
        if p.operation=="upgrade":
            if not tier:
                raise Invalid("Выберите новый лимит.")
            terms=unpack(sub["terms"])
            if str(tier) not in terms["prices"]:
                active=await subs.offer(c,plan)
                terms=subs.upgrade_terms(terms,tier,active["prices"],active["quotas"])
            due,quote=await subs._upgrade_quote(c,dict(sub,terms=terms),tier)
            return plan,tier,revision,terms,due,dict(quote,end=sub["ends_at"].isoformat())
        previous=await c.fetchval(
            "SELECT tier FROM subscription_periods WHERE subscription_id=$1 ORDER BY starts_at DESC LIMIT 1",sid)
        tier=subs.renewal_tier(sub,previous,tier)
    elif sid or (p.operation=="trial" and (plan or tier)):
        raise Invalid("Проверьте параметры заказа.")
    elif p.operation=="grant" and not await c.fetchval(
            "SELECT 1 FROM plans WHERE id=$1 AND NOT is_private FOR SHARE",plan):
        raise Invalid("Тариф недоступен.")
    trial=p.operation=="trial"
    terms=await subs.offer(c,plan,trial=trial)
    if not terms["pools"]:
        raise Invalid("У тарифа нет доступных пулов.")
    if trial:
        tier=int(next(iter(terms["prices"])))
        if await c.fetchval("SELECT trial_granted OR EXISTS(SELECT 1 FROM trial_claims WHERE user_id=$1) FROM users WHERE user_id=$1",uid):
            raise Invalid("Пробный доступ уже использован.")
    due=pricing.tier_price(terms,tier)
    if due<=0:
        raise Invalid("Для бесплатного пробного доступа не требуется счёт.")
    return plan,tier,revision,terms,due,quote


def present(row):
    return {k:row[k] for k in ("id","status","total","external","reserved","expires_at","error_code")}


async def available_methods(c,channel):
    rows=await c.fetch("""SELECT settings FROM payment_methods
        WHERE (settings->>'enabled')::boolean AND (settings->>$1::text)::boolean
        ORDER BY position""",channel)
    methods=[unpack(r["settings"]) for r in rows]
    return [m for m in methods if m["provider"]!="stars" or channel=="bot"]


def quote_identity(result, cfg):
    import hashlib
    plan,tier,revision,terms,due,info = result
    fields=(plan,tier,revision,terms,str(due),{k:v for k,v in info.items() if k!="at"},cfg["order_ttl_minutes"],cfg["ticket_step"])
    return hashlib.sha256(encode(fields).encode()).hexdigest()


async def create(pool,uid,p,*,send=None,channel="site",expected=None):
    if send is None and not providers_enabled():
        raise Invalid("Внешние платежи на этом стенде отключены.")
    method=None
    if channel not in ("site","bot"):
        raise Invalid("Неизвестный канал оплаты.")
    req=p.model_dump(mode="json")
    async with pool.acquire(timeout=5) as c, c.transaction():
        await c.execute("SET LOCAL lock_timeout='4s'; SET LOCAL statement_timeout='10s'")
        await db.lock_user(c,uid)
        prior=await c.fetchrow("""
            SELECT o.*,p.payment_url FROM orders o JOIN payments p ON p.id=o.payment_id
            WHERE o.request_id=$1
        """,p.request_id)
        if prior:
            if prior["user_id"]!=uid or unpack(prior["request"])!=req:
                raise Invalid("Этот запрос уже использован.")
            return dict(present(prior),payment_url=prior["payment_url"] if prior["status"]=="pending" else None)
        u=await c.fetchrow("""
            SELECT u.invited_by,i.is_partner FROM users u LEFT JOIN users i ON i.user_id=u.invited_by
            WHERE u.user_id=$1 AND NOT u.is_deleted AND NOT u.is_frozen AND NOT u.is_chargeback_banned
              AND NOT u.subscription_stopped FOR UPDATE OF u
        """,uid)
        if not u:
            raise Invalid("Аккаунт недоступен.")
        cfg=await c.fetchrow("SELECT * FROM billing_settings WHERE id=1 FOR SHARE")
        result=await price(c,uid,p)
        if expected is not None and quote_identity(result,cfg)!=expected:
            raise Invalid("Цена или условия изменились. Подтвердите новый расчёт.")
        plan,tier,rev,terms,due,quote=result
        if due>Decimal("9999999999.99"):
            raise Invalid("Сумма превышает допустимую для счёта.")
        if p.referral>due:
            raise Invalid("Сумма списания больше цены заказа.")
        if p.referral and (not cfg["allow_referral_spend"] or
                           (cfg["block_spend_during_draw"] and await raffle.current(c))):
            raise Invalid("Оплата реферальными средствами сейчас запрещена.")
        policy=dict(inviter=u["invited_by"],partner=bool(u["is_partner"]),partner_percent=cfg["partner_percent"],
                    enabled=cfg["referral_enabled"],bonus=cfg["first_bonus"],threshold=cfg["first_threshold"],
                    percent=cfg["referral_percent"],quote=quote,ttl=cfg["order_ttl_minutes"],ticket_step=cfg["ticket_step"])
        oid=uuid4()
        external=due-p.referral
        if not external:
            provider="referral"
        else:
            if expected is not None and not p.method:
                raise Invalid("Выберите способ оплаты.")
            if send is None or expected is not None:
                choices=await available_methods(c,channel)
            else:
                choices=payments.enabled_methods(channel) if p.method else []
            method=payments.method_by_id(choices,p.method) if p.method else next(iter(choices),None)
            if (not method and (send is None or p.method or expected is not None)) or (method and method.get("provider") not in payments.PROVIDERS):
                raise Invalid("Этот способ оплаты недоступен.")
            provider=payments.method_provider(method)
            if provider=="stars" and (channel!="bot" or send is None):
                raise Invalid("Оплата звёздами доступна в Telegram.")
        payment=await c.fetchval("""
            INSERT INTO payments(user_id,provider,amount,status,meta) VALUES($1,$2,$3,'creating',$4::jsonb) RETURNING id
        """,uid,provider,external,encode({"order_id":str(oid)}))
        row=await c.fetchrow("""
            INSERT INTO orders(id,request_id,user_id,payment_id,provider,operation,plan_id,subscription_id,tier,revision,
              request,terms,policy,total,external,reserved,status,expires_at,next_check)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12::jsonb,$13::jsonb,$14,$15,$16,'creating',
              least(clock_timestamp()+make_interval(mins=>$17),$18::timestamptz),clock_timestamp()+interval '45 seconds')
            RETURNING *
        """,oid,p.request_id,uid,payment,provider,p.operation,plan,p.sid,tier,rev,encode(req),encode(terms),encode(policy),
            due,external,p.referral,cfg["order_ttl_minutes"],
            datetime.fromisoformat(quote["end"]) if quote else None)
        if p.referral:
            await referrals.change(c,oid,uid,"reserve",-p.referral,p.referral)
        await audit(c,"client","order.create",str(oid),dict(uid=uid,total=due,external=external,provider=provider))
    # Both rows and the hold are durable before the first byte leaves this process.
    if not external:
        await settle(pool,provider,"confirmed",external,oid=oid,source="internal")
    else:
        try:
            async with asyncio.timeout(24):
                result=await (send or payments._create_payment_call)(
                    user_id=uid,amount=external,description=terms["name"],user_name=None,
                    payload=str(oid),method=method,expire_minutes=policy["ttl"])
                tx=str(result["transactionId"])
                link=result["url"]
                if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,200}",tx) or urlsplit(link).scheme!="https" or not urlsplit(link).hostname:
                    raise Invalid("Некорректный счёт.")
        except Exception as exc:
            code=getattr(exc,"kind","") or type(exc).__name__
            definite=code in ("bad_method","not_configured","provider_off","auth","http_4xx")
            log.error("invoice creation order=%s failure=%s",oid,code)
            async with pool.acquire(timeout=5) as c, c.transaction():
                locked=await lock_order(c,oid)
                if locked["status"]=="creating":
                    if definite:
                        await referrals.finish(c,locked,False)
                    await transition(c,locked,"failed" if definite else "unknown","create",code)
        else:
            async with pool.acquire(timeout=5) as c, c.transaction():
                locked=await lock_order(c,oid)
                if locked["tx"] and locked["tx"]!=tx:
                    raise Invalid("Несовпадение транзакции. Нужна проверка.")
                if locked["status"]=="creating":
                    await c.execute("UPDATE payments SET provider_payment_id=$2,payment_url=$3 WHERE id=$1",payment,tx,link)
                    await transition(c,locked,"pending","create")
    return await read(pool,uid,oid)


async def read(pool,uid,oid):
    async with pool.acquire(timeout=5) as c:
        row=await c.fetchrow("""SELECT o.*,p.payment_url FROM orders o JOIN payments p ON o.payment_id=p.id
                               WHERE o.id=$1 AND o.user_id=$2""",oid,uid)
        if not row:
            raise Invalid("Заказ не найден.")
        return dict(present(row),payment_url=row["payment_url"] if row["status"]=="pending" else None)


async def lock_order(c,oid):
    await c.execute("SET LOCAL lock_timeout='4s'; SET LOCAL statement_timeout='12s'")
    ref=await c.fetchrow("SELECT user_id,(policy->>'inviter')::bigint inviter FROM orders WHERE id=$1",oid)
    if not ref:
        raise Invalid("Неизвестный заказ.")
    await db.lock_two_users(c,ref["user_id"],ref["inviter"] or ref["user_id"])
    return await c.fetchrow("""
        SELECT o.*,p.provider_payment_id tx,clock_timestamp()>=o.expires_at expired
        FROM orders o JOIN payments p ON p.id=o.payment_id WHERE o.id=$1 FOR NO KEY UPDATE OF o,p
    """,oid)


async def transition(c,o,status,source,code=None):
    await c.execute("""
        UPDATE orders SET status=$2,error_code=$3,lease=NULL,
          next_check=CASE WHEN $2 IN ('pending','creating','unknown','disputed') THEN
             clock_timestamp()+interval '30 seconds' END,
          paid_at=CASE WHEN $2='confirmed' THEN coalesce(paid_at,clock_timestamp()) ELSE paid_at END,
          reversed_at=CASE WHEN $2 IN ('chargebacked','refunded') THEN clock_timestamp() ELSE reversed_at END
        WHERE id=$1
    """,o["id"],status,code)
    await c.execute("""UPDATE payments SET status=$2::text,completed_at=CASE WHEN $2='confirmed'
                        THEN coalesce(completed_at,clock_timestamp()) ELSE completed_at END,
                        disputed_at=CASE WHEN $2='disputed' THEN clock_timestamp() END WHERE id=$1""",o["payment_id"],status)
    await c.execute("INSERT INTO payment_events(order_id,event,source) VALUES($1,$2,$3)",o["id"],status,source)
    await audit(c,source,"order."+status,str(o["id"]),{"error":code,"uid":o["user_id"]})
    return status


async def settle(pool,provider,status,amount,*,tx=None,oid=None,source="webhook"):
    async with pool.acquire(timeout=5) as c, c.transaction():
        if oid is None and tx:
            oid=await c.fetchval("""SELECT o.id FROM orders o JOIN payments p ON p.id=o.payment_id
                                    WHERE p.provider_payment_id=$1 AND o.provider=$2""",tx,provider)
        o=await lock_order(c,oid)
        if provider!=o["provider"] or (o["tx"] and o["tx"]!=tx and not (provider=="lava" and not tx)):
            raise Invalid("Провайдер или транзакция не совпадают.")
        if amount is None or Decimal(str(amount))!=o["external"]:
            raise Invalid("Не совпала сумма платежа.")
        if provider!="referral" and not tx and provider!="lava":
            raise Invalid("Не указан номер транзакции.")
        if tx and not o["tx"]:
            await c.execute("UPDATE payments SET provider_payment_id=$2 WHERE id=$1",o["payment_id"],tx)
        prev=o["status"]
        if prev==status or prev in REVERSED:
            return prev
        if prev=="disputed" and status in (*REVERSED,"confirmed","canceled"):
            from stores import dispute
            if not await dispute.count_open_disputes(c,o["user_id"],exclude_payment_id=o["payment_id"]):
                await dispute.unfreeze_account(c,o["user_id"])
        if status in REVERSED:
            if o["paid_at"]:
                await referrals.reverse(c,o)
                await raffle.reverse(c,oid,status)
            elif prev in (*OPEN,"disputed"):
                await referrals.finish(c,o,False)
            return await transition(c,o,status,source)
        if status=="disputed" and prev in (*OPEN,"confirmed"):
            from stores import dispute
            await dispute.freeze_account(c,o["user_id"])
            return await transition(c,o,status,source)
        if status=="confirmed" and o["paid_at"]:
            if prev=="disputed":
                return await transition(c,o,"confirmed",source)
            return prev
        if prev not in (*OPEN,"disputed"):
            if status=="confirmed" and prev in ("expired","failed","canceled"):
                return await transition(c,o,"review",source,"late_payment")
            return prev
        if status in ("expired","canceled") and not o["paid_at"]:
            await referrals.finish(c,o,False)
            return await transition(c,o,status,source)
        if status!="confirmed":
            return prev
        if o["expired"]:
            await referrals.finish(c,o,False)
            return await transition(c,o,"review",source,"late_payment")
        await subs.execute(c,uid=o["user_id"],actor="billing",operation=o["operation"],request_id=oid,
                           plan_id=o["plan_id"],sid=o["subscription_id"],tier=o["tier"],revision=o["revision"],
                           settlement=o["total"],snapshot=unpack(o["terms"]),policy=unpack(o["policy"])["quote"])
        await c.execute("""INSERT INTO order_fulfillments(order_id,subscription_id,result)
                           SELECT request_id,subscription_id,result FROM subscription_actions WHERE request_id=$1""",oid)
        await referrals.finish(c,o,True)
        await referrals.reward(c,o)
        await transition(c,o,"confirmed",source)
        draw=await raffle.current(c)
        if draw:
            await raffle.allocate(c,draw,source,oid)
        return "confirmed"

def map_status(provider,status):
    key=str(status or "").strip().lower()
    if key in REVERSED:
        return key
    if key=="refund":
        return "refunded"
    if key=="expired":
        return "expired"
    if key not in (("success","created","fail","pending") if provider=="lava"
                   else ("pending","confirmed","canceled","disputed")):
        raise Invalid("Неизвестный статус провайдера.")
    return payments.map_any_status(provider,key)


async def callback(pool,provider,raw,headers):
    """Authenticate raw bytes first. Never recover a payment from user_id."""
    import json
    from core import config
    if not providers_enabled():
        return 503
    try:
        if len(raw)>65536:
            return 413
        text=raw.decode("utf8")
        if provider=="platega":
            valid=await asyncio.to_thread(payments.verify_callback_headers,headers)
        else:
            valid=await asyncio.to_thread(lambda: payments.verify_lava_signature(
                headers,text,(config.LAVA_WEBHOOK_SECRET,config.LAVA_SECRET_KEY)))
        if not valid:
            await payments.journal_webhook(provider,"Неверная подпись",level="warning")
            return 401
        body=json.loads(text,parse_float=Decimal)
        if not isinstance(body,dict):
            raise ValueError()
        if provider=="lava":
            body=payments.lava_status_data(body)
            tx=body.get("invoice_id") or body.get("invoiceId") or body.get("id")
            ref=body.get("orderId") or body.get("order_id")
        else:
            tx=body.get("id") or body.get("transactionId")
            ref=body.get("payload")
        if tx is not None and not re.fullmatch(r"[a-zA-Z0-9._:-]{1,200}",str(tx)):
            raise ValueError()
        oid=UUID(str(ref)) if ref else None
        if not tx and not oid:
            raise ValueError()
        fields=body.get("paymentDetails") or body
        if not isinstance(fields,dict) or fields.get("currency","RUB")!="RUB":
            raise ValueError()
        amount=Decimal(str(fields.get("amount",fields.get("sum"))))
        if not amount.is_finite() or amount<=0:
            raise ValueError()
        status=map_status(provider,body.get("status") or body.get("invoiceStatus") or body.get("invoice_status"))
    except (ValueError,TypeError,ArithmeticError):
        await payments.journal_webhook(provider,"Неверные данные уведомления",level="warning")
        return 400
    try:
        async with asyncio.timeout(16):
            await settle(pool,provider,status,amount,tx=str(tx) if tx else None,oid=oid)
        return 200
    except Exception as exc:
        log.error("callback provider=%s order=%s error=%s",provider,oid,type(exc).__name__)
        await payments.journal_webhook(provider,"Ошибка обработки. Требуется повтор.",level="error")
        return 503


async def customer(c,uid):
    account=await c.fetchrow("""
        SELECT u.user_id,u.trial_granted,coalesce(b.available,0) available,coalesce(b.reserved,0) reserved,
               coalesce(b.debt,0) debt,p.phone,coalesce(p.blocked,false) OR EXISTS(
                   SELECT 1 FROM raffle_phone_blacklist x WHERE x.active AND x.phone=p.phone) restricted,
               s.allow_referral_spend AND NOT (s.block_spend_during_draw AND EXISTS(
                 SELECT 1 FROM raffle_draws WHERE stopped_at IS NULL AND
                   (scheduled_end_at IS NULL OR clock_timestamp()<scheduled_end_at))) spend,
               s.trial_enabled,s.trial_price,s.trial_days,s.trial_devices
        FROM users u CROSS JOIN billing_settings s
        LEFT JOIN referral_balances b ON b.user_id=u.user_id LEFT JOIN raffle_profiles p ON p.user_id=u.user_id
        WHERE u.user_id=$1 AND NOT u.is_deleted AND NOT u.is_chargeback_banned
    """,uid)
    if not account:
        raise Invalid("Аккаунт недоступен.")
    recent=await c.fetch("""SELECT o.id,o.status,o.total,o.expires_at,
               CASE WHEN o.status='pending' AND o.expires_at>now() THEN p.payment_url END payment_url
               FROM orders o JOIN payments p ON p.id=o.payment_id WHERE o.user_id=$1
               ORDER BY o.created_at DESC LIMIT 10""",uid)
    draws=await c.fetch("""
        SELECT d.id,d.name,d.stopped_at,d.numbers_visible,count(t.id) tickets,
          CASE WHEN d.numbers_visible THEN array_agg(t.number ORDER BY t.number)
                FILTER(WHERE t.number IS NOT NULL) END numbers
        FROM raffle_draw_entries e JOIN raffle_draws d ON d.id=e.draw_id
        LEFT JOIN raffle_tickets t ON t.order_id=e.order_id AND t.void_at IS NULL
        WHERE e.user_id=$1 GROUP BY d.id ORDER BY d.id DESC
    """,uid)
    offers=await c.fetch("""SELECT id,name,duration_days,price_tiers FROM plans WHERE is_active
            AND NOT is_private AND billing_period='term' AND price_tiers IS NOT NULL
            AND EXISTS(SELECT 1 FROM plan_pools WHERE plan_id=plans.id) ORDER BY sort_order,id""")
    items=(await subs.overview(c,uid))["items"]
    return dict(account=dict(account),orders=[dict(row) for row in recent],providers_enabled=providers_enabled(),
        subscriptions=[{k:s[k] for k in ("id","name","is_trial","tier","tiers","paid_until","next_tier","last_tier")} for s in items],
        balance=await c.fetchval("SELECT amount FROM raffle_balances WHERE user_id=$1",uid) or 0,
        draws=[dict(d) for d in draws],plans=[dict(r,price_tiers=unpack(r["price_tiers"])) for r in offers])
