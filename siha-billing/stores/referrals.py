"""Balances in exact rubles. Caller holds sorted user advisory locks and the order lock."""
from decimal import Decimal, ROUND_HALF_UP
from stores import users_store
from stores.pricing import Invalid
from stores.subscriptions import unpack


async def change(c, order, user, kind, delta, held=0):
    await c.execute("INSERT INTO referral_balances(user_id) VALUES($1) ON CONFLICT DO NOTHING",user)
    row=await c.fetchrow("""
        UPDATE referral_balances SET available=greatest(available-debt+$2::numeric,0),
          debt=greatest(debt-available-$2::numeric,0), reserved=reserved+$3
        WHERE user_id=$1 AND reserved+$3>=0 AND ($4::text<>'reserve' OR available >= -($2::numeric))
        RETURNING available
    """,user,delta,held,kind)
    if not row:
        raise Invalid("Недостаточно свободных реферальных средств.")
    await c.execute("INSERT INTO referral_ledger(order_id,user_id,kind,amount) VALUES($1,$2,$3,$4)",
                    order,user,kind,delta)


async def finish(c,o,success):
    value=o["reserved"]
    if value:
        await change(c,o["id"],o["user_id"],"spend" if success else "release",
                     0 if success else value,-value)


async def reward(c,o):
    cfg=unpack(o["policy"])
    who=cfg["inviter"]
    money=o["external"]
    if not who or not money or who==o["user_id"]:
        return
    oid=o["id"]
    rate=Decimal(cfg["partner_percent"] if cfg["partner"] else cfg["percent"])
    commission=(money*rate/100).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
    if cfg["partner"]:
        if commission:
            net=await users_store.accrue_partner_earning(c,who,o["user_id"],commission,str(oid))
            await c.execute("""INSERT INTO referral_ledger(order_id,user_id,kind,amount)
                               VALUES($1,$2,'partner_offset',$3)""",oid,who,commission-Decimal(str(net)))
        return
    if not cfg["enabled"]:
        return
    if money>Decimal(cfg["threshold"]) and Decimal(cfg["bonus"]) and await c.fetchval("""
        INSERT INTO referral_first(invitee,order_id)
        SELECT $1::bigint,$2::uuid WHERE NOT EXISTS (
            SELECT FROM orders prior JOIN referral_ledger l ON l.order_id=prior.id
            WHERE prior.user_id=$1 AND prior.reversed_at IS NULL AND l.kind='bonus'
        ) ON CONFLICT DO NOTHING RETURNING invitee
    """,o["user_id"],oid):
        await change(c,oid,who,"bonus",Decimal(cfg["bonus"]))
    if commission:
        await change(c,oid,who,"percent",commission)


async def reverse(c,o):
    oid=o["id"]
    if o["reserved"]:
        await change(c,oid,o["user_id"],"restore",o["reserved"])
    for row in await c.fetch("""SELECT user_id,kind,amount FROM referral_ledger
                               WHERE order_id=$1 AND kind IN ('bonus','percent','partner_offset')""",oid):
        if row["kind"]=="partner_offset":
            await users_store.void_partner_earnings_for_payment(c,str(oid))
            if row["amount"]:
                await c.execute("UPDATE users SET partner_debt_rub=partner_debt_rub+$2 WHERE user_id=$1",
                                row["user_id"],row["amount"])
        else:
            await change(c,oid,row["user_id"],"reverse_"+row["kind"],-row["amount"])
    await c.execute("DELETE FROM referral_first WHERE order_id=$1",oid)
