"""Closed PostgreSQL/Redis profiles only. No live mail, panels or payments."""
import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4, UUID

import httpx
import pytest
from fastapi.responses import Response
from redis.asyncio import Redis

from api.client_app import create_app
from core import config, db, sub_guard
from stores import (customer as service, customer_auth as auth, checkout, project_settings as ps,
                    slots, slot_json, lifeline, subscriptions, tariffs, hwid_connections as hw,
                    raffle, customer_schema)
from stores.pricing import Invalid
from tests.client_preview import Preview

qa=pytest.mark.skipif((os.getenv("TERMS_QA"),config.DB_NAME)!=("1","imperia_terms_test"),reason="requires isolated PostgreSQL")


class CountingDB:
    def __init__(self):
        self.sql=self.connections=0

    def acquire(self,*args,**kw):
        self.connections+=1
        raise AssertionError("connection taken")

    async def fetchval(self,*args,**kw):
        self.sql+=1
        raise AssertionError("statement executed")

    fetchrow=fetch=execute=fetchval


@pytest.mark.asyncio
async def test_rejected_before_pg_even_with_preview_endpoints():
    service_app=create_app()
    state=service_app.state
    state.db=counter=CountingDB()
    redis=AsyncMock()
    redis.eval.return_value=0
    state.guard=g=sub_guard.Guard(counter,redis)
    g.entries[91]=(2,1)
    token=slots.link(91,2)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service_app),base_url="https://test.invalid") as client:
        for path in ("/sub/","/app/incy/","/connect/"):
            for bad in ("not-a-token",slots.link(92,2),slots.link(91,1),"s91."+"0"*64):
                assert (await client.get(path+bad)).status_code==404
        redis.eval.assert_not_awaited()
        assert (await client.get("/sub/"+token)).status_code==429
        redis.eval.side_effect=ConnectionError()
        g.budget.take=lambda *a:False
        assert (await client.get("/sub/"+token)).status_code==429
        assert g.redis_failures==1
        for path in ("/admin","/docs","/openapi.json","/api/node/install/start","/assets/admin_dashboard.js"):
            assert (await client.get(path)).status_code==404
        assert (await client.post("/api/me",json={})).status_code==403
    assert (counter.connections,counter.sql)==(0,0)


@pytest.mark.asyncio
async def test_guard_singleflight_fallback_and_version_order():
    redis=AsyncMock()
    redis.eval.return_value=1
    pool=AsyncMock()
    pool.fetchval.return_value=True
    g=sub_guard.Guard(pool,redis)
    g.entries[15]=(4,7)
    async def response(*a):
        await asyncio.sleep(.03)
        return Response("profile")
    with patch.object(slot_json,"serve",AsyncMock(side_effect=response)) as work:
        responses=await asyncio.gather(*(g.serve(slots.link(15,4),{"x-hwid":"d"+str(i%2)}) for i in range(8)))
        assert all(r.status_code==200 for r in responses)
        assert work.await_count==2
    g.redis_retry=time.monotonic()+3
    await g.accept_batch([(15,3,6)])
    assert g.entries[15]==(4,7)
    assert await g.allowed(15,None)
    assert not await g.allowed(15,None)
    assert await g.allowed(15,"actual-hwid")


@pytest.mark.asyncio
@pytest.mark.parametrize("changed",[True,False])
async def test_revocation_racing_full_and_lifeline(changed):
    pool=AsyncMock()
    pool.acquire=lambda: asyncio.timeout(1)
    pool.fetchrow.return_value=None
    pool.fetchval.return_value=not changed
    with patch.object(slots,"admit",AsyncMock(return_value=(200,(4,9)))),patch("asyncio.sleep",AsyncMock()):
        assert (await slot_json.serve(pool,slots.link(5,9),{"hwid":"a"},"","generic")).status_code==(404 if changed else 503)
        assert (await lifeline.serve(pool,4,9,"generic","")).status_code==(404 if changed else 503)


async def elapse_mail_limits(pool,seconds=301):
    assert config.DB_NAME=="imperia_terms_test"
    await pool.execute("""UPDATE verification_budget SET opened=opened-make_interval(secs=>$1),
                       blocked_until=blocked_until-make_interval(secs=>$1)""",seconds)


@pytest.fixture
async def pool(monkeypatch):
    assert config.DB_NAME=="imperia_terms_test"
    p=await db.create_pool(min_size=1,max_size=8)
    try:
        assert await p.fetchval("SELECT current_database()")=="imperia_terms_test"
        monkeypatch.setattr(ps,"_snapshot",{})
        async with p.acquire() as c:
            await customer_schema.migrate(c)
            await c.execute("TRUNCATE verification_budget")  # isolated DB, reset virtual send clocks per test
        await ps.refresh(p)
        yield p
    finally:
        await p.close()


@qa
@pytest.mark.asyncio
async def test_isolated_redis_limits(pool):
    if config.REDIS_HOST!="127.0.0.1" or int(config.REDIS_PORT)!=56389:
        pytest.skip("isolated Redis profile")
    client=Redis(host="127.0.0.1",port=56389,socket_timeout=1)
    try:
        g=sub_guard.Guard(pool,client)
        sid=uuid4().int%10**16
        assert sum(await asyncio.gather(*(g.allowed(sid,"device") for _ in range(20))))==sub_guard.LIMITS[1]
        assert sum(await asyncio.gather(*(g.allowed(sid,None) for _ in range(20))))==sub_guard.LIMITS[2]
        assert await g.allowed(sid,"other")
        assert not g.redis_failures
        for i in range(130):
            await g.allowed(sid,str(i))
        assert not await g.allowed(sid,"again")
        assert not await client.exists("guard:{"+str(sid)+"}:"+slots.digest("again"))
        assert 0<await client.ttl("guard:{"+str(sid)+"}")<=60
    finally:
        await client.aclose()


