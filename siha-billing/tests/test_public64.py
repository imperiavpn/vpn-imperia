"""Isolated checks. No external credentials, deliveries or payment calls."""
from decimal import Decimal
import asyncio
import json
import os
import time
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest

from api.client_app import create_app
from core import config, runtime_services as runtime, service_routes
from stores import checkout, payments, project_settings, star_rates, google_oidc
from stores.pricing import Invalid
from tests.test_client62 import pool, qa


def test_stars_exact_and_manual():
    method = dict(provider="stars", rate_mode="auto")
    rate = star_rates.resolve(method, Decimal("100"))
    assert star_rates.amount("26",rate)==21
    assert star_rates.amount("26.01",rate)==22
    assert star_rates.amount("0.01",rate)==1
    assert star_rates.amount("5",star_rates.resolve(method,None))==4
    manual=star_rates.resolve(dict(method,rate_mode="manual",rub_per_star="1.25"),Decimal("80"))
    assert star_rates.amount("5",manual)==4
    assert not star_rates.changed(Decimal(100),Decimal("96"),4)
    assert star_rates.changed(Decimal(100),Decimal("104.01"),4)
    assert star_rates.changed(Decimal(100),Decimal("95.99"),4)
    for k,v in (("threshold_pct","-1"),("star_usdt",0),("markup_pct",101),("rub_per_star","NaN")):
        with pytest.raises(Invalid):
            star_rates.settings({k:v})


def test_service_scopes_and_refresh(monkeypatch):
    monkeypatch.setenv("IMPERIA_RUNTIME_SERVICES","1")
    monkeypatch.delenv("IMPERIA_OWNER_DIR",raising=False)
    monkeypatch.setattr(runtime,"_last",time.monotonic())
    token=uuid4().hex
    profiles={k:dict(values={field:token for field in names},route="master_proxy") for k,names in runtime.FIELDS.items()}
    for unit in runtime.ROLES:
        values=runtime.project(profiles,unit)
        assert not {"git","cloudflare","support"} & values.keys()
        if unit in ("imperia-bot.service","imperia-notices.service"):
            assert not {"google","resend"} & values.keys()
            assert ("lava" in values)==(unit=="imperia-bot.service")
            assert ("platega" in values)==(unit=="imperia-bot.service")
        if unit!="imperia-billing.service":
            assert values["bot"]["values"]["BOT_TOKEN"]==token
    with pytest.raises(KeyError):
        runtime.project(profiles,"untrusted")
    monkeypatch.setattr(runtime,"_current",profiles)
    assert service_routes.route("google")=="master_proxy"
    with runtime.pin():
        monkeypatch.setattr(runtime,"_current",{})
        assert runtime.setting("BOT_TOKEN")==token
    assert not runtime.setting("BOT_TOKEN")
    with pytest.raises(ValueError):
        service_routes.route("google")
    monkeypatch.setattr(runtime,"_current",profiles)
    monkeypatch.setattr(runtime,"_last",time.monotonic()-100)
    assert not runtime.setting("BOT_TOKEN")


def test_lava_urls_and_key(monkeypatch):
    url="https://test.klac.website"
    key=uuid4().hex
    with patch.multiple(config,LAVA_SECRET_KEY=key,LAVA_SHOP_ID=uuid4().hex,
                        CABINET_BASE_URL=url,PAYMENT_WEBHOOK_BASE_URL=url,LAVA_BASE_URL="https://gateway.invalid"),\
         patch.object(project_settings,"values",return_value=dict(cabinet_url=url)):
        result=payments._prepare_invoice(user_id=1,amount=5,payload=str(uuid4()),description="QA",
              user_name=None,method={"code":"auto","provider":"lava"})
        raw=next(x for x in result if isinstance(x,str) and x.startswith("{"))
        body=json.loads(raw)
        assert body["hookUrl"]==url+"/api/payment/webhook/lava"
        assert body["successUrl"]==body["failUrl"]==url+"/cabinet"
        assert "includeService" not in body
        assert any(isinstance(x,dict) and x.get("Signature")==payments.lava_sign(raw,key) for x in result)


