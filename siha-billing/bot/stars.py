"""Telegram Stars are accepted only against a durable bot-channel order."""
import asyncio
from decimal import Decimal, ROUND_CEILING
from uuid import UUID

from aiogram.types import LabeledPrice

from stores import checkout, payments
from stores.pricing import Invalid


def amount(total,method):
    rate=Decimal(str(method["rub_per_star"]))
    if rate<=0:
        raise Invalid("Проверьте цену Stars.")
    return int((Decimal(total)/rate).to_integral_value(rounding=ROUND_CEILING))


async def invoice(pool,bot,method_snapshot,**kw):
    method=kw["method"]
    if method!=method_snapshot:
        raise Invalid("Способ оплаты изменился. Обновите расчёт.")
    if method["provider"]!="stars":
        return await payments._create_payment_call(**kw,bot_return=True)
    oid=UUID(kw["payload"])
    units=amount(kw["amount"],method)
    await pool.execute("INSERT INTO telegram_stars(order_id,stars) VALUES($1,$2)",oid,units,timeout=4)
    url=await bot.create_invoice_link(title=kw["description"][:32],description=kw["description"][:255],
        payload=str(oid),currency="XTR",prices=[LabeledPrice(label="Подписка",amount=units)],provider_token="")
    return dict(transactionId=str(oid),url=url)


async def approve(pool,q):
    try:
        oid=UUID(q.invoice_payload)
    except ValueError:
        return False
    if q.currency!="XTR" or not checkout.providers_enabled():
        return False
    # Reserve one Telegram checkout per order. A duplicate update is harmless.
    return bool(await pool.fetchval("""UPDATE telegram_stars t SET checkout_id=$4
        FROM orders o JOIN users u USING(user_id)
        WHERE o.id=$1 AND t.order_id=o.id AND u.tg_id=$2 AND t.stars=$3
          AND o.provider='stars' AND o.status='pending' AND o.expires_at>now()
          AND NOT u.is_deleted AND NOT u.is_frozen AND NOT u.is_chargeback_banned
          AND (t.checkout_id IS NULL OR t.checkout_id=$4) RETURNING true""",
        oid,q.from_user.id,q.total_amount,q.id,timeout=3))


async def paid(pool,tg_id,event,refund=False):
    oid=UUID(event.invoice_payload)
    if event.currency!="XTR":
        raise Invalid("Неизвестная валюта.")
    async with asyncio.timeout(18):
        total=await pool.fetchval("""UPDATE telegram_stars t SET charge_id=$4
            FROM orders o JOIN users u USING(user_id)
            WHERE t.order_id=o.id AND o.id=$1 AND o.provider='stars' AND u.tg_id=$2
              AND t.stars=$3 AND t.checkout_id IS NOT NULL AND (t.charge_id IS NULL OR t.charge_id=$4)
            RETURNING o.external""",oid,tg_id,event.total_amount,event.telegram_payment_charge_id,timeout=3)
        if total is None:
            raise Invalid("Оплата требует проверки.")
        return await checkout.settle(pool,"stars","refunded" if refund else "confirmed",
                                     total,oid=oid,tx=str(oid),source="telegram")