@qa
@pytest.mark.asyncio
async def test_one_time_two_channels_and_merge(pool):
    mock=Preview()
    browser=uuid4().hex
    email=browser+"@example.test"
    result=await auth.begin(pool,browser,"email",email,"",preview=mock)
    rid=UUID(result["id"])
    with pytest.raises(Invalid):
        await auth.complete(pool,"other",rid,result["mock"])
    session=await auth.complete(pool,browser,rid,result["mock"],accepted=True,password=uuid4().hex)
    with pytest.raises(Invalid):
        await auth.complete(pool,browser,rid,result["mock"])
    uid=await auth.session(pool,session)
    tg=uuid4().int%10**10+12345
    with patch.object(config,"BOT_USERNAME","test_bot"):
        login=await auth.begin(pool,"tg-browser","telegram","","")
        key=login["url"].partition("web_")[2]
        from bot import imperial
        await imperial.register(pool,tg,"")
        await pool.execute("UPDATE users SET terms_accepted_at=now(),terms_source='bot' WHERE tg_id=$1",tg)
        otp=await auth.telegram_challenge(pool,key,tg)
        assert otp and not await auth.telegram_challenge(pool,key,tg)
        with pytest.raises(Invalid):
            await auth.complete(pool,browser,UUID(login["id"]),otp)
        other=await auth.complete(pool,"tg-browser",UUID(login["id"]),otp)
        assert uid!=await auth.session(pool,other)
        from core import mail
        delivery=AsyncMock()
        with patch.object(mail,"send_verification_code",delivery):
            challenge=await auth.merge(pool,uid,session,"begin",{})
        delivery.assert_not_awaited()
        assert challenge["channel"]=="telegram" and "mock" not in challenge
        ref=UUID(challenge["id"])
        from stores import account_merge
        with pytest.raises(Invalid):
            await auth.merge(pool,uid,other,"telegram",dict(id=ref,code="12345678"))
        async with pool.acquire() as c:
            code=await account_merge.bot_challenge(c,challenge["url"].partition("link_")[2],tg)
        review=await auth.merge(pool,uid,session,"telegram",dict(id=ref,code=code))
        assert review["revision"]
        await auth.merge(pool,uid,session,"confirm",dict(id=ref,revision=review["revision"]))
        assert not await auth.session(pool,session) and not await auth.session(pool,other)


async def setup(pool):
    uid=uuid4().int%10**9+10000
    async with pool.acquire() as c,c.transaction():
        await c.execute("INSERT INTO users(user_id) VALUES($1),($2)",uid,uid+1)
        pid=await c.fetchval("SELECT pool_id FROM pool_servers ORDER BY pool_id LIMIT 1")
        plan=(await tariffs.save(c,tariffs.Plan(name="QA"+str(uid),duration_days=30,is_active=True,
            tiers=[dict(devices=1,price='120'),dict(devices=3,price='350')],pool_ids=[pid])))["id"]
        sub=await subscriptions.execute(c,uid=uid,operation="grant",plan_id=plan,tier=3,request_id=uuid4(),actor="qa")
        sid=sub["id"]
        did=await c.fetchval("UPDATE subscriptions SET sync_state='ready' WHERE id=$1 RETURNING device_id",sid)
    return uid,plan,sid,did


@qa
@pytest.mark.asyncio
async def test_slot_ownership_bans_cooldown_downgrade_and_relink(pool):
    uid,plan,sid,did=await setup(pool)
    mock=Preview()
    g=sub_guard.Guard(pool,None)
    g.redis_retry=time.monotonic()+900
    await g.sync()
    for _ in range(2):
        await mock.device(pool,uid,sid)
    async with pool.acquire() as c:
        async def view():
            return (await service.access(c,uid))[0]
        record=await view()
        token=slots.link(sid,record["link_version"])
        assert g.verify(token)
        a,b=record["devices"]
        with pytest.raises(Invalid):
            await service.device(c,uid+1,sid,"block",a)
        await service.device(c,uid,sid,"rotate",a)
        assert [x["generation"] for x in (await view())["devices"]]==[2,1]
        assert await slots.link_for(c,did)==token
        with pytest.raises(Invalid):
            await service.device(c,uid,sid,"rotate",a)
        rev=record["revision"]
        await service.schedule(c,uid,sid,dict(request_id=uuid4(),tier=1,revision=rev,keep=[b["key"]]))
        assert (await view())["next_tier"]==1
        await service.schedule(c,uid,sid,dict(request_id=uuid4(),revision=(await view())["revision"]))
        assert not (await view())["next_tier"]
        await service.device(c,uid,sid,"reset",dict(version=record["link_version"]))
        assert [x["generation"] for x in (await view())["devices"]]==[3,2]
        assert await slots.link_for(c,did)!=token
        await g.sync()
        assert not g.verify(token)
        assert g.verify(await slots.link_for(c,did))
        assert (await slots.admit(c,sid,token,{}))[0]==404
        a,b=(await view())["devices"]
        await service.device(c,uid,sid,"delete",a)
        record=await view()
        assert len(record["devices"])==1 and not record["blocks"][0]["permanent"]
        await service.device(c,uid,sid,"unblock",record["blocks"][0])
        await service.device(c,uid,sid,"block",b)
        raw=await c.fetchval("SELECT hwid FROM device_hwid_blocks WHERE device_id=$1",did)
        await hw.delete_connection(c,did,raw)
        await c.execute("INSERT INTO hwid_blacklist(hwid,user_id) VALUES($1,$2)",raw,uid)
        record=await view()
        assert record["blocks"][0]["permanent"] and record["blocks"][0]["restricted"]
        assert raw not in json.dumps(record,default=str)
        with pytest.raises(Invalid):
            await service.device(c,uid+1,sid,"unblock",record["blocks"][0])
        await service.device(c,uid,sid,"unblock",record["blocks"][0])
        assert await c.fetchval("SELECT 1 FROM hwid_blacklist WHERE hwid=$1",raw)
        assert (await slots.admit(c,sid,await slots.link_for(c,did),{"hwid":raw}))[0]==0