@pytest.mark.asyncio
async def test_public_hooks_require_signatures_not_browser_csrf(monkeypatch):
    app=create_app()
    app.state.db=object()
    hook=uuid4().hex
    merchant=uuid4().hex
    rest=uuid4().hex
    key=uuid4().hex
    with patch.multiple(config,LAVA_WEBHOOK_SECRET=hook,LAVA_SECRET_KEY=rest,
                        PLATEGA_MERCHANT_ID=merchant,PLATEGA_API_KEY=key),\
         patch.object(checkout,"providers_enabled",return_value=True),\
         patch.object(payments,"journal_webhook",AsyncMock()),patch.object(checkout,"settle",AsyncMock()) as settle:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://test.klac.website") as c:
            for provider in ("lava","platega"):
                url="/api/payment/webhook/"+provider
                raw=json.dumps(dict(status="success" if provider=="lava" else "CONFIRMED",
                    id=str(uuid4()),amount="100",currency="RUB"),indent=2)
                headers=({"Signature":payments.lava_sign(raw,hook)} if provider=="lava" else
                         {"X-MerchantId":merchant,"X-Secret":key})
                settle.reset_mock()
                settle.side_effect=None
                assert (await c.post(url,content=raw)).status_code==401
                if provider=="lava":
                    assert (await c.post(url,content=raw,headers={"Signature":payments.lava_sign(raw,rest)})).status_code==401
                    assert (await c.post(url,content=raw+" ",headers=headers)).status_code==401
                assert (await c.post(url,content=b"X"*65537)).status_code==413
                settle.assert_not_awaited()
                assert (await c.post(url,content=raw,headers=headers)).status_code==200
                settle.assert_awaited_once()
                settle.side_effect=RuntimeError()
                assert (await c.post(url,content=raw,headers=headers)).status_code==503
            for path in ("/api/purchase","/api/payment/webhook/other","/api/payment/webhook/lava/"):
                assert (await c.post(path,json={})).status_code==403
            assert (await c.get("/preview/bot")).status_code==404


@qa
@pytest.mark.asyncio
async def test_arq_rates_and_channels(pool,monkeypatch):
    from core import rapira
    quotes=AsyncMock(side_effect=[100,104,None,105])
    monkeypatch.setattr(rapira,"get_usdt_rub_rate",quotes)
    before=(await project_settings.read(pool))["payments"]
    row=dict(id="stars",provider="stars",title="Stars",code="xtr",site=False,bot=True,
             enabled=True,**star_rates.DEFAULT)
    methods=[row,dict(id="lava",provider="lava",code="auto",title="LAVA",site=True,bot=True,mini=False,enabled=True)]
    saved=await project_settings.save(pool,"payments",dict(revision=before["revision"],data={"methods":methods}),"qa")
    try:
        await pool.execute("UPDATE telegram_star_rates SET applied=NULL,latest=NULL")
        assert await star_rates.refresh(pool)
        assert not await star_rates.refresh(pool)
        s=await star_rates.status(pool)
        assert Decimal(s["latest"])==104 and Decimal(s["applied"])==100
        assert not await star_rates.refresh(pool)
        assert Decimal((await star_rates.status(pool))["applied"])==100
        assert await star_rates.refresh(pool)
        assert Decimal((await star_rates.status(pool))["applied"])==105
        site=await checkout.available_methods(pool,"site")
        tg=await checkout.available_methods(pool,"bot")
        assert [x["provider"] for x in site]==["lava"]
        assert [x["provider"] for x in tg]==["stars","lava"]
        assert [x["provider"] for x in await checkout.available_methods(pool,"mini")]==["stars"]
        assert Decimal(tg[0]["rub_per_star"])==Decimal("1.3")
    finally:
        await project_settings.save(pool,"payments",dict(revision=saved["revision"],data=before["data"]),"qa")


