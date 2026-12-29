"""On a disposable PostgreSQL copy only. No real mail, Telegram, payments or panels."""
import asyncio
import os
import unittest
from unittest.mock import patch, AsyncMock
from uuid import uuid4

import asyncpg
from core import auth, db, config
from stores import account_merge as link, checkout, subscriptions, raffle, raffle_fraud, tariffs
from stores.pricing import Invalid


async def fake(**kwargs):
    return {"url":"https://qa.invalid/order","transactionId":kwargs["payload"]}


@unittest.skipUnless(os.getenv("DB_NAME")=="imperia_terms_test" and os.getenv("TERMS_QA")=="1","disposable PostgreSQL required")
class MergeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p=p=await db.create_pool(min_size=1,max_size=6)
        self.addAsyncCleanup(p.close)
        self.assertEqual(await p.fetchval("SELECT current_database()"),"imperia_terms_test")
        self.e=e=10000000000+uuid4().int%100000000
        self.t=t=e+1
        self.mail=f"qa{e}@example.invalid"
        self.phone=["+79"+str(e)[-8:]+digit for digit in ("0","1")]
        async with p.acquire() as c,c.transaction():
            await c.execute("""INSERT INTO users(user_id,tg_id,email,email_verified_at,invited_by,created_at)
                VALUES($1,NULL,$3,now(),$4,now()), ($2,$2,NULL,NULL,$5,now()-interval '2 days'),
                      ($4,NULL,NULL,NULL,NULL,now()), ($5,NULL,NULL,NULL,NULL,now())""",e,t,self.mail,e+2,e+3)
            await c.execute("UPDATE users SET magic_token=gen_random_uuid()::text WHERE user_id IN ($1,$2)",e,t)
            await c.execute("""UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=true,
                ticket_step=100,referral_enabled=true,allow_referral_spend=true,block_spend_during_draw=false,
                first_bonus=50,first_threshold=100,referral_percent=10,partner_percent=10""")
            await c.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
            await raffle.lifecycle(c,"qa","start",dict(name="Merge",mode="instant"))
            pool=await c.fetchval("SELECT pool_id FROM pool_servers LIMIT 1")
            self.plan=(await tariffs.save(c,tariffs.Plan(name="merge"+str(e),is_active=True,duration_days=15,
                tiers=[dict(devices=1,price='150'),dict(devices=3,price='320')],base_tickets=2,pool_ids=[pool])))["id"]
            for uid,phone in zip([e,t],self.phone):
                await raffle_fraud.save_phone(c,uid,phone,"qa")

    async def order(self,uid,tier=1,referral=0):
        purchase=checkout.Purchase(operation="grant",plan_id=self.plan,tier=tier,request_id=uuid4(),referral=referral)
        o=await checkout.create(self.p,uid,purchase,send=fake)
        if not referral:
            await self.pay(o)
        return o

    async def pay(self,o):
        return await checkout.settle(self.p,"platega","confirmed",o["external"],tx=str(o["id"]))

    async def request(self,c):
        return await link.get_request(c,self.e,"test-session",self.rid)

    async def prepare(self):
        async with self.p.acquire() as c,c.transaction():
            self.rid,addr,otp=await link.begin(c,self.e,"test-session")
            self.assertEqual(addr,self.mail)
            bot=await link.verify(c,await self.request(c),otp,"email")
            pin=await link.bot_challenge(c,bot,self.t)
            self.assertIsNone(await link.bot_challenge(c,bot,self.t))
            with self.assertRaises(Invalid):
                await link.get_request(c,self.e,"wrong",self.rid)
            self.assertTrue(await link.verify(c,await self.request(c),pin,"telegram"))
            return await link.preview(c,await self.request(c))

    async def commit(self,result,number=None):
        async with self.p.acquire() as c,c.transaction(isolation="serializable"):
            return await link.confirm(c,await self.request(c),result["revision"],number)

    async def test_slot_survives_merge(self):
        from stores import slots,subscription_access
        await self.order(self.t,3)
        async with self.p.acquire() as c:
            sid=await c.fetchval("SELECT id FROM subscriptions WHERE user_id=$1",self.t)
            item=await subscription_access._prepare(c,sid)
            await subscription_access._finish(c,item,{})
            token=await slots.link_for(c,item["device_id"])
            code,(idx,_)=await slots.admit(c,sid,token,{"hwid":"merge-test"})
            self.assertEqual(code,200)
        query="SELECT id,panel_email,sealed,generation,subscription_id FROM subscription_slots WHERE id=$1"
        before=await self.p.fetchrow(query,idx)
        result=await self.prepare()
        await self.commit(result,self.phone[0])
        self.assertEqual(before,await self.p.fetchrow(query,idx))
        self.assertEqual(await slots.link_for(self.p,item["device_id"]),token)
        async with self.p.acquire() as c:
            with self.assertRaises(ValueError):
                await slots.rotate(c,self.t,sid,"qa",slot=idx,expected=1)
            self.assertEqual(await slots.rotate(c,self.e,sid,"qa",slot=idx,expected=1),1)

    async def test_merge_paid_accounts(self):
        p,e,t=self.p,self.e,self.t
        with patch("stores.users_store.allocate_device_short",AsyncMock(return_value="A47C")):
            await self.order(e)
            await self.order(t,3)
        await self.order(t)
        await p.execute("UPDATE devices SET client_uuid=gen_random_uuid()::text,term_used_bytes=234 WHERE user_id IN ($1,$2)",e,t)
        await p.execute("INSERT INTO referral_balances(user_id,available) VALUES ($1,60),($2,90)",e,t)
        held=await self.order(t,referral=25)
        await p.execute("INSERT INTO user_promo_activations(user_id,code,bonus_credited) VALUES($1,'OLD',1)",t)
        await p.execute("INSERT INTO trial_claims(user_id,subscription_id) SELECT $1,id FROM subscriptions WHERE user_id=$1 LIMIT 1",t)
        await p.execute("INSERT INTO tariff_access(user_id,plan_id,kind) VALUES($1,$2,'allow')",t,self.plan)
        await p.execute("INSERT INTO user_allowed_plans(user_id,plan_id) VALUES($1,$2)",t,self.plan)
        await p.execute("INSERT INTO raffle_phone_blacklist(phone,user_id,reason,actor) VALUES($1,$2,'qa','qa')",self.phone[1],t)
        sql="""SELECT s.id,s.device_id,d.client_uuid,d.panel_email,d.term_used_bytes,p.ends_at,p.tier,p.terms,p.quota_gb,
            d.assigned_server_ids FROM subscriptions s JOIN devices d ON d.id=s.device_id
            JOIN subscription_periods p ON p.id=s.active_period_id WHERE s.user_id=ANY($1::bigint[]) ORDER BY s.id"""
        before=await p.fetch(sql,[e,t])
        self.assertEqual(len(before),3)
        result=await self.prepare()
        self.assertTrue(result["report"]["blocked"])
        self.assertEqual(result["report"]["inviter"],e+3)
        with self.assertRaises(Invalid):
            await self.commit(result)
        await self.commit(result,self.phone[0])
        self.assertEqual(before,await p.fetch(sql,[e]))
        self.assertEqual(3,await p.fetchval("SELECT count(DISTINCT device_short) FROM devices WHERE user_id=$1",e))
        self.assertEqual(4,await p.fetchval("SELECT count(*) FROM orders WHERE user_id=$1",e))
        self.assertEqual(4,await p.fetchval("SELECT count(*) FROM payments WHERE user_id=$1",e))
        self.assertEqual((125,25),tuple(await p.fetchrow("SELECT available,reserved FROM referral_balances WHERE user_id=$1",e)))
        self.assertEqual((self.phone[0],True),tuple(await p.fetchrow("SELECT phone,blocked FROM raffle_profiles WHERE user_id=$1",e)))
        self.assertEqual(set(self.phone),{r[0] for r in await p.fetch("SELECT phone FROM raffle_phone_history WHERE user_id=$1",e)})
        self.assertEqual(await p.fetchval("SELECT merged_into_user_id FROM users WHERE user_id=$1",t),e)
        self.assertEqual((t,e+3,True),tuple(await p.fetchrow("SELECT tg_id,invited_by,trial_granted FROM users WHERE user_id=$1",e)))
        self.assertIsNotNone(await p.fetchval("SELECT subscription_id FROM trial_claims WHERE user_id=$1",e))
        self.assertEqual(1,await p.fetchval("SELECT count(*) FROM user_promo_activations WHERE user_id=$1",e))
        with self.assertRaises(Invalid):
            async with p.acquire() as c,c.transaction():
                await raffle_fraud.review(c,'qa','restore',dict(user_id=e))
        self.assertEqual(1,await p.fetchval("SELECT count(*) FROM user_allowed_plans WHERE user_id=$1",e))
        self.assertEqual(1,await p.fetchval("SELECT count(*) FROM tariff_access WHERE user_id=$1",e))
        self.assertEqual(0,await p.fetchval("SELECT count(magic_token) FROM users WHERE user_id IN ($1,$2)",e,t))
        self.assertEqual(result["report"]["tickets"],await p.fetchval("""SELECT count(*) FROM raffle_tickets t
            JOIN raffle_draw_entries e USING(order_id) WHERE e.user_id=$1""",e))
        self.assertEqual(float(result["report"]["carry"]),float(await p.fetchval("SELECT amount FROM raffle_balances WHERE user_id=$1",e)))
        self.assertEqual(1,len(await link.history(p,e)))
        with self.assertRaises(asyncpg.RaiseError):
            await p.execute("UPDATE devices SET panel_email='NEW' WHERE user_id=$1",e)
        with self.assertRaises(Invalid):
            await self.commit(result,self.phone[0])
        await self.pay(held)
        self.assertEqual(0,await p.fetchval("SELECT reserved FROM referral_balances WHERE user_id=$1",e))
        self.assertEqual(2,await p.fetchval("""SELECT count(*) FROM referral_ledger l JOIN orders o ON o.id=l.order_id
            WHERE o.user_id=$1 AND l.kind='bonus'""",e))

    async def test_rollback_and_stale_preview(self):
        res=await self.prepare()
        with patch.object(subscriptions,'audit',AsyncMock(side_effect=RuntimeError("test"))):
            with self.assertRaises(RuntimeError):
                await self.commit(res,self.phone[0])
        self.assertIsNone(await self.p.fetchval("SELECT merged_into_user_id FROM users WHERE user_id=$1",self.t))
        await self.order(self.t)
        with self.assertRaises(Invalid):
            await self.commit(res,self.phone[1])
        self.assertEqual([],await link.history(self.p,self.e))

    async def test_referral_cycle_and_replay(self):
        await self.p.execute("UPDATE users SET invited_by=$1 WHERE user_id=$2",self.e,self.e+3)
        result=await self.prepare()
        self.assertIsNone(result["report"]["inviter"])
        outcomes=await asyncio.gather(*(self.commit(result,self.phone[1]) for _ in range(2)),return_exceptions=True)
        self.assertEqual(sum(isinstance(x,list) for x in outcomes),1)
        self.assertEqual(len(await link.history(self.p,self.e)),1)

    async def test_proof_limits(self):
        async with self.p.acquire() as c,c.transaction():
            self.rid,_,otp=await link.begin(c,self.e,"test-session")
            for _ in range(5):
                row=await self.request(c)
                self.assertIsNone(await link.verify(c,row,otp+"x","email"))
            with self.assertRaises(Invalid):
                await self.request(c)


    async def test_real_cookie_csrf_preview_and_revocation(self):
        import httpx
        from api import web
        from types import SimpleNamespace
        p=self.p
        web.app.state.db=p
        mail=AsyncMock()
        async def allowed(*args):
            return SimpleNamespace(allowed=True)
        with patch.object(db,"get_pool",AsyncMock(return_value=p)), \
             patch.object(auth,"_get_user_epoch",AsyncMock(return_value=0)), \
             patch.object(web.ratelimit,"check",allowed),patch.object(web.mail,"is_configured",return_value=True), \
             patch.object(web.mail,"send_verification_code",mail),patch.object(config,"BOT_USERNAME","test_invalid"), \
             patch.object(web.redis_store,"getdel",AsyncMock(return_value=None)), \
             patch.object(web.redis_store,"delete",AsyncMock()):
            cookie1=await auth.create_session_cookie(self.t)
            cookie2=await auth.create_session_cookie(self.e)
            old_entry="old-test-token"
            self.assertTrue(auth.current_entry(old_entry,await auth.account_generation(self.e,p)))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),base_url="https://test.klac.website") as client:
                client.cookies.set(config.SESSION_COOKIE_NAME,cookie1)
                url="/api/auth/merge/"
                self.assertIn((await client.post(url+"begin",json={"email":self.mail})).status_code,(400,403))
                await client.get("/api/csrf")
                client.headers[web.CSRF_HEADER_NAME]=client.cookies.get(web.CSRF_COOKIE_NAME)
                for path in ("add","change_users","buy_gb","change_plan","autorenew","resume"):
                    self.assertEqual((await client.post("/api/device/"+path)).status_code,410)
                self.assertEqual((await client.post("/api/partner/transfer")).status_code,410)
                async def post(step,**body):
                    r=await client.post(url+step,json=body)
                    self.assertEqual(r.status_code,200,step)
                    self.assertEqual(r.headers.get("cache-control"),"no-store")
                    return r.json()
                begin=await post("begin",email=self.mail)
                rid=begin["request_id"]
                self.assertNotIn("otp",begin)
                tg=await post("email",request_id=rid,otp=mail.await_args.args[1])
                async with p.acquire() as c:
                    otp=await link.bot_challenge(c,tg["attach_cmd"].split()[1],self.t)
                result=await post("telegram",request_id=rid,otp=otp)
                self.assertNotIn("password",str(result))
                await post("confirm",request_id=rid,revision=result["revision"],phone=self.phone[0])
                self.assertIsNone(await auth.read_session_token(cookie1,pool=p))
                self.assertIsNone(await auth.read_session_token(cookie2,pool=p))
                self.assertFalse(auth.current_entry(old_entry,await auth.account_generation(self.e,p)))
                fresh=await auth.create_session_cookie(self.e)
                self.assertEqual(await auth.read_session_token(fresh,pool=p),self.e)
                self.assertEqual(await p.fetchval("SELECT count(*) FROM account_link_requests WHERE initiator=$1",self.t),0)

    async def test_expired_code_and_channel_substitution(self):
        async with self.p.acquire() as c,c.transaction():
            rid,_,otp=await link.begin(c,self.t,"from-tg",self.mail)
            r=await link.get_request(c,self.t,"from-tg",rid)
            token=await link.verify(c,r,otp,"email")
            self.assertIsNone(await link.bot_challenge(c,token,self.t+1000))
            await c.execute("UPDATE account_link_requests SET expires_at=now() WHERE id=$1",rid)
            self.assertIsNone(await link.bot_challenge(c,token,self.t))

    async def test_panel_lookup_after_owner_change(self):
        from panel.xray_retry import _desired_enabled_for_email
        await self.order(self.t)
        old=await self.p.fetchval("SELECT panel_email FROM devices WHERE user_id=$1",self.t)
        result=await self.prepare()
        await self.commit(result,self.phone[0])
        self.assertTrue(await _desired_enabled_for_email(self.p,old))
        await self.p.execute("UPDATE devices SET is_paused=true WHERE user_id=$1",self.e)
        self.assertFalse(await _desired_enabled_for_email(self.p,old))
        self.assertEqual(await self.p.fetchval("SELECT user_id FROM devices WHERE panel_email=ANY($1::text[])",[old]),self.e)

    async def test_old_charges_disabled(self):
        from workers import bypass_billing,bonus_lifecycle
        from stores import billing,users_store
        for f in (billing.run_billing,bypass_billing.run_bypass_billing,bonus_lifecycle.run_bonus_lifecycle):
            self.assertEqual(await f(),dict(status="disabled",charged=0))
        with self.assertRaises(ValueError):
            await users_store.charge_balance(self.p,self.t,100)

    async def test_reverse_one_of_two_prior_first_rewards(self):
        order=await self.order(self.e)
        await self.order(self.t)
        result=await self.prepare()
        await self.commit(result,self.phone[1])
        await checkout.settle(self.p,"platega","refunded",order["external"],tx=str(order["id"]))
        fresh=await self.order(self.e)
        self.assertFalse(await self.p.fetchval("SELECT EXISTS(SELECT FROM referral_ledger WHERE order_id=$1 AND kind='bonus')",fresh["id"]))

    async def test_first_link_without_telegram_profile(self):
        async with self.p.acquire() as c,c.transaction():
            self.rid,_,otp=await link.begin(c,self.e,"test-session")
            bot=await link.verify(c,await self.request(c),otp,"email")
            pin=await link.bot_challenge(c,bot,self.t+500000000)
            self.assertTrue(await link.verify(c,await self.request(c),pin,"telegram"))
            result=await link.preview(c,await self.request(c))
            self.assertIsNone(result["report"]["source"])
        self.assertEqual(await self.commit(result),[self.e])

    async def test_two_restrictions_and_self_referral(self):
        async with self.p.acquire() as c,c.transaction():
            await c.execute("UPDATE users SET invited_by=$1 WHERE user_id=$2",self.e,self.t)
            for phone in self.phone:
                await raffle_fraud.review(c,'qa','blacklist',dict(phone=phone,reason="qa"))
        result=await self.prepare()
        self.assertIsNone(result["report"]["inviter"])
        await self.commit(result,self.phone[1])
        async with self.p.acquire() as c,c.transaction():
            await raffle_fraud.review(c,'qa','remove',dict(phone=self.phone[1]))
            with self.assertRaises(Invalid):
                await raffle_fraud.review(c,'qa','restore',dict(user_id=self.e))
            await raffle_fraud.review(c,'qa','remove',dict(phone=self.phone[0]))
            await raffle_fraud.review(c,'qa','restore',dict(user_id=self.e))