def test_fixed_tickets_use_first_device_count_and_accumulation_only_credits_external():
    from decimal import Decimal as D

    prices={"8":"1200","2":"350","10":"100"}
    def count(value,step=None,carry=0,referral=0):
        ctx=dict(restricted=False,tier_step=D(350),draw_step=step,balance=D(carry))
        return raffle.preview_tickets(ctx,1,prices,D(value),D(referral))
    assert count(350)==1 and count("699.99")==1 and count(700)==2
    assert count(1200)==3 and count(1200,referral=1200)==0
    assert count(1200,D(350),200)==5
    assert count(1200,D(350),200,350)==4
    assert count(1200,D(350),-200)==3
    assert raffle.preview_tickets(None,1,prices,D(350)) is None
    assert raffle.preview_tickets({"restricted":True},1,prices,D(350))==0


@qa
@pytest.mark.asyncio
@pytest.mark.parametrize("accumulate,expected",[(False,3),(True,5)])
async def test_tier_tickets_catalog_quote_and_paid_order(pool,monkeypatch,accumulate,expected):
    uid,plan,_,_=await setup(pool)
    mock=Preview()
    app=create_app(mock)
    app.state.db=pool
    app.state.catalog=(None,None)
    app.state.catalog_lock=asyncio.Lock()
    monkeypatch.setattr(auth,"session",AsyncMock(return_value=uid))
    original=ps.snapshot()["payments"]
    cfg=await ps.save(pool,"payments",dict(revision=original["revision"],data={"methods":[dict(
        id="tickets62",provider="platega",title="QA",code="2",enabled=True,site=True,bot=False)]}),"qa")
    try:
        async with pool.acquire() as c,c.transaction():
            await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
            await c.execute("UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=$1,ticket_step=350",accumulate)
            name="1 месяц · "+str(plan)
            await c.execute("""UPDATE plans SET name=$2,duration_days=31,base_tickets=1,
                price_tiers='{"2":"350","4":"650","8":"1200"}' WHERE id=$1""",plan,name)
            await c.execute("INSERT INTO raffle_balances(user_id,amount) VALUES($1,200)",uid)
            await raffle.lifecycle(c,"qa","start",{"mode":"instant"})
        intent=dict(request_id=str(uuid4()),operation="grant",plan_id=plan,tier=8,method="tickets62")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=mock.base,
                headers={"Origin":mock.base,"X-Imperia":"1"}) as client:
            async def post(op,**params):
                response=await client.post("/api/"+op,json=params)
                response.raise_for_status()
                return response.json()
            catalog=(await client.get("/api/site")).json()["catalog"]
            assert catalog["ticket_counts"][str(plan)]["8"]==expected
            from api.public import current_catalog
            anonymous=await current_catalog(app.state)
            assert anonymous["ticket_counts"][plan]["8"]==(4 if accumulate else 3)
            quote=await post("quote",intent=intent)
            assert quote["tickets"]==expected
            assert (await post("quote",intent=dict(intent,referral="1200")))["tickets"]==0
            order=await post("purchase",intent=intent,stamp=quote["stamp"])
            oid=UUID(order["id"])
            # Neither edits to the live tariff nor a different step can rewrite the invoice.
            await pool.execute("UPDATE plans SET base_tickets=0 WHERE id=$1",plan)
            await pool.execute("UPDATE billing_settings SET ticket_step=100 WHERE id=1")
            for _ in range(2):
                assert (await post("preview-pay",id=str(oid)))["status"]=="confirmed"
            result=await post("me")
            payment=result["history"]["rows"][0]
            assert (payment["name"],payment["days"],payment["tier"],payment["status"])==(name,31,8,"confirmed")
            assert result["draws"]["items"][0]["tickets"]==expected
            assert await pool.fetchval("SELECT count(*) FROM raffle_tickets WHERE order_id=$1",oid)==expected
            assert result["draws"]["carry"]==(0 if accumulate else 200)
    finally:
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await ps.save(pool,"payments",dict(revision=cfg["revision"],data=original["data"]),"qa")


