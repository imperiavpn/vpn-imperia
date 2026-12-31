"""Run only on the disposable localhost PostgreSQL copy. Providers and delivery are fakes."""
import asyncio
import csv
from datetime import datetime,UTC,timedelta
from decimal import Decimal
import io
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch,AsyncMock
from uuid import uuid4,UUID
from zipfile import ZipFile
from xml.etree import ElementTree

import asyncpg
from core import db
from stores import billing_schema,checkout as b,raffle as r,raffle_fraud as f,raffle_export,tariffs
from stores.pricing import Invalid
from workers import billing_service as w


async def fake(**kw):
    return {"url":"https://qa.invalid/invoice","transactionId":kw["payload"]}


@unittest.skipUnless(os.getenv("DB_NAME")=="imperia_terms_test" and os.getenv("TERMS_QA")=="1","requires a disposable DB")
class Commercial(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p=p=await db.create_pool(min_size=1,max_size=10)
        self.addAsyncCleanup(p.close)
        self.assertEqual(await p.fetchval("SELECT current_database()"),"imperia_terms_test")
        self.assertEqual(b.providers_enabled(),False)
        self.uid=uid=uuid4().int%1000000000+10000000
        self.other=uid+1
        self.phone="+79"+str(uid).zfill(9)
        async with p.acquire() as c,c.transaction():
            await billing_schema.migrate(c)
            await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
            await c.execute("UPDATE billing_outbox SET state='skipped' WHERE state='pending'")
            await c.execute("UPDATE orders SET next_check=NULL WHERE next_check IS NOT NULL")
            await c.execute("""UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=true,
                ticket_step=100,referral_enabled=true,allow_referral_spend=true,block_spend_during_draw=false,
                first_bonus=50,first_threshold=100,referral_percent=10,partner_percent=10,blacklist_action='block_raffle'""")
            await c.execute("""INSERT INTO users(user_id,tg_id,invited_by)
                VALUES($1,$1,$2),($2,$2,NULL)""",uid,self.other)
            pool=await c.fetchval("SELECT pool_id FROM pool_servers LIMIT 1")
            self.plan=(await tariffs.save(c,tariffs.Plan(name="qa"+str(uid),is_active=True,duration_days=30,
                 tiers=[dict(devices=1,price='150'),dict(devices=3,price='300')],base_tickets=5,pool_ids=[pool])))["id"]
            await f.save_phone(c,uid,self.phone,"qa")

    async def make(self,uid=None,**kw):
        req=dict(operation="grant",plan_id=self.plan,tier=1,request_id=uuid4())
        sender=kw.pop('send',fake)
        req.update(kw)
        return await b.create(self.p,uid or self.uid,b.Purchase(**req),send=sender)

    async def pay(self,order,status="confirmed"):
        return await b.settle(self.p,"platega",status,order["external"],tx=str(order["id"]))

    async def act(self,action,**kw):
        async with self.p.acquire() as c,c.transaction():
            if action=="start":
                return await r.lifecycle(c,"qa",action,dict(name="Тест",mode="instant")|kw)
            return await r.lifecycle(c,"qa",action,kw)

    async def test_db_first_duplicate_and_parallel_webhooks(self):
        async def send(**kw):
            self.assertEqual(await self.p.fetchval("""SELECT count(*) FROM orders o JOIN payments p ON p.id=o.payment_id
                      WHERE o.id=$1 AND o.status='creating' AND p.status='creating'""",UUID(kw["payload"])),1)
            return await fake(**kw)
        d=await self.act("start")
        sender=AsyncMock(side_effect=send)
        key=uuid4()
        group=await asyncio.gather(*(self.make(request_id=key,send=sender) for _ in range(6)))
        self.assertEqual(sender.await_count,1)
        self.assertEqual(len({o["id"] for o in group}),1)
        order=group[0]
        await asyncio.gather(*(self.pay(order) for _ in range(8)))
        self.assertEqual(await self.p.fetchval("SELECT count(*) FROM order_fulfillments WHERE order_id=$1",order["id"]),1)
        self.assertEqual(await self.p.fetchval("SELECT array_agg(number ORDER BY number) FROM raffle_tickets WHERE draw_id=$1",d['draw_id']),list(range(1,7)))
        self.assertEqual(await self.p.fetchval("SELECT available FROM referral_balances WHERE user_id=$1",self.other),65)

    async def test_lost_response_and_db_failure(self):
        key=uuid4()
        order=await self.make(request_id=key,send=AsyncMock(side_effect=TimeoutError()))
        self.assertEqual(order["status"],"unknown")
        resend=AsyncMock()
        await self.make(request_id=key,send=resend)
        resend.assert_not_awaited()
        data=dict(id=str(uuid4()),payload=str(order["id"]),amount="150.00",currency="RUB",status="CONFIRMED")
        async def callback():
            return await b.callback(self.p,"platega",json.dumps(data).encode(),{})
        with patch.object(b,"providers_enabled",return_value=True),patch.object(b.payments,"verify_callback_headers",return_value=True),patch.object(b.payments,"journal_webhook",AsyncMock()):
            with patch.object(b.subs,"execute",AsyncMock(side_effect=RuntimeError())):
                self.assertEqual(await callback(),503)
            self.assertEqual(await self.p.fetchval("SELECT status FROM orders WHERE id=$1",order["id"]),"unknown")
            self.assertEqual(await callback(),200)
            self.assertEqual(await callback(),200)
            data["amount"]="999"
            self.assertEqual(await callback(),503)
            data["payload"]=str(uuid4())
            self.assertEqual(await callback(),503)
        self.assertEqual(await self.p.fetchval("SELECT count(*) FROM subscriptions WHERE user_id=$1",self.uid),1)

    async def test_wallet_holds_expire_and_spend(self):
        p=self.p
        await p.execute("INSERT INTO referral_balances(user_id,available) VALUES($1,150)",self.uid)
        results=await asyncio.gather(self.make(referral=100),self.make(referral=100),return_exceptions=True)
        self.assertEqual(sum(isinstance(x,Invalid) for x in results),1)
        o=next(x for x in results if isinstance(x,dict))
        self.assertEqual(o["external"],50)
        self.assertEqual(await p.fetchval("SELECT reserved FROM referral_balances WHERE user_id=$1",self.uid),100)
        await p.execute("UPDATE orders SET created_at=now()-interval '2 hours',expires_at=now()-interval '1 hour' WHERE id=$1",o["id"])
        await w.reconcile(p,lookup=AsyncMock())
        self.assertEqual(await p.fetchval("SELECT available FROM referral_balances WHERE user_id=$1",self.uid),150)
        await self.act("start")
        await p.execute("UPDATE billing_settings SET block_spend_during_draw=true")
        with self.assertRaises(Invalid):
            await self.make(referral=1)
        await p.execute("UPDATE billing_settings SET block_spend_during_draw=false")
        full=await self.make(referral=150)
        self.assertEqual(full["status"],"confirmed")
        self.assertEqual(await p.fetchval("SELECT count(*) FROM raffle_draw_entries WHERE order_id=$1",full["id"]),0)
        self.assertEqual(await p.fetchval("SELECT available+reserved FROM referral_balances WHERE user_id=$1",self.uid),0)

    async def test_gap_preview_repeat_and_no_reuse(self):
        a=await self.act("start")
        old=await self.make()
        await self.pay(old)
        await self.act("stop",**a)
        gap=await self.make()
        await self.pay(gap)
        self.assertEqual(await self.p.fetchval("SELECT amount FROM raffle_balances WHERE user_id=$1",self.uid),50)
        self.assertFalse(await self.p.fetchval("SELECT 1 FROM raffle_draw_entries WHERE order_id=$1",gap['id']))
        new=await self.act("start")
        await self.pay(await self.make())
        preview=await self.act("preview",**new)
        self.assertEqual((preview["users"],preview["orders"],preview["tickets"]),(1,1,6))
        await self.act("catchup",digest=preview["digest"],**new)
        self.assertEqual((await self.act("preview",**new))["orders"],0)
        with self.assertRaises(Invalid):
            await self.act("catchup",digest=preview["digest"],**new)
        self.assertEqual(await self.p.fetchval("SELECT count(*) FROM raffle_tickets WHERE draw_id=$1",a['draw_id']),6)
        with self.assertRaises(asyncpg.RaiseError):
            await self.p.execute("UPDATE raffle_draw_entries SET draw_id=$1 WHERE order_id=$2",new['draw_id'],old['id'])

    async def test_four_purchases_are_not_four_gap_orders(self):
        await self.p.execute("UPDATE billing_settings SET accumulate_tickets=false WHERE id=1")
        await self.p.execute("UPDATE plans SET base_tickets=1 WHERE id=$1",self.plan)
        for _ in range(3):
            await self.pay(await self.make())
        first=await self.act("start")
        await self.pay(await self.make())
        await self.act("stop",**first)
        second=await self.act("start")
        self.assertEqual(await self.p.fetchval("""
            SELECT count(*) FROM orders WHERE user_id=$1 AND status='confirmed' AND terms->>'tickets'='1'
        """,self.uid),4)
        self.assertEqual(await self.p.fetchval("""
            SELECT count(*) FROM raffle_draw_entries e JOIN raffle_tickets t USING(order_id)
            WHERE e.user_id=$1 AND e.source='payment' AND t.draw_id=$2
        """,self.uid,first["draw_id"]),1)
        self.assertEqual((await self.act("preview",**second))["orders"],0)
        await self.act("stop",**second)
        for _ in range(4):
            await self.pay(await self.make())
        third=await self.act("start")
        check=await self.act("preview",**third)
        self.assertEqual((check["users"],check["orders"],check["tickets"]),(1,4,4))
        await self.act("catchup",digest=check["digest"],**third)
        self.assertEqual(await self.p.fetchval("""
            SELECT count(*) FROM raffle_draw_entries e JOIN raffle_tickets t USING(order_id)
            WHERE e.user_id=$1 AND e.source='catchup' AND t.draw_id=$2
        """,self.uid,third["draw_id"]),4)
        self.assertEqual((await self.act("preview",**third))["tickets"],0)

    async def test_deadline_and_manual_stop(self):
        d=await self.act("start",scheduled_end_at=(datetime.now(UTC)+timedelta(days=1)).isoformat())
        await self.act("schedule",**d,scheduled_end_at=None)
        self.assertIsNone(await self.p.fetchval("SELECT scheduled_end_at FROM raffle_draws WHERE id=$1",d["draw_id"]))
        await self.act("schedule",**d,scheduled_end_at=(datetime.now(UTC)+timedelta(milliseconds=120)).isoformat())
        await asyncio.sleep(.2)
        await self.pay(await self.make())
        self.assertTrue(await self.p.fetchval("SELECT stopped_at=scheduled_end_at FROM raffle_draws WHERE id=$1",d['draw_id']))
        self.assertFalse(await self.p.fetchval("SELECT 1 FROM raffle_tickets WHERE draw_id=$1",d["draw_id"]))
        d=await self.act("start",scheduled_end_at=(datetime.now(UTC)+timedelta(milliseconds=120)).isoformat())
        await asyncio.sleep(.2)
        await asyncio.gather(w.close_due(self.p),w.close_due(self.p))
        self.assertIsNotNone(await self.p.fetchval("SELECT finalized_at FROM raffle_draws WHERE id=$1",d['draw_id']))
        await self.act("stop",**d)

    async def test_grouped_visibility_export_and_delivery(self):
        p=self.p
        d=await self.act("start",mode="grouped",sort_by="phone")
        async with p.acquire() as c,c.transaction():
            await f.save_phone(c,self.other,self.phone,"qa")
        for u in (self.other,self.uid,self.other):
            await self.pay(await self.make(uid=u))
        await self.act("stop",sort_by="phone",**d)
        self.assertIsNone((await b.customer(p,self.uid))["draws"][0]["numbers"])
        rows=await p.fetch("""SELECT t.*,e.user_id,e.phone FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
                              WHERE t.draw_id=$1 ORDER BY t.number""",d['draw_id'])
        self.assertEqual([x["user_id"] for x in rows],sorted(x["user_id"] for x in rows))
        for header in (True,False):
            records=list(csv.reader(io.StringIO(raffle_export.build(rows,header,"csv").decode("utf-8-sig")),delimiter=';'))
            self.assertEqual([int(x[0]) for x in records[int(header):]],list(range(1,len(rows)+1)))
            with ZipFile(io.BytesIO(raffle_export.build(rows,header,"xlsx"))) as z:
                sheet=ElementTree.fromstring(z.read("xl/worksheets/sheet1.xml"))
                self.assertEqual(len(sheet[0]),len(rows)+int(header))
                self.assertEqual(sheet[0][int(header)][0][0][0].text,"1")
        self.assertFalse(await p.fetchval("SELECT 1 FROM billing_outbox WHERE draw_id=$1",d["draw_id"]))
        await self.act("visible",visible=True,**d)
        self.assertTrue((await b.customer(p,self.uid))["draws"][0]["numbers"])
        await self.act("visible",visible=False,**d)
        with patch.object(w,"delivery_enabled",return_value=True):
            await w.heartbeat(p)
        with self.assertRaises(Invalid):
            await self.act("notify",**d)
        self.assertEqual((await self.act("notify",**d,confirmed=True))["queued"],2)
        self.assertEqual((await self.act("notify",**d,confirmed=True))["queued"],0)
        calls=[]
        async def send(chat,text):
            calls.append(chat)
            if chat==self.uid:
                raise TimeoutError
        await asyncio.gather(w.dispatch(p,send=send),w.dispatch(p,send=send))
        self.assertEqual(sorted(calls),[self.uid,self.other])
        self.assertEqual(await w.dispatch(p,send=send),[])
        self.assertIsNone((await b.customer(p,self.uid))["draws"][0]["numbers"])
        self.assertEqual(await p.fetchval("SELECT count(*) FROM billing_outbox WHERE draw_id=$1 AND state='uncertain'",d["draw_id"]),1)
        await w.heartbeat(p)

    async def test_reversal_alert_history_and_blacklist(self):
        p=self.p
        d=await self.act("start")
        o=await self.make()
        await self.pay(o)
        await self.act("stop",**d)
        async with p.acquire() as c,c.transaction():
            await f.save_phone(c,self.uid,"+79000000011","qa")
            await f.save_phone(c,self.other,self.phone,"qa")
        await self.pay(o,"chargebacked")
        await self.pay(o,"refunded")
        data=await f.records(p,"alerts","",0,200)
        a=next(x for x in data["items"] if x["order_id"]==o["id"])
        self.assertTrue(a["urgent"])
        self.assertEqual(len(a["accounts"]),2)
        self.assertEqual(len(a["tickets"]),6)
        self.assertEqual(await p.fetchval("SELECT available FROM referral_balances WHERE user_id=$1",self.other),0)
        async with p.acquire() as c,c.transaction():
            with patch("stores.chargeback._invalidate_user_devices_cache",AsyncMock()):
                await f.review(c,"qa","both",dict(alert_id=a["id"],user_id=self.other))
            self.assertTrue(await c.fetchval("SELECT is_chargeback_banned FROM users WHERE user_id=$1",self.other))
            await f.review(c,"qa","resolve",dict(alert_id=a["id"]))
            for mode in ("block_raffle_and_reject_phone","flag_for_ban","block_raffle"):
                await c.execute("UPDATE billing_settings SET blacklist_action=$1",mode)
                res=await f.save_phone(c,self.uid,self.phone,"test")
                self.assertEqual(res["saved"],mode!="block_raffle_and_reject_phone")
                self.assertTrue(res["restricted"])
            self.assertEqual(await c.fetchval("SELECT count(*) FROM raffle_alerts WHERE phone=$1 AND event='blacklist_attempt'",self.phone),3)
        await self.act("start")
        denied=await self.make()
        await self.pay(denied)
        self.assertFalse(await p.fetchval("SELECT 1 FROM raffle_draw_entries WHERE order_id=$1",denied["id"]))

    async def test_partner_no_double_credit_and_before_stop(self):
        await self.p.execute("UPDATE users SET is_partner=true WHERE user_id=$1",self.other)
        await self.act("start")
        order=await self.make()
        await self.pay(order)
        self.assertFalse(await self.p.fetchval("SELECT 1 FROM referral_balances WHERE user_id=$1",self.other))
        self.assertEqual(await self.p.fetchval("SELECT amount_rub FROM partner_earnings WHERE partner_id=$1",self.other),15)
        await self.pay(order,"refunded")
        self.assertFalse(await self.p.fetchval("SELECT urgent FROM raffle_alerts WHERE order_id=$1",order["id"]))
        self.assertEqual(await self.p.fetchval("SELECT sum(amount_rub) FROM partner_earnings WHERE partner_id=$1",self.other),0)

    async def test_frozen_price_upgrade_renew(self):
        o=await self.make()
        await self.pay(o)
        sid=await self.p.fetchval("SELECT subscription_id FROM order_fulfillments WHERE order_id=$1",o["id"])
        upgrade=await self.make(operation="upgrade",plan_id=None,sid=sid,tier=3)
        await self.p.execute("UPDATE billing_settings SET upgrade_proration_rounding='service'")
        await self.pay(upgrade)
        renew=await self.make(operation="renew",plan_id=None,sid=sid,tier=None)
        await self.pay(renew)
        self.assertEqual(renew["total"],300)
        self.assertEqual(await self.p.fetchval("SELECT count(*) FROM subscription_periods WHERE subscription_id=$1",sid),2)
        await self.p.execute("UPDATE billing_settings SET upgrade_proration_rounding='client'")

    async def test_lava_and_platega_adapters_http_signatures(self):
        import httpx
        from core import config,http_client
        from stores import project_settings
        from api import web
        web.app.state.db=self.p
        snapshot={"project":{"revision":1,"data":dict(project_settings.DEFAULT,cabinet_url="https://cabinet.invalid")}}
        self.enterContext(patch.object(project_settings,"_snapshot",snapshot))
        for provider in ("lava","platega"):
            key=uuid4()
            sent=[]
            async def accept(request):
                body=json.loads(request.content)
                ref=body.get("payload") or body.get("orderId")
                if provider=="lava":
                    self.assertEqual(body["successUrl"],"https://cabinet.invalid/cabinet")
                    self.assertEqual(body["failUrl"],"https://cabinet.invalid/cabinet")
                    self.assertEqual(body["hookUrl"],"https://cabinet.invalid/api/payment/webhook/lava")
                    self.assertEqual(request.headers["Signature"],b.payments.lava_sign(request.content.decode(),"test-gateway"))
                else:
                    self.assertEqual(body["return"],"https://cabinet.invalid/payment/success?order="+ref)
                    self.assertEqual(body["failedUrl"],"https://cabinet.invalid/payment/failed?order="+ref)
                self.assertEqual(await self.p.fetchval("SELECT status FROM orders WHERE id=$1",UUID(ref)),"creating")
                sent.append(ref)
                return httpx.Response(200,json=dict(id=str(key),url="https://qa.invalid/bill"))
            async with httpx.AsyncClient(transport=httpx.MockTransport(accept)) as client:
                options=dict(PAYMENT_WEBHOOK_BASE_URL="https://cabinet.invalid",PLATEGA_BASE_URL="https://qa.invalid",PLATEGA_API_KEY="test-gateway",
                    PLATEGA_MERCHANT_ID="qa",LAVA_SECRET_KEY="test-gateway",LAVA_SHOP_ID="qa",
                    LAVA_WEBHOOK_SECRET="test-sign",LAVA_BASE_URL="https://qa.invalid")
                with patch.multiple(config,**options),patch.object(b,"providers_enabled",return_value=True),\
                     patch.object(http_client,"get_external_client",AsyncMock(return_value=client)),\
                     patch.object(b,"available_methods",AsyncMock(return_value=[dict(id="qa",provider=provider,code="sbp" if provider=="lava" else "2")])),\
                     patch.object(b.payments,"journal_webhook",AsyncMock()):
                    order=await self.make(send=None,method="qa")
                    self.assertEqual(sent,[str(order["id"])])
                    self.assertEqual(order["status"],"pending")
                    if provider=="lava":
                        body=json.dumps(dict(orderId=sent[0],invoiceId=str(key),amount=150,status="success"))
                        headers={"Signature":b.payments.lava_sign(body,"test-sign")}
                    else:
                        body=json.dumps(dict(payload=sent[0],id=str(key),amount=150,status="CONFIRMED"))
                        headers={"X-MerchantId":"qa","X-Secret":"test-gateway"}
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),base_url="https://test.klac.website") as inbound:
                        path="/api/payment/webhook/"+provider
                        self.assertEqual((await inbound.post(path,content=body)).status_code,401)
                        with patch.object(b,"settle",AsyncMock(side_effect=RuntimeError)):
                            self.assertEqual((await inbound.post(path,content=body,headers=headers)).status_code,503)
                        for _ in range(2):
                            self.assertEqual((await inbound.post(path,content=body,headers=headers)).status_code,200)
                    self.assertTrue(await self.p.fetchval("SELECT 1 FROM order_fulfillments WHERE order_id=$1",order["id"]))

    async def test_reconcile_skip_locked_timeout_isolated(self):
        items=[await self.make() for i in range(3)]
        async def lookup(tx,**options):
            if tx==str(items[0]["id"]):
                raise TimeoutError
            return dict(status="CONFIRMED",transactionId=tx,amount=150)
        await self.p.execute("UPDATE orders SET next_check=now() WHERE user_id=$1",self.uid)
        async with self.p.acquire() as c,c.transaction():
            await c.fetchval("SELECT id FROM orders WHERE id=$1 FOR UPDATE",items[1]["id"])
            result=await w.reconcile(self.p,lookup=lookup)
            self.assertEqual(sorted(x["status"] for x in result),["confirmed","error"])
        result=await w.reconcile(self.p,lookup=lookup)
        self.assertEqual(result[0]["status"],"confirmed")

    async def test_cash_only_threshold_and_bonus_debt(self):
        await self.p.execute("INSERT INTO referral_balances(user_id,available) VALUES($1,50)",self.uid)
        o=await self.make(referral=50)
        await self.pay(o)
        self.assertEqual(await self.p.fetchval("SELECT available FROM referral_balances WHERE user_id=$1",self.other),10)
        larger=await self.make()
        await self.pay(larger)
        self.assertEqual(await self.p.fetchval("SELECT available FROM referral_balances WHERE user_id=$1",self.other),75)
        spent=await self.make(uid=self.other,referral=75)
        await self.pay(spent)
        await self.pay(larger,'refunded')
        self.assertEqual(await self.p.fetchval("SELECT debt FROM referral_balances WHERE user_id=$1",self.other),65)

    async def test_paid_trial_once_and_scheduled_downgrade(self):
        async with self.p.acquire() as c,c.transaction():
            await tariffs.save_trial(c,tariffs.Trial(enabled=True,price="1",device_limit=1,duration_days=7,
                    pool_ids=[await c.fetchval("SELECT pool_id FROM pool_servers LIMIT 1")]))
        t=await self.make(plan_id=None,tier=None,operation="trial")
        await self.pay(t)
        with self.assertRaises(Invalid):
            await self.make(plan_id=None,tier=None,operation="trial")
        order=await self.make(tier=3)
        await self.pay(order)
        sid=await self.p.fetchval("SELECT subscription_id FROM order_fulfillments WHERE order_id=$1",order["id"])
        async with self.p.acquire() as c:
            await b.subs.execute(c,uid=self.uid,operation="down",sid=sid,tier=1,actor="qa",request_id=uuid4())
        renew=await self.make(plan_id=None,tier=None,operation="renew",sid=sid)
        self.assertEqual(renew["total"],150)
        await self.pay(renew)
        self.assertEqual(await self.p.fetchval("SELECT tier FROM subscription_periods WHERE subscription_id=$1 ORDER BY starts_at DESC LIMIT 1",sid),1)