@pytest.mark.asyncio
async def test_payment_flags_by_channel():
    from types import SimpleNamespace
    import itertools
    for flags in itertools.product((False,True),repeat=3):
        selections=dict(zip(("site","bot","mini"),flags))
        rows=[dict(id=k,provider=k,title=k,code=code,enabled=True,**selections)
              for k,code in (("stars","xtr"),("platega","11"),("lava","card"))]
        verified=project_settings.validate_payments({"methods":rows})["methods"]
        c=SimpleNamespace(fetchval=AsyncMock(return_value=Decimal(90)))
        for channel,enabled in selections.items():
            c.fetch=AsyncMock(return_value=[dict(settings=json.dumps(m)) for m in verified if m[channel]])
            choices=await checkout.available_methods(c,channel)
            assert [x["id"] for x in choices]==(["stars","platega","lava"] if enabled else [])
            assert c.fetch.await_args.args[1]==channel
        with pytest.raises(Invalid):
            await checkout.available_methods(c,"unknown")


@qa
@pytest.mark.asyncio
async def test_browser_payer_without_telegram_and_mini_external(pool,monkeypatch):
    from bot import stars
    from stores import customer
    from tests.test_client62 import setup
    from types import SimpleNamespace as NS
    buyer,plan,_,_=await setup(pool)
    before=(await project_settings.read(pool))["payments"]
    items=[dict(id="web-stars",provider="stars",title="Stars",code="xtr",enabled=True,site=True,bot=False,mini=False,
                rate_mode="manual",rub_per_star="2"),
           dict(id="mini-lava",provider="lava",title="LAVA",code="card",site=False,bot=False,mini=True),
           dict(id="bot-card",provider="platega",title="Card",code="11",site=False,bot=True,mini=False)]
    saved=await project_settings.save(pool,"payments",dict(revision=before["revision"],data={"methods":items}),"qa")
    try:
        monkeypatch.setattr(checkout,"providers_enabled",lambda:True)
        bot=AsyncMock()
        bot.create_invoice_link.return_value="https://t.me/$test"
        monkeypatch.setattr(stars.tg_session,"make_bot",AsyncMock(return_value=bot))
        monkeypatch.setattr(config,"BOT_TOKEN",uuid4().hex)
        mock=AsyncMock(return_value={"url":"https://gateway.invalid/pay","transactionId":str(uuid4())})
        monkeypatch.setattr(payments,"_create_payment_call",mock)
        for channel,mid in (("site","web-stars"),("mini","mini-lava"),("bot","bot-card")):
            p=checkout.Purchase(request_id=uuid4(),plan_id=plan,tier=3,operation="grant",method=mid)
            async with pool.acquire() as c:
                q=await customer.quote(c,buyer,p,channel)
            assert [m["id"] for m in q["methods"]]==[mid]
            other="mini" if channel=="site" else "site"
            with pytest.raises(Invalid):
                await customer.purchase(pool,buyer,p,q["stamp"],channel=other)
            mock.return_value={"url":"https://gateway.invalid/pay","transactionId":str(uuid4())}
            order=await customer.purchase(pool,buyer,p,q["stamp"],channel=channel)
            assert order["status"]=="pending" and order["payment_url"]
            assert (await checkout.read(pool,buyer,order["id"],channel=other))["payment_url"] is None
            if channel=="site":
                assert order["provider"]=="stars"
                assert bot.create_invoice_link.await_args.kwargs["prices"][0].amount==175
                a=NS(invoice_payload=str(order["id"]),total_amount=175,id=uuid4().hex,currency="XTR",
                     from_user=NS(id=611),telegram_payment_charge_id=uuid4().hex)
                assert await stars.approve(pool,a)
                a.from_user.id=612
                assert not await stars.approve(pool,a)
                with pytest.raises(Invalid):
                    await stars.paid(pool,612,a)
                assert await stars.paid(pool,611,a)=="confirmed"
                assert await pool.fetchval("SELECT tg_id FROM users WHERE user_id=$1",buyer) is None
            else:
                assert mock.await_args.kwargs["method"]["id"]==mid
        bot.create_invoice_link.assert_awaited_once()
        bot.session.close.assert_awaited_once()
    finally:
        await project_settings.save(pool,"payments",dict(revision=saved["revision"],data=before["data"]),"qa")