@qa
@pytest.mark.asyncio
async def test_public_catalog_active_draw_not_cached_with_tariffs(pool):
    from api.public import current_catalog

    _,pid,_,_=await setup(pool)
    await pool.execute("UPDATE plans SET description='Семейный', base_tickets=3 WHERE id=$1",pid)
    state=SimpleNamespace(db=pool,catalog=(None,None),catalog_lock=asyncio.Lock())
    async with pool.acquire() as c,c.transaction():
        await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await c.execute("UPDATE billing_settings SET raffle_enabled=true")
    first=await current_catalog(state)
    assert not first["draw_active"]
    plan=next(row for row in first["plans"] if row["id"]==pid)
    assert plan["description"]=="Семейный" and plan["base_tickets"]==3
    assert set(plan["price_tiers"])=={"1","3"}
    async with pool.acquire() as c,c.transaction():
        did=(await raffle.lifecycle(c,"qa","start",{"mode":"instant"}))["draw_id"]
    try:
        shown=await current_catalog(state)
        assert shown["plans"] is first["plans"] and shown["draw_active"] and not first["draw_active"]
        await pool.execute("""UPDATE raffle_draws SET started_at=now()-interval '2 hours',
            scheduled_end_at=now()-interval '1 hour' WHERE id=$1""",did)
        assert not (await current_catalog(state))["draw_active"]
    finally:
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE id=$1",did)


@qa
@pytest.mark.asyncio
async def test_checkout_owner_stale_quote_channels_and_empty_draw(pool):
    uid,plan,sid,did=await setup(pool)
    mock=Preview()
    p=checkout.Purchase(request_id=uuid4(),operation="grant",plan_id=plan,tier=1,method="test62")
    async with pool.acquire() as c,c.transaction():
        await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await c.execute("UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=true,ticket_step=100")
        await raffle.lifecycle(c,"qa","start",{"name":"QA","mode":"instant"})
        d=await service.draws(c,uid)
        assert d["items"][0]["active"] and d["items"][0]["tickets"]==0 and d["remaining"]==100
        await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        original=ps.snapshot()["payments"]
    data={"methods":[dict(id="test62",provider="platega",title="QA",code="2",enabled=True,site=True,bot=False)]}
    cfg=await ps.save(pool,"payments",dict(revision=original["revision"],data=data),"qa")
    try:
        async with pool.acquire() as c:
            q=await service.quote(c,uid,p)
        await pool.execute("""UPDATE plans SET price_tiers=jsonb_set(price_tiers,'{1}','"140"') WHERE id=$1""",plan)
        with pytest.raises(Invalid):
            await service.purchase(pool,uid,p,q["stamp"],sender=mock.invoice)
        async with pool.acquire() as c:
            q=await service.quote(c,uid,p)
        with pytest.raises(Invalid):
            await service.purchase(pool,uid,p,q["stamp"],channel="bot",sender=mock.invoice)
        order=await service.purchase(pool,uid,p,q["stamp"],sender=mock.invoice)
        assert (await service.purchase(pool,uid,p,q["stamp"],sender=mock.invoice))["id"]==order["id"]
        with pytest.raises(Invalid):
            await checkout.read(pool,uid+1,order["id"])
        assert (await mock.pay(pool,uid,order["id"]))["status"]=="confirmed"
        assert len((await service.cabinet(pool,uid))["access"])==2
    finally:
        await ps.save(pool,"payments",dict(revision=cfg["revision"],data=original["data"]),"qa")


@qa
@pytest.mark.asyncio
async def test_trial_private_gift_partner_and_cooldown(pool):
    from datetime import UTC, datetime, timedelta
    from stores import promo_store
    uid,plan,sid,did=await setup(pool)
    async with pool.acquire() as c:
        tx=c.transaction()
        await tx.start()
        try:
            await c.execute("UPDATE billing_settings SET promo_cooldown_seconds=0,upgrade_proration_unit='hour',upgrade_proration_rounding='client'")
            await c.execute("UPDATE plans SET is_private=true WHERE id=$1",plan)
            assert plan not in await ps.catalog(c)
            with pytest.raises(Invalid):
                await service.quote(c,uid,checkout.Purchase(operation='grant',plan_id=plan,tier=1,request_id=uuid4()))
            code=await promo_store.create_gift_code(c,until=datetime.now(UTC)+timedelta(days=90),grant_plan_id=plan,grant_days=7,grant_devices=1)
            await service.promo(c,uid,code,None)
            rec=(await service.access(c,uid))[0]
            assert rec["tier"]==1
            key='Q'+uuid4().hex[:8].upper()
            await c.execute("""INSERT INTO promo_codes(code,kind,owner_user_id,grant_plan_id,grant_days,grant_devices,created_by)
              VALUES($1,'partner',$2,$3,5,1,'qa')""",key,uid+1,plan)
            await service.promo(c,uid,key,rec["id"])
            assert (await service.access(c,uid))[0]["paid_until"]>rec["paid_until"]
            pid=await c.fetchval("SELECT pool_id FROM pool_servers ORDER BY pool_id LIMIT 1")
            await tariffs.save_trial(c,tariffs.Trial(enabled=True, duration_days=3,price="0",device_limit=1,pool_ids=[pid]))
            assert (await service.free_trial(c,uid))["days"]==3
            await tariffs.save_trial(c,tariffs.Trial(enabled=True, duration_days=3,price="9",device_limit=1,pool_ids=[pid]))
            assert float((await service.quote(c,uid+1,checkout.Purchase(operation="trial",request_id=uuid4())))["total"])==9
            quote=await service.quote(c,uid,checkout.Purchase(operation="upgrade",sid=rec["id"],tier=3,request_id=uuid4()))
            assert quote["detail"]["unit"]=="hour" and quote["detail"]["rounding"]=="client"
            cfg=await tariffs.settings(c)
            cfg.update(hwid_delete_cooldown_minutes=7)
            assert (await tariffs.save_settings(c,tariffs.Settings(**cfg)))["settings"]["hwid_delete_cooldown_minutes"]==7
        finally:
            await tx.rollback()

@qa
@pytest.mark.asyncio
@pytest.mark.parametrize("old,expected",[
    (2,{5:"4.79",10:"9.58",20:"14.37"}),
    (10,{20:"4.79"}),
])
async def test_one_day_upgrade_after_ten_minutes_with_later_tiers(pool,old,expected):
    uid,plan,_,_=await setup(pool)
    prices={"2":"5.00","5":"10.00","10":"15.00","20":"20.00"}
    original=ps.snapshot()["payments"]
    data={"methods":[dict(id="upgrade62",provider="platega",title="QA",code="2",enabled=True,site=True,bot=False)]}
    cfg=await ps.save(pool,"payments",dict(revision=original["revision"],data=data),"qa")
    mock=Preview()
    try:
        async with pool.acquire() as c,c.transaction():
            await c.execute("UPDATE billing_settings SET upgrade_proration_unit='hour',upgrade_proration_rounding='client'")
            initial={k:v for k,v in prices.items() if int(k)<=old}
            await c.execute("UPDATE plans SET duration_days=1,price_tiers=$2 WHERE id=$1",plan,json.dumps(initial))
            record=await subscriptions.execute(c,uid=uid,operation="grant",plan_id=plan,tier=old,
                                               actor="qa",request_id=uuid4())
            sid=record["id"]
            await c.execute("""UPDATE subscription_periods SET starts_at=starts_at-interval '10 minutes',
                ends_at=ends_at-interval '10 minutes' WHERE subscription_id=$1""",sid)
            await c.execute("""UPDATE subscriptions s SET paid_until=p.ends_at,transition_at=p.ends_at
                FROM subscription_periods p WHERE p.id=s.active_period_id AND s.id=$1""",sid)
            await c.execute("UPDATE plans SET price_tiers=$2 WHERE id=$1",plan,json.dumps(prices))
            row=next(x for x in await service.access(c,uid) if x["id"]==sid)
            assert row["tiers"]==[2,5,10,20] and row["access"]=="FULL"
            with pytest.raises(Invalid):
                await service.limits(c,uid+1,sid)
            menu=await service.limits(c,uid,sid)
            assert (menu["unit"],menu["rounding"])==("hour","client")
            assert {x["tier"]:x["due"] for x in menu["options"] if "due" in x}==expected
            for tier,due in expected.items():
                intent=checkout.Purchase(request_id=uuid4(),operation="upgrade",sid=sid,tier=tier,method="upgrade62")
                quote=await service.quote(c,uid,intent)
                assert quote["total"]==due and quote["days"]==1
        order=await service.purchase(pool,uid,intent,quote["stamp"],sender=mock.invoice)
        assert order["status"]=="pending"
        await pool.execute("""UPDATE plans SET price_tiers=jsonb_set(price_tiers,'{20}','"66"') WHERE id=$1""",plan)
        assert (await mock.pay(pool,uid,order["id"]))["status"]=="confirmed"
        after=await pool.fetchrow("""SELECT tier,terms->'prices'->>'20' price,ends_at FROM subscription_periods
                                    WHERE subscription_id=$1""",sid)
        assert (after["tier"],after["price"],after["ends_at"])==(20,"20.00",row["ends_at"])
    finally:
        await ps.save(pool,"payments",dict(revision=cfg["revision"],data=original["data"]),"qa")


@qa
@pytest.mark.asyncio
async def test_last_partial_hour_offers_paid_higher_renewal_not_free_upgrade(pool):
    uid,plan,sid,_=await setup(pool)
    async with pool.acquire() as c,c.transaction():
        await c.execute("UPDATE billing_settings SET upgrade_proration_unit='hour',upgrade_proration_rounding='client'")
        await c.execute("""UPDATE plans SET price_tiers=price_tiers||'{"5":"420"}' WHERE id=$1""",plan)
        end=await c.fetchval("""UPDATE subscription_periods SET ends_at=now()+interval '45 minutes',
                starts_at=now()-interval '23 hours 15 minutes' WHERE subscription_id=$1 RETURNING ends_at""",sid)
        await c.execute("UPDATE subscriptions SET paid_until=$2,transition_at=$2 WHERE id=$1",sid,end)
        menu=await service.limits(c,uid,sid)
        item=next(x for x in menu["options"] if x["tier"]==5)
        assert item["renew"] and "меньше полного часа" in item["reason"] and "due" not in item
        p=checkout.Purchase(request_id=uuid4(),operation="upgrade",sid=sid,tier=5)
        with pytest.raises(Invalid,match="Продлите"):
            await service.quote(c,uid,p)
        p.operation="renew"
        with pytest.raises(Invalid):
            await service.quote(c,uid,p.model_copy(update={"tier":1}))
        pid,tier,revision,terms,due,_=await checkout.price(c,uid,p)
        assert float(due)==420 and tier==5
        await subscriptions.execute(c,uid=uid,sid=sid,operation="renew",plan_id=pid,tier=tier,
            actor="qa",request_id=p.request_id,revision=revision,snapshot=terms,settlement=due)
        periods=await c.fetch("SELECT tier,starts_at FROM subscription_periods WHERE subscription_id=$1 ORDER BY starts_at",sid)
        assert [x["tier"] for x in periods]==[3,5] and periods[1]["starts_at"]==end