def test_bot_subscription_copy():
    from datetime import datetime, timezone, timedelta
    from bot.imperial import subscription_summary
    now=datetime.now(timezone.utc)
    one=dict(access="FULL",paid_until=now+timedelta(days=30),until_at=None,devices=[],tier=3)
    assert "Осталось 30 дн." in subscription_summary([one,dict(access="expired")],now)
    assert "Осталось 30 дн." in subscription_summary([dict(one,until_at=now+timedelta(days=37))],now)
    life=dict(one,access="LIFELINE",paid_until=now-timedelta(days=1))
    assert "Без ограничения срока" in subscription_summary([life],now)
    assert "Осталось 6 дн." in subscription_summary([dict(life,until_at=now+timedelta(days=6))],now)
    for count,label in [(2,"подписки"),(4,"подписки"),(5,"подписок"),(11,"подписок"),(21,"подписка")]:
        assert subscription_summary([one]*count,now)==f"{count} {label}"


@pytest.mark.parametrize("name,ver,label",[
    ("Windows","10_10.0.19045","Windows 10"),
    ("Windows 11","Windows 11 build 22621","Windows 11"),
    ("iOS","18.4","iOS 18"),("Android 15","15.0.1","Android 15"),
    ("macOS","15.2 (build 24C101)","macOS 15")])
def test_device_os_label(name,ver,label):
    from stores.customer import os_label
    assert os_label(name,ver)==label


def test_bot_prices_and_periods():
    from bot import imperial as ui
    offers=[dict(id=i,duration_days=d,price_tiers={"2":price}) for i,(d,price) in
            enumerate(((31,"350.00"),(92,"950.00"),(184,"1800.00"),(366,"3300.00")))]
    assert [ui.buy_title(p,offers) for p in offers]==[
        "Купить на 1 месяц","Купить на 3 месяца (-10%)","Купить на 6 месяцев (-14%)","Купить на 12 месяцев (-21%)"]
    assert ui.buy_button(offers[1],offers).text=="Купить на 3 месяца (-10%) · от 950 ₽"
    assert ui.buy_button(dict(offers[0],price_tiers={"4":"600","2":"350"}),offers).text=="Купить на 1 месяц · от 350 ₽"
    assert ui.rub("1200.00")=="1 200 ₽" and ui.rub("1200.10")=="1 200,10 ₽"
    assert ui.tier_screen(offers[0],offers,[("4","650.00")],{}).rows[0][0].text=="4 устр. · 650 ₽ (163 ₽ за 1 устр./мес)"
    tiers=ui.tier_screen(offers[1],offers,[("2","950")],{})
    assert tiers.rows[0][0].text=="2 устр. · 950 ₽ (158 ₽ за 1 устр./мес)"
    assert tiers.caption=="Купить на 3 месяца\nВыберите количество устройств."