def test_public_payment_icons_and_invitation_templates():
    from decimal import Decimal
    from stores import site_content_store as content
    amounts=tuple(map(Decimal,["50.00","100.00","10.00"]))
    assert content.invitation({},*amounts)=="50 ₽ за первую покупку друга на сумму свыше 100 ₽ и 10% с каждой оплаты."
    pattern="За покупку свыше {threshold} ₽ получите {bonus} ₽ и {percent}%."
    content.validate_copy("invite",pattern)
    assert content.invitation({"client.invite":pattern},*amounts)=="За покупку свыше 100 ₽ получите 50 ₽ и 10%."
    assert content.invitation({},0,100,Decimal("7.50"))=="7,5% с каждой оплаты друга."
    assert "%" not in content.invitation({},50,100,0)
    for bad in ["{bonus} {percent}","{threshold} {bonus} {percent} {user}","{bonus.__class__}","<script>"]:
        with pytest.raises(ValueError):
            content.validate_copy("invite",bad)
    for code,kind in [("2","sbp"),("11","card"),("13","crypto"),("lava_pay_in","payment")]:
        result=service.public_method(dict(id="pay",title="Способ оплаты",code=code,private="hidden"))
        assert result==dict(id="pay",title="Способ оплаты",kind=kind)


@qa
@pytest.mark.asyncio
async def test_account_numbers_and_content_are_scoped(pool):
    from stores import site_content_store as content
    from api.public import published
    uid,plan,sid,_=await setup(pool)
    async with pool.acquire() as c:
        tx=c.transaction()
        await tx.start()
        try:
            for owner in [uid+1,uid,uid+1,uid]:
                await subscriptions.execute(c,uid=owner,operation="grant",plan_id=plan,tier=1,
                                            actor="qa",request_id=uuid4())
            rows=sorted(await service.access(c,uid),key=lambda r:r["id"])
            assert rows[0]["id"]==sid and rows[-1]["id"]-sid>=4
            assert [r["number"] for r in rows]==[1,2,3]
            assert sorted(r["number"] for r in await service.access(c,uid+1))==[1,2]
            await c.execute("""UPDATE billing_settings SET first_bonus=50,first_threshold=100,
                               referral_percent=10,referral_enabled=true""")
            with patch.object(content,"invalidate_cache_global",AsyncMock()):
                await content.update_content(c,"client.invite","ru","Бонус {bonus} ₽, порог {threshold} ₽, доля {percent}%.")
                await content.update_content(c,"client.empty","ru","Мои устройства")
                with pytest.raises(ValueError):
                    await content.update_content(c,"client.invite","ru","Без подстановок")
            info=await service.referrals(c,uid)
            assert info["terms"]=="Бонус 50 ₽, порог 100 ₽, доля 10%."
            assert "templates" not in info
            texts=(await published(c))["copy"]
            assert texts["empty"]=="Мои устройства" and "invite" not in texts
            assert "cabinet.balance.label" not in texts
            with patch.object(content,"invalidate_cache_global",AsyncMock()):
                await content.reset_key(c,"client.empty","ru")
            assert (await published(c))["copy"]["empty"]==content.CLIENT_COPY["empty"]["ru"]
        finally:
            await tx.rollback()

@pytest.mark.asyncio
async def test_universal_qr_and_encrypted_selection():
    from core import app_links
    pool=AsyncMock()
    row=dict(access="FULL",device_id="qa",link_version=4,links_beta=False)
    pool.fetchrow.return_value=row
    pool.fetchval.return_value=True
    guard=AsyncMock()
    catalog={"apps":{"one":{"encoder":"happ"},"two":{"encoder":"v2raytun"},"three":{"encoder":"incy"}},
             "os_layout":{"iOS":[{"app":"one"}],"Android":[{"app":"two"}],"Windows":[{"app":"three"}]}}
    url="https://test.invalid/sub/"+slots.link(12,4)
    with patch.object(ps,"current",return_value=catalog),patch.object(service,"qr",side_effect=lambda value:value), \
         patch.object(app_links,"build_app_link_cached",new_callable=AsyncMock) as encrypt:
        async def open_link(app=None,beta=False):
            return await service.connection(pool,14,12,guard,"https://test.invalid",app,None,beta)
        for app in [None,"one","two","three"]:
            result=await open_link(app,True)
            assert result["qr"]==result["url"]==url
            assert result["imports"]==dict(one="happ://add/"+url,two="v2raytun://import/"+url,three="incy://import/"+url)
        encrypt.assert_not_awaited()
        row["links_beta"]=True
        with pytest.raises(Invalid):
            await open_link("unknown",True)
        encoded="happ://crypt5/TEST"
        encrypt.return_value=app_links.AppLink(encoded,encoded,True,"crypt5")
        result=await open_link("one",True)
        assert result["url"]==result["qr"]==result["imports"]["one"]==encoded
        assert set(result["imports"])=={"one"}
        encrypt.return_value=app_links.AppLink(None,url,False,"plain")
        result=await open_link("one",True)
        assert not result["encrypted"] and result["url"]==result["qr"]==url


@qa
@pytest.mark.asyncio
async def test_preview_draws_only_copy_metadata_and_issue_local_tickets(pool):
    from tests import client_feed
    from datetime import UTC,datetime,timedelta
    for private in ("raffle_profiles","raffle_draw_entries","raffle_tickets","raffle_balances","orders","users"):
        assert private not in client_feed.PUBLIC_SQL
    uid,plan,sid,_=await setup(pool)
    mock=Preview()
    await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
    await pool.execute("UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=false,ticket_step=350")
    await pool.execute("""UPDATE plans SET base_tickets=1,price_tiers='{"1":"5","3":"15"}' WHERE id=$1""",plan)
    async def buy(kind,**values):
        p=checkout.Purchase(request_id=uuid4(),operation=kind,**values)
        order=await checkout.create(pool,uid,p,send=mock.invoice)
        assert (await mock.pay(pool,uid,order["id"]))["status"]=="confirmed"
        return order["id"]
    async def sync(*items):
        async with pool.acquire() as c,c.transaction():
            await client_feed.sync_draws(c,list(items))
            return await service.draws(c,uid)
    def metadata(step):
        return dict(started_at=(datetime.now(UTC)-timedelta(seconds=1)).isoformat(),
                    mode="grouped",name="QA",sort_by="user_id",step=step,numbers_visible=False)
    d=metadata(None)
    first=(await sync(d))["items"][0]
    assert first["active"] and not first["tickets"]
    try:
        oid=await buy("grant",plan_id=plan,tier=1)
        owned=await pool.fetchval("SELECT subscription_id FROM order_fulfillments WHERE order_id=$1",oid)
        await buy("renew",sid=owned)
        await buy("upgrade",sid=owned,tier=3)
        info=await sync(d)
        assert info["items"][0]["tickets"]==2 and info["carry"]==0
        d.update(stopped_at=datetime.now(UTC).isoformat())
        assert not (await sync(d))["items"][0]["numbers"]
        d["numbers_visible"]=True
        assert (await sync(d))["items"][0]["numbers"]==[1,2]
        next_draw=metadata(350)
        next_draw["started_at"]=datetime.now(UTC).isoformat()
        await sync(next_draw,d)
        await buy("grant",plan_id=plan,tier=1)
        info=await sync(next_draw,d)
        assert info["items"][0]["tickets"]==1 and info["carry"]==5 and info["remaining"]==345
        await pool.execute("UPDATE plans SET price_tiers='{\"1\":\"345\",\"3\":\"600\"}' WHERE id=$1",plan)
        await buy("grant",plan_id=plan,tier=1)
        info=await sync(next_draw,d)
        assert info["items"][0]["tickets"]==3 and info["carry"]==0
    finally:
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")

@qa
@pytest.mark.asyncio
async def test_device_metadata_and_scheduled_selection_use_opaque_keys(pool):
    uid,plan,sid,did=await setup(pool)
    token=await slots.link_for(pool,did)
    assert token
    first=sub_guard.fingerprint({"x-hwid":"client-primary","user-agent":"Happ/4.7.2",
        "x-device-model":"DESKTOP-L4J77RP_x86_64","x-device-os":"Windows","x-ver-os":"Windows 10"})
    second=sub_guard.fingerprint({"x-hwid":"client-second","x-client":"v2RayTun",
        "x-app-version":"3.10.15","x-device-os":"iOS","x-ver-os":"18.4"})
    async with pool.acquire() as c:
        for fp in (first,second):
            assert (await slots.admit(c,sid,token,fp))[0]==200
        record=(await service.access(c,uid))[0]
        a,b=record["devices"]
        assert (a["app"],a["app_version"],a["os"],a["os_version"])==("Happ","4.7.2","Windows","Windows 10")
        assert a["name"]==first["device_model"] and b["name"]=="" and b["app_version"]=="3.10.15"
        assert a["added_at"].utcoffset().total_seconds()==0 and a["seen"]>=a["added_at"]
        assert not any(key in a for key in ("hwid","hwid_hash","id","panel_email"))
        params=dict(tier=1,revision=record["revision"])
        for bad in ([],[a["key"],b["key"]],["not-owned"]):
            with pytest.raises(Invalid):
                await service.schedule(c,uid,sid,dict(params,keep=bad,request_id=uuid4()))
        await service.schedule(c,uid,sid,dict(params,keep=[b["key"]],request_id=uuid4()))
        updated=(await service.access(c,uid))[0]
        assert [x["keep"] for x in updated["devices"]]==[False,True]
        assert updated["tier"]==3 and updated["next_tier"]==1
        await service.schedule(c,uid,sid,dict(request_id=uuid4(),revision=updated["revision"]))
        single=await subscriptions.execute(c,uid=uid,operation="grant",plan_id=plan,tier=1,
                                           actor="qa",request_id=uuid4())
        await c.execute("UPDATE subscriptions SET sync_state='ready' WHERE id=$1",single["id"])
        record=next(x for x in await service.access(c,uid) if x["id"]==single["id"])
        assert (await slots.admit(c,single["id"],slots.link(single["id"],record["link_version"]),second))[0]==200
        only=next(x for x in await service.access(c,uid) if x["id"]==single["id"])["devices"][0]
        assert only["added_at"] and only["os_version"]=="18.4" and only["app_version"]=="3.10.15"