@pytest.mark.asyncio
async def test_mini_documents_and_auto_import(monkeypatch):
    from types import SimpleNamespace
    from stores import customer
    app=create_app()
    app.state.db=AsyncMock()
    app.state.db.fetchval.return_value="device"
    app.state.guard=SimpleNamespace(verify=lambda t:(1,1) if t=="ok" else None,allowed=AsyncMock(return_value=True))
    monkeypatch.setattr(config,"CABINET_BASE_URL","https://customer.invalid")
    monkeypatch.setattr(project_settings,"values",lambda:{"brand_name":"Example","description":"Example"})
    apps={k:{"encoder":k} for k in customer.IMPORT_PREFIX}
    monkeypatch.setattr(project_settings,"current",lambda key:dict(apps=apps,os_layout={"pc":[{"app":k} for k in apps]}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://customer.invalid") as client:
        for path in ("/","/terms","/privacy","/cabinet","/login"):
            r=await client.get(path)
            assert r.status_code==200 and "x-frame-options" not in r.headers
            assert "frame-ancestors 'self' https://web.telegram.org https://webk.telegram.org https://webz.telegram.org;" in r.headers["content-security-policy"]
        for path in ("/admin","/preview/bot","/connect/nope/ok","/connect/incy/expired"):
            r=await client.get(path)
            assert r.status_code==404 and r.headers["x-frame-options"]=="DENY"
            assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        for key,prefix in {"happ":"happ://add/","incy":"incy://import/","v2raytun":"v2raytun://import/"}.items():
            for path in ("/app/","/connect/"):
                r=await client.get(path+key+"/ok",follow_redirects=False)
                assert r.status_code==302 and r.content==b""
                assert r.headers["location"]==prefix+"https://customer.invalid/sub/ok"
                assert r.headers["cache-control"]=="no-store" and r.headers["content-length"]=="0"
                assert "text/html" not in r.headers.get("content-type","")
        assert (await client.get("/app/happ/expired")).status_code==404
        assert (await client.get("/app/unknown/ok")).status_code==404
        assert (await client.get("/connect/ok")).status_code==200


def _test_method(**values):
    return dict(dict(id="local-test",title="Тестовая оплата",provider="test",code="test",
                     enabled=True,site=True,bot=True,mini=True,telegram_ids=[],account_ids=[]),**values)


def test_allowlist_validation_exact_bigints_and_no_legacy_exposure():
    def validate(**kw):
        return project_settings.validate_payments({"methods":[_test_method(**kw)]})["methods"][0]
    assert validate(account_ids=" 123, 123\n9007199254740993 ")["account_ids"]==["123","9007199254740993"]
    for bad in ["-3","*",[True],["0"],"9223372036854775808","1 2","123abc","1.1","1e5",[123]]:
        with pytest.raises(project_settings.Invalid):
            validate(telegram_ids=bad)
    assert not payments.parse_methods([validate()])


@qa
@pytest.mark.asyncio
async def test_allowlisted_payment_grant_renewal_rewards_notification_and_revocation(pool,monkeypatch):
    from uuid import UUID
    from tests.test_client62 import setup,Preview,auth,raffle
    from stores import customer
    from bot import imperial
    from api.admin import dashboard
    from types import SimpleNamespace
    from datetime import timezone
    monkeypatch.setattr(dashboard,"_is_authed",lambda request:True)
    monkeypatch.setattr(dashboard,"browser_zone",AsyncMock(return_value=(timezone.utc,{"effective_tz":"UTC"})))
    req=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=pool)))
    async def revenue():
        summary=await dashboard.api_dashboard(req)
        charts=await dashboard.api_dashboard_charts(req)
        return summary["income"],charts["topups_by_day"],sum(r["value"] for r in charts["top5_by_topup"])
    uid,plan,_,_=await setup(pool)
    stranger=uid+1
    tg=uid+10**10
    async with pool.acquire() as c,c.transaction():
        await c.execute("UPDATE users SET tg_id=$1,invited_by=$2 WHERE user_id=$3",tg,stranger,uid)
        await c.execute("INSERT INTO telegram_chats(tg_id) VALUES($1)",tg)
        await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await c.execute("UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=false,referral_enabled=true")
        await c.execute("UPDATE plans SET base_tickets=1 WHERE id=$1",plan)
        await raffle.lifecycle(c,"qa","start",{"mode":"instant"})
    original=(await project_settings.read(pool))["payments"]
    async def publish(data):
        rev=(await project_settings.read(pool))["payments"]["revision"]
        await project_settings.save(pool,"payments",dict(revision=rev,data=data),"qa")
    async def allow(**kw):
        await publish({"methods":[_test_method(**kw)]})
    mock=Preview()
    app=create_app(mock)
    app.state.db=pool
    login=AsyncMock(return_value=uid)
    monkeypatch.setattr(auth,"session",login)
    monkeypatch.setattr(checkout,"providers_enabled",lambda:True)
    gateway=AsyncMock(side_effect=AssertionError("unexpected external call"))
    monkeypatch.setattr(payments,"_create_payment_call",gateway)
    intent=dict(request_id=str(uuid4()),operation="grant",plan_id=plan,tier=1)
    chosen=dict(intent,method="local-test")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=mock.base,
                headers={"Origin":mock.base,"X-Imperia":"1"}) as client:
            async def quote():
                response=await client.post("/api/quote",json={"intent":intent})
                response.raise_for_status()
                return response.json()
            async def buy(stamp):
                return await client.post("/api/purchase",json={"intent":chosen,"stamp":stamp})
            await allow()
            assert not (await quote())["methods"]
            assert (await buy("forged")).status_code==403
            await allow(account_ids=[str(uid)])
            q=await quote()
            assert q["methods"]==[dict(id="local-test",title="Тестовая оплата",kind="test")]
            login.return_value=stranger
            assert not (await quote())["methods"]
            assert (await buy(q["stamp"])).status_code==403
            assert (await client.post("/api/purchase",json={"intent":chosen})).status_code==403
            async with pool.acquire() as c:
                for ch in ("site","mini","bot"):
                    assert not await checkout.available_methods(c,ch,stranger)
            login.return_value=uid
            await allow(telegram_ids=[str(uid)],account_ids=[str(tg)])
            assert not (await quote())["methods"]  # never mix ID namespaces
            assert (await buy(q["stamp"])).status_code==403
            await allow(account_ids=[str(uid)])
            before=(await pool.fetchval("SELECT count(*) FROM orders WHERE user_id=$1",uid))
            with patch.object(checkout.subs,"execute",AsyncMock(side_effect=RuntimeError)):
                with pytest.raises(RuntimeError):
                    await customer.purchase(pool,uid,checkout.Purchase(**chosen),q["stamp"])
            assert await pool.fetchval("SELECT count(*) FROM orders WHERE user_id=$1",uid)==before
            income=await revenue()
            first,repeat=await asyncio.gather(buy(q["stamp"]),buy(q["stamp"]))
            assert first.status_code==repeat.status_code==200 and first.json()==repeat.json()
            order=first.json()
            assert order["provider"]=="test" and order["status"]=="confirmed" and not order["payment_url"]
            oid=UUID(order["id"])
            sid=await pool.fetchval("SELECT subscription_id FROM order_fulfillments WHERE order_id=$1",oid)
            assert sid and await pool.fetchval("SELECT device_id FROM subscriptions WHERE id=$1",sid)
            until=await pool.fetchval("SELECT paid_until FROM subscriptions WHERE id=$1",sid)
            await allow(telegram_ids=[str(tg)],mini=False)
            async with pool.acquire() as c:
                assert not await checkout.available_methods(c,"mini",uid)
                assert len(await checkout.available_methods(c,"bot",uid))==1
                assert not await payments.user_has_paid(c,uid)
            p=checkout.Purchase(request_id=uuid4(),operation="renew",sid=sid,tier=1)
            bill=await imperial.quote(pool,uid,tg,p)
            assert bill.rows[0][0].text=="Тестовая оплата"
            await allow(telegram_ids=[])
            with pytest.raises(checkout.MethodForbidden):
                await imperial.pay(pool,AsyncMock(),uid,tg,p.request_id.hex,0)
            await allow(telegram_ids=[str(tg)])
            await imperial.pay(pool,AsyncMock(),uid,tg,p.request_id.hex,0)
            assert await pool.fetchval("SELECT paid_until>$2 FROM subscriptions WHERE id=$1",sid,until)
            assert await pool.fetchval("""SELECT count(*) FROM orders o JOIN payments p ON p.id=o.payment_id
                WHERE o.user_id=$1 AND o.provider='test' AND p.provider='test' AND p.status='confirmed'""",uid)==2
            assert await pool.fetchval("SELECT count(*) FROM telegram_notices WHERE tg_id=$1 AND kind='paid'",tg)==2
            assert await pool.fetchval("""SELECT count(*) FROM raffle_tickets t JOIN orders o ON o.id=t.order_id
                WHERE o.user_id=$1""",uid)==2
            assert not await pool.fetchval("""SELECT count(*) FROM referral_ledger l JOIN orders o ON o.id=l.order_id
                WHERE o.user_id=$1""",uid)
            from workers import telegram_notices as notices
            monkeypatch.setattr(project_settings,"values",lambda:dict(cabinet_url="https://cabinet.invalid"))
            notify=AsyncMock()
            for _ in range(2):
                await notices.deliver(pool,notify)
            sent=[args.args[1] for args in notify.await_args_list if args.args[0]==tg]
            assert len(sent)==2 and all("без списания" in t and "Билетов начислено: 1" in t for t in sent)
            assert "оформлена" in sent[0] and "продлена" in sent[1]
            assert all(f"<code>https://cabinet.invalid/sub/s{sid}." in t and "Действует до " in t for t in sent)
            assert all("Устройств: 1" in t and "Заказ № " in t and "Тестовая оплата" in t for t in sent)
            assert income==await revenue()
            gateway.assert_not_awaited()
    finally:
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await publish(original["data"])