@pytest.mark.asyncio
async def test_real_client_never_serves_preview_controls(monkeypatch):
    from unittest.mock import MagicMock
    from api import client_app,public
    monkeypatch.setattr(public,"current_catalog",AsyncMock(return_value={}))
    monkeypatch.setattr(public,"published",AsyncMock(return_value={}))
    monkeypatch.setattr(auth,"session",AsyncMock(return_value=123))
    monkeypatch.setattr(config,"CABINET_BASE_URL","https://customer.invalid")
    for app,base in [(client_app.app,"https://customer.invalid"),(create_app(Preview()),Preview.base)]:
        monkeypatch.setattr(app.state,"db",MagicMock(),raising=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=base) as client:
            response=await client.get("/api/site?preview=true",headers={"X-Preview":"true"})
            payload=response.json()
            if app is client_app.app:
                assert payload["preview"] is False and "preview_labels" not in payload
                for path in ["/cabinet?preview=true","/assets/account.js","/assets/site.js"]:
                    content=await client.get(path)
                    assert content.status_code==200
                    for message in Preview.labels.values():
                        assert message not in content.text
                for action in ("preview-device","preview-pay"):
                    resp=await client.post("/api/"+action,json={},headers={"Origin":base,"X-Imperia":"1"})
                    assert resp.status_code==404
            else:
                assert payload["preview"] is True and payload["preview_labels"]==Preview.labels


def test_preview_payment_methods_only_substitute_empty_registry():
    from tests.client_feed import preview_methods
    assert len(preview_methods({"methods":[]})["methods"])==3
    for n in (1,2,3,4):
        methods=[dict(id=str(i),site=True,enabled=True) for i in range(n)]
        assert preview_methods({"methods":methods})["methods"]==methods
    assert preview_methods({"methods":[dict(enabled=False)]})["methods"]==[dict(enabled=False)]


@pytest.mark.parametrize("kind",["happ","incy","generic"])
def test_decoy_has_complete_json_without_real_routes(kind):
    import base64
    title="VPN Imperia · Доступ ограничен"
    with patch.object(ps,"title",side_effect=lambda key:title if key=="profile_title_stopped" else ""):
        resp=slot_json.limited_profile(kind,dict(sub_decoy="",slot_profile_hours=12))
    assert resp.status_code==200 and resp.headers["content-type"]=="application/json"
    assert int(resp.headers["content-length"])==len(resp.body)
    assert resp.headers["profile-update-interval"]=="12"
    profile,=json.loads(resp.body)
    block,=profile["outbounds"]
    assert block["protocol"]=="blackhole" and block["settings"]["response"]["type"]=="http"
    assert profile["routing"]["rules"]==[dict(type="field",network="tcp,udp",outboundTag=block["tag"])]
    assert isinstance(profile["inbounds"],list) and "burstObservatory" not in profile
    label=base64.b64decode(resp.headers["profile-title"].split(":")[1],validate=True).decode()
    assert label==("Доступ ограничен" if kind!="generic" else title)
    assert "announce" not in resp.headers
    if kind=="happ":
        assert resp.headers["subscription-ping-onopen-enabled"]=="0"


def test_incy_android_alias_preserves_precedence_and_validation():
    from starlette.datastructures import Headers
    headers={"X-Client":"INCY","X-Device-ID":"android-device","X-Device-OS":"Android",
             "X-Ver-Os":"14","X-Device-Model":"Pixel 9","X-App-Version":"2.8"}
    assert sub_guard.fingerprint(Headers(headers))==dict(hwid="android-device",device_os="Android",
        os_version="14",device_model="Pixel 9",app_name="INCY",app_version="2.8")
    assert sub_guard.fingerprint(Headers(dict(headers,**{"X-HWID":"primary"})))["hwid"]=="primary"
    assert not sub_guard.fingerprint(Headers(dict(headers,**{"X-HWID":"bad id"})))["hwid"]
    assert not sub_guard.fingerprint(Headers({"X-Device-ID":"other"}))["hwid"]


@qa
@pytest.mark.asyncio
async def test_optional_draw_name_and_history_period_policy(pool):
    from api.admin import raffles
    uid,plan,sid,_=await setup(pool)
    async with pool.acquire() as c:
        tx=c.transaction()
        await tx.start()
        try:
            await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
            await c.execute("UPDATE billing_settings SET raffle_enabled=true")
            for name in (None,"   ","Вечерний розыгрыш"):
                payload={"mode":"instant"}
                if name is not None:
                    payload.update(name=name,show_history_period=True)
                did=(await raffle.lifecycle(c,"qa","start",payload))["draw_id"]
                item=(await service.draws(c,uid))["items"][0]
                assert item["id"]==did and item["name"]==(name or "").strip() and item["started_at"]
                assert item["show_history_period"]==(name is not None)
                await raffle.lifecycle(c,"qa","stop",dict(draw_id=did))
                await raffle.lifecycle(c,"qa","history_period",dict(draw_id=did,show_history_period=False))
                assert (await raffles.draws(c,0,1))["items"][0]["show_history_period"] is False
                with pytest.raises(Invalid):
                    await raffle.lifecycle(c,"qa","history_period",dict(draw_id=did,show_history_period="false"))
            with pytest.raises(Invalid):
                await raffle.lifecycle(c,"qa","start",dict(mode="instant",name="A"*121))
            row=next(x for x in await service.access(c,uid) if x["id"]==sid)
            assert row["days"]==30 and int(row["price"])==350
        finally:
            await tx.rollback()
