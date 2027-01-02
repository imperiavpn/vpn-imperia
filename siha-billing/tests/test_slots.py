"""Run against the isolated PostgreSQL profile only. No panel or Telegram traffic."""
import asyncio
import json
import os
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
from uuid import uuid4

import httpx
from core import db, crypto
from panel import xray_retry
from panel.slot_adapter import XUI
from stores import slots, subscriptions, subscription_access, sub_cache, term_quota, hwid_connections
from workers.traffic_collector import collect_slots


class Fake:
    def __init__(self):
        self.applied=[]

    async def apply_batch(self,changes):
        for change in changes:
            self.applied.append((change.email,change.keys,change.targets,change.limit,change.expiry,change.action!="upsert"))
        return {}


class Projection(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_replay(self):
        state={}
        keys=json.loads(crypto.decrypt(slots.issue()))
        async def handler(req):
            if req.method=="GET":
                return httpx.Response(200,json=dict(success=True,obj=state))
            body=json.loads(req.content)
            values=body.get("client",body)
            self.assertNotIn("totalGB",values)
            state.update(client={**values,"uuid":values["id"]},inboundIds=[1])
            return httpx.Response(200,json=dict(success=True))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            srv=dict(id=1,host="test.invalid",port=443,base_path="/",scheme="https",api_token="fake")
            adapter=XUI(srv,client)
            for _ in range(2):
                await adapter.apply("qa",keys,[(1,{"settings":{}})],4,123456789,False)
            self.assertEqual(state["client"]["limitIp"],4)
            self.assertEqual(state["client"]["uuid"],keys["id"])


@unittest.skipUnless(os.getenv('DB_NAME')=='imperia_terms_test' and os.getenv('TERMS_QA')=='1','QA database required')
class Slots(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p=p=await db.create_pool(min_size=1,max_size=8)
        self.addAsyncCleanup(p.close)
        self.uid=20000000000+uuid4().int%1000000000
        self.assertEqual(await p.fetchval("SELECT current_database()"),"imperia_terms_test")
        async with p.acquire() as c,c.transaction():
            await c.execute("INSERT INTO users(user_id) VALUES($1)",self.uid)
            pool_id,self.node=await c.fetchrow("SELECT pool_id,server_id FROM pool_servers ORDER BY pool_id LIMIT 1")
            from stores import tariffs
            plan=await tariffs.save(c,tariffs.Plan(name="T"+str(self.uid),duration_days=30,is_active=True,
                tiers=[dict(devices=1,price='100'),dict(devices=2,price='130')],pool_ids=[pool_id]))
            self.sid=(await subscriptions.execute(c,uid=self.uid,operation="grant",plan_id=plan["id"],
                tier=2,request_id=uuid4(),actor="qa"))["id"]
            item=await subscription_access._prepare(c,self.sid)
            await subscription_access._finish(c,item,{})
            self.did=item["device_id"]
            self.token=await slots.link_for(c,self.did)
            self.adapter=Fake()
            await c.execute("""INSERT INTO subscription_node_sync(server_id,revision) VALUES($1,1)
                ON CONFLICT(server_id) DO UPDATE SET revision=greatest(subscription_node_sync.revision,1)""",self.node)
            await c.execute("""INSERT INTO node_outbound_templates(server_id,inbound_id,title,outbound)
             VALUES($1,10001,'test',$2::jsonb) ON CONFLICT DO NOTHING""",self.node,json.dumps({
                "protocol":"vless","settings":{"address":"test.invalid","id":"{uuid}","port":443},
                "streamSettings":{"network":"ws","security":"tls"}}))

    async def admit(self,h):
        async with self.p.acquire() as c:
            return await slots.admit(c,self.sid,self.token,{"hwid":h})

    async def ready(self,h):
        status,(idx,_)=await self.admit(h)
        self.assertEqual(status,200)
        ticket=await self.p.fetchval("SELECT ticket FROM subscription_slot_nodes WHERE slot_id=$1 AND server_id=$2",idx,self.node)
        self.assertTrue(await xray_retry.deliver_slot(self.p,self.adapter,self.node,idx,ticket))
        return idx,ticket

    async def response(self,h,token=None):
        from api import web
        req=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=self.p)),
                            headers={"x-hwid":h,"user-agent":"Test/1"})
        return await web.get_subscription(req,token or self.token)

    async def test_last_slot_race(self):
        await self.ready("first")
        codes=await asyncio.gather(*(self.admit("race"+str(n)) for n in range(8)))
        self.assertEqual(sum(r[0]==200 for r in codes),1)
        self.assertEqual((await self.admit("first"))[0],200)

    async def test_offline_cache_revoke_rotation(self):
        a,ticket=await self.ready("mobile")
        b,_=await self.ready("desktop")
        cache={}
        async def get(key):return cache.get(key)
        async def put(key,body,deadline):cache[key]=body
        with patch.object(httpx.AsyncClient,"request",side_effect=AssertionError("unexpected network")), \
             patch.object(sub_cache,"slot_get",side_effect=get),patch.object(sub_cache,"slot_put",side_effect=put):
            body=(await self.response("mobile"))
            self.assertEqual(body.status_code,200)
            self.assertEqual(body.headers["profile-update-interval"],"12")
            self.assertNotIn(b'vless://',body.body)
            key=self.adapter.applied[0][1]["id"].encode()
            self.assertIn(key,body.body)
            other=await self.response("desktop")
            self.assertNotIn(key,other.body)
            self.assertEqual(body.body,(await self.response("mobile")).body)
            self.assertEqual(len(cache),2)
            for h in ("","third"):
                fake=await self.response(h)
                self.assertEqual(fake.status_code,200)
                self.assertIn(b"blackhole",fake.body)
                self.assertNotIn(key,fake.body)
            async with self.p.acquire() as c:
                await slots.rotate(c,self.uid,self.sid,"qa",slot=a,expected=1)
                with self.assertRaises(ValueError):
                    await slots.rotate(c,self.uid,self.sid,"qa",slot=a,expected=1)
            self.assertFalse(await xray_retry.deliver_slot(self.p,self.adapter,self.node,a,ticket))
            self.assertEqual(a,(await self.ready("mobile"))[0])
            self.assertNotIn(key,(await self.response("mobile")).body)
            self.assertEqual(other.body,(await self.response("desktop")).body)
            async with self.p.acquire() as c:
                await hwid_connections.delete_connection(c,self.did,"mobile")
            self.assertIn(b"blackhole",(await self.response("mobile")).body)
            self.assertEqual(other.body,(await self.response("desktop")).body)
            self.assertNotEqual((await self.ready("fourth"))[0],a)
            async with self.p.acquire() as c:
                await slots.rotate(c,self.uid,self.sid,"qa",replace_link=True)
            self.assertEqual((await self.response("desktop")).status_code,404)
            self.assertEqual((await self.response("desktop",self.did)).status_code,403)
            self.assertEqual(await self.p.fetchval("SELECT generation FROM subscription_slots WHERE id=$1",b),2)

    async def test_calendar_meter_and_actual_delivery(self):
        from stores import monthly_traffic
        a,_=await self.ready("m1")
        b,_=await self.ready("m2")
        mail=[r[0] for r in await self.p.fetch("SELECT panel_email FROM subscription_slots WHERE subscription_id=$1 ORDER BY id",self.sid)]
        total=1024**4
        async def sample(upload,download):
            async with self.p.acquire() as c,c.transaction():
                await collect_slots(c,self.node,[(mail[0],upload,2),(mail[1],3,download)],datetime.now(timezone.utc))
        await sample(8,15)
        with patch.object(sub_cache,"slot_get",AsyncMock(return_value=None)),patch.object(sub_cache,"slot_put",AsyncMock()):
            from api.client_app import create_app
            from core import sub_guard
            redis=AsyncMock()
            redis.eval.return_value=1
            app=create_app()
            app.state.db=self.p
            guard=app.state.guard=sub_guard.Guard(self.p,redis)
            guard.entries[self.sid]=(1,1)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://test.invalid") as client:
                async def request():
                    return await client.get("/sub/"+self.token,headers={"X-HWID":"m1","User-Agent":"Test/1"})
                resp=await request()
                from api.admin import subscription_settings as admin
                async def set_limit(gb):
                    async with self.p.acquire() as c,c.transaction():
                        old=await admin.overview(c)
                        data={key:old[key] for key in admin.Settings.model_fields if key in old}
                        data["sources"]=[{k:s[k] for k in admin.Source.model_fields} for s in old["sources"]]
                        data["profile"]["slot_month_gb"]=gb
                        await admin.save(c,admin.Settings(**data),"qa")
                try:
                    await set_limit(7)
                    await self.p.execute("""UPDATE billing_settings SET profile_web_enabled=true,
                        profile_web_url='https://example.test',profile_support_enabled=true,
                        profile_support_url='https://example.test/help',profile_telegram_enabled=true,
                        profile_telegram_url='https://t.me/qa_bot'""")
                    for ua,expected in [
                            ("Happ/2",{"profile-web-page-url":"https://example.test","support-url":"https://t.me/qa_bot"}),
                            ("v2RayTun/android",{"announce-url":"https://t.me/qa_bot"}),
                            ("INCY/3",{"profile-web-page-url":"https://example.test","premium-url":"https://t.me/qa_bot",
                                       "support-url":"https://example.test/help"})]:
                        res=await client.get("/sub/"+self.token,headers={"X-HWID":"m1","User-Agent":ua})
                        self.assertEqual(res.status_code,200)
                        self.assertEqual({k:v for k,v in res.headers.items() if k.endswith("-url")},expected)
                        if ua.startswith("v2"):
                            self.assertTrue(res.headers["announce"].startswith("base64:"))
                    self.assertIn(f"total={7*1024**3};",(await request()).headers["subscription-userinfo"])
                    await self.p.execute("UPDATE subscription_months SET uploaded=$1 WHERE sid=$2",7*1024**3,self.sid)
                    self.assertEqual((await request()).status_code,403)
                    await set_limit(0)
                    self.assertIn("total=0;",(await request()).headers["subscription-userinfo"])
                finally:
                    await self.p.execute("UPDATE subscription_months SET uploaded=11 WHERE sid=$1",self.sid)
                    await self.p.execute("""UPDATE billing_settings SET profile_web_enabled=false,
                        profile_web_url='',profile_support_enabled=false,profile_support_url='',
                        profile_telegram_enabled=false,profile_telegram_url=''""")
                    await set_limit(1024)
        self.assertEqual(resp.status_code,200)
        self.assertTrue(resp.headers["subscription-userinfo"].startswith(f"upload=11; download=17; total={total}; expire="))
        for key in ["profile-web-page-url","support-url","announce"]:
            self.assertNotIn(key,resp.headers)
        async with self.p.acquire() as c:
            t=c.transaction()
            await t.start()
            try:
                from api.admin import subscription_settings as api
                from stores import subscription_policy
                summary=await subscriptions.overview(c,self.uid)
                self.assertEqual(summary["items"][0]["term_used_bytes"],28)
                self.assertEqual(summary["items"][0]["quota_gb"],1024)
                old=await api.overview(c)
                data=dict(policy_revision=old["policy_revision"],lifeline_mode="disabled",
                          lifeline_days=3,lifeline_domains=[],links_beta=False,geo_mode="server",sources=[],rules=[],
                          profile=dict(old["profile"],profile_web_enabled=True,profile_web_url="https://example.org",
                                       profile_announce_enabled=True,profile_announce="Добрый день",
                                       profile_support_enabled=True,profile_support_url="https://t.me/support"))
                p=api.Settings(**data)
                await api.validate(p)
                await api.save(c,p,"qa")
                cfg=(await api.overview(c))["profile"]
                self.assertEqual(cfg,p.profile.model_dump())
                h=monthly_traffic.headers(dict(cfg,uploaded=3,downloaded=4,cap=1024**4),None,kind="incy")
                self.assertEqual(h["profile-web-page-url"],"https://example.org")
                self.assertEqual(h["support-url"],"https://t.me/support")
                self.assertTrue(h["announce"].startswith("base64:"))
                p.profile.profile_web_url="https://example.org/%0aevil"
                with self.assertRaises(ValueError):
                    await api.validate(p)
            finally:
                await t.rollback()
        await sample(8,total-13)
        self.assertEqual((await self.admit("m2"))[0],403)
        await monthly_traffic.reconcile(self.p)
        async def deliver(disable):
            for slot in [a,b]:
                ticket=await self.p.fetchval("SELECT ticket FROM subscription_slot_nodes WHERE slot_id=$1 AND server_id=$2 AND due_at IS NOT NULL",slot,self.node)
                self.assertIsNotNone(ticket)
                await xray_retry.deliver_slot(self.p,self.adapter,self.node,slot,ticket)
                self.assertEqual(self.adapter.applied[-1][-1],disable)
        await deliver(True)
        await self.p.execute("UPDATE subscription_months SET month_utc=(month_utc-interval '1 month')::date WHERE sid=$1",self.sid)
        await monthly_traffic.reconcile(self.p)
        await deliver(False)
        self.assertEqual((await self.admit("m1"))[0],200)
        meter=await self.p.fetchrow("SELECT * FROM subscription_meter WHERE sid=$1",self.sid)
        self.assertEqual(meter["uploaded"]+meter["downloaded"],0)
        await sample(20,total)
        await self.p.execute("UPDATE plans SET data_quota_gb=2 WHERE id=(SELECT plan_id FROM subscriptions WHERE id=$1)",self.sid)
        self.assertEqual(await self.p.fetchval("SELECT cap FROM subscription_meter WHERE sid=$1",self.sid),2*1024**3)
        self.assertEqual(await self.p.fetchval("SELECT uploaded FROM subscription_meter WHERE sid=$1",self.sid),12)

    async def test_stats_only(self):
        a,_=await self.ready("first")
        await self.ready("second")
        e1,e2=[x[0] for x in self.adapter.applied]
        at=datetime.now(timezone.utc)
        async with self.p.acquire() as c:
            for n,rows in enumerate([[(e1,1,100),(e2,3,200)],[(e1,1,100),(e2,3,200)],[(e1,0,9)]]):
                await collect_slots(c,self.node,rows,at+timedelta(seconds=n))
            await collect_slots(c,self.node,[(e1,2,200)],at)
            await slots.rotate(c,self.uid,self.sid,"qa",slot=a,expected=1)
            self.assertEqual((await slots.overview(c,self.uid))[0]["bytes"],313)
            self.assertEqual(await c.fetchval("SELECT sum(delta_up_bytes+delta_down_bytes) FROM device_traffic_snapshots WHERE device_id=$1",self.did),313)
            self.assertEqual(await term_quota.account(c,[self.did]),[])

    async def test_autorotate_ban(self):
        idx,_=await self.ready("first")
        await self.p.execute("UPDATE subscription_slots SET rotated_at=now()-interval '25 hours' WHERE id=$1",idx)
        await self.admit("first")
        await self.p.execute("UPDATE subscription_slots SET rotated_at=now()-interval '73 hours' WHERE id=$1",idx)
        await slots.rotate_due(self.p)
        self.assertEqual(await self.p.fetchval("SELECT generation FROM subscription_slots WHERE id=$1",idx),3)
        await self.p.execute("UPDATE users SET is_chargeback_banned=true WHERE user_id=$1",self.uid)
        self.assertEqual((await self.response("first")).status_code,403)

    async def test_downgrade(self):
        keep,_=await self.ready("first")
        drop,_=await self.ready("second")
        async with self.p.acquire() as c,c.transaction():
            await hwid_connections.resize_term_slots(c,self.sid,self.did,1,keep=[slots.digest("first")])
        self.assertTrue(await self.p.fetchval("SELECT revoked_at IS NOT NULL FROM subscription_slots WHERE id=$1",drop))
        self.assertTrue(await self.p.fetchval("SELECT revoked_at IS NULL FROM subscription_slots WHERE id=$1",keep))

    async def test_routing_cache_version(self):
        await self.ready("first")
        async with self.p.acquire() as c:
            rule=await c.fetchval("INSERT INTO routing_rules(kind,target,value) VALUES('block','domain','sample.invalid') RETURNING id")
        try:
            self.assertIn(b"sample.invalid",(await self.response("first")).body)
        finally:
            await self.p.execute("DELETE FROM routing_rules WHERE id=$1",rule)
        self.assertNotIn(b"sample.invalid",(await self.response("first")).body)

    async def test_real_cache_and_link_bridge(self):
        from api import web
        from stores import device_service
        a,_=await self.ready("tablet")
        old_url=await device_service._sub_url(self.did,self.p)
        self.assertTrue(old_url.endswith("/"+self.token))
        class Cache:
            def __init__(self):self.data={}
            async def get(self,k):return self.data.get(k)
            async def set(self,k,v,ex):
                assert ex>0
                self.data[k]=v
        cache=Cache()
        with patch.object(sub_cache,"_get_redis",return_value=cache):
            first=await self.response("tablet")
            self.assertEqual(first.status_code,200)
            self.assertEqual(len(cache.data),1)
            self.assertNotIn(self.adapter.applied[0][1]["id"],str(cache.data))
            self.assertEqual((await self.response("tablet")).body,first.body)
        async with self.p.acquire() as c:
            self.assertIsNone(await web._bridge_device(c,self.did))
            self.assertEqual((await web._bridge_device(c,self.token))["id"],self.did)
            await slots.rotate(c,self.uid,self.sid,"qa",replace_link=True)
            self.assertIsNone(await web._bridge_device(c,self.token))
            self.assertIsNotNone(await web._bridge_device(c,await slots.link_for(c,self.did)))

    async def test_admin_settings(self):
        from api.admin import tariffs as api
        req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),
            client=SimpleNamespace(host="127.0.0.1"),headers={},app=SimpleNamespace(state=SimpleNamespace(db=self.p)))
        config=(await api.slot_status(req))["settings"]
        self.assertEqual((await api.slot_settings(req,dict(config,slot_ip_limit=0))).status_code,400)
        self.assertEqual((await api.slot_settings(req,dict(config,slot_force_hours=12))).status_code,400)
        self.assertEqual((await api.slot_settings(req,config))["status"],"ok")
        self.assertEqual((await api.slot_settings(req,config)).status_code,409)
        self.assertGreater((await api.slot_refresh(req))["queued"],0)
        self.assertTrue(await self.p.fetchval("SELECT EXISTS(SELECT FROM audit_log WHERE action='subscription.settings')"))
        req.state.owner_authenticated=False
        self.assertNotEqual(getattr(await api.slot_status(req),"status_code",403),200)

    async def test_partial_delivery_and_disabled_node(self):
        idx,_=await self.ready("single")
        await self.p.execute("UPDATE subscription_slot_nodes SET due_at=now(),ticket=ticket+1 WHERE slot_id=$1",idx)
        ticket=await self.p.fetchval("SELECT ticket FROM subscription_slot_nodes WHERE slot_id=$1",idx)
        fail=SimpleNamespace(apply_batch=AsyncMock(side_effect=TimeoutError()))
        with self.assertRaises(TimeoutError):
            await xray_retry.deliver_slot(self.p,fail,self.node,idx,ticket)
        self.assertTrue(await self.p.fetchval("SELECT active FROM subscription_slot_nodes WHERE slot_id=$1",idx))
        await self.p.execute("UPDATE users SET is_frozen=true WHERE user_id=$1",self.uid)
        self.assertFalse(await xray_retry.deliver_slot(self.p,self.adapter,self.node,idx,ticket))
        new=await self.p.fetchval("SELECT ticket FROM subscription_slot_nodes WHERE slot_id=$1",idx)
        self.assertTrue(await xray_retry.deliver_slot(self.p,self.adapter,self.node,idx,new))
        self.assertTrue(self.adapter.applied[-1][-1])
        self.assertEqual((await self.response("single")).status_code,403)


    async def test_lifeline_archive_revokes_both_clients_and_preserves_history(self):
        from stores import lifeline,customer
        from bot import imperial
        idx,_=await self.ready("archive-"+str(self.uid))
        cfg=await self.p.fetchrow("SELECT lifeline_mode,lifeline_days FROM billing_settings")
        try:
            async with self.p.acquire() as c,c.transaction():
                await c.execute("UPDATE billing_settings SET lifeline_mode='days',lifeline_days=2")
                end=await c.fetchval("SELECT now()-interval '25 hours'")
                await c.execute("""UPDATE subscription_periods SET starts_at=$2::timestamptz-interval '30 days',
                    ends_at=$2 WHERE subscription_id=$1""",self.sid,end)
                await c.execute("UPDATE subscriptions SET paid_until=$2,transition_at=$2 WHERE id=$1",self.sid,end)
                await c.execute("UPDATE devices SET expires_at=$2 WHERE id=$1",self.did,end)
                await subscriptions.advance(c,self.sid,datetime.now(timezone.utc))
                await c.execute("""INSERT INTO lifeline_clients(slot_id,server_id,email,sealed,generation,ip_limit,ready)
                    VALUES($1,$2,$3,$4,1,4,true)""",idx,self.node,"life-"+str(idx),slots.issue())
            self.assertNotIn(self.sid,await lifeline.archive_due(self.p))
            self.assertEqual(await self.p.fetchval("SELECT access FROM slot_rights WHERE id=$1",idx),"LIFELINE")
            await self.p.execute("UPDATE billing_settings SET lifeline_mode='unlimited'")
            self.assertNotIn(self.sid,await lifeline.archive_due(self.p))
            await self.p.execute("UPDATE billing_settings SET lifeline_mode='days',lifeline_days=1")
            runs=await asyncio.gather(lifeline.archive_due(self.p),lifeline.archive_due(self.p))
            self.assertEqual(sum(self.sid in result for result in runs),1)
            self.assertNotIn(self.sid,await lifeline.archive_due(self.p))
            await lifeline.retire(self.p)
            self.assertTrue(await self.p.fetchval("SELECT retiring FROM lifeline_clients WHERE slot_id=$1",idx))
            self.assertEqual((await self.admit("archive-"+str(self.uid)))[0],404)
            self.assertTrue(await self.p.fetchval("SELECT revoked_at IS NOT NULL FROM subscription_slots WHERE id=$1",idx))
            async with self.p.acquire() as c:
                self.assertEqual(await customer.access(c,self.uid),[])
                self.assertEqual(await imperial.renewals(c,self.uid),[])
            panel=SimpleNamespace(apply_batch=AsyncMock(return_value={}))
            await lifeline.deliver(self.p,panel,self.node)
            self.assertFalse(await self.p.fetchval("SELECT EXISTS(SELECT FROM lifeline_clients WHERE slot_id=$1)",idx))
            ticket=await self.p.fetchval("SELECT ticket FROM subscription_slot_nodes WHERE slot_id=$1 AND server_id=$2",idx,self.node)
            self.assertTrue(await xray_retry.deliver_slot(self.p,panel,self.node,idx,ticket))
            self.assertEqual([ch.action for call in panel.apply_batch.await_args_list for ch in call.args[0]
                              if ch.subscription==self.sid],["delete","delete"])
            self.assertEqual(await self.p.fetchval("SELECT count(*) FROM subscription_periods WHERE subscription_id=$1",self.sid),1)
            self.assertTrue(await self.p.fetchval("SELECT 1 FROM subscription_actions WHERE subscription_id=$1",self.sid))
            await self.p.execute("UPDATE billing_settings SET lifeline_mode='unlimited'")
            self.assertEqual(await self.p.fetchval("SELECT access FROM subscription_rights WHERE id=$1",self.sid),"DENIED")
            async with self.p.acquire() as c:
                await subscriptions.execute(c,uid=self.uid,operation="renew",request_id=uuid4(),sid=self.sid,actor="qa")
                self.assertEqual((await customer.access(c,self.uid))[0]["access"],"FULL")
                self.assertNotEqual(await slots.link_for(c,self.did),self.token)
        finally:
            await self.p.execute("UPDATE billing_settings SET lifeline_mode=$1,lifeline_days=$2",*cfg)

    async def test_policy_window_and_blocks(self):
        from stores import subscription_policy as policy
        from stores import sub_swr
        idx,_=await self.ready("policy-"+str(self.uid))
        hw="policy-"+str(self.uid)
        async with self.p.acquire() as c:
            t=c.transaction()
            await t.start()
            try:
                access="SELECT access FROM slot_rights WHERE id=$1"
                self.assertEqual(await c.fetchval(access,idx),policy.FULL)
                await c.execute("UPDATE billing_settings SET lifeline_mode='days',lifeline_days=2")
                end=await c.fetchval("SELECT now()-interval '25 hours'")
                await c.execute("UPDATE subscription_periods SET starts_at=$2::timestamptz-interval '7 days',ends_at=$2 WHERE subscription_id=$1",self.sid,end)
                await c.execute("UPDATE subscriptions SET paid_until=$2,transition_at=$2 WHERE id=$1",self.sid,end)
                await c.execute("UPDATE devices SET expires_at=$2 WHERE id=$1",self.did,end)
                await subscriptions.advance(c,self.sid,datetime.now(timezone.utc))
                self.assertEqual(await c.fetchval(access,idx),policy.LIFELINE)
                self.assertTrue(await policy.protected(c,self.uid))
                self.assertFalse(await c.fetchval("SELECT EXISTS(SELECT FROM lifeline_clients WHERE slot_id=$1)",idx))
                self.assertEqual((await slots.admit(c,self.sid,self.token,{"hwid":"unknown"}))[0],0)
                for zone in ('Asia/Almaty','Europe/Moscow','UTC'):
                    await c.execute("SELECT set_config('TimeZone',$1,true)",zone)
                    self.assertEqual((await c.fetchval("SELECT until_at FROM slot_rights WHERE id=$1",idx)-end).total_seconds(),172800)
                await c.execute("UPDATE billing_settings SET lifeline_days=1")
                self.assertEqual(await c.fetchval(access,idx),policy.DENIED)
                await c.execute("UPDATE billing_settings SET lifeline_mode='unlimited'")
                self.assertEqual(await c.fetchval(access,idx),policy.LIFELINE)
                await c.execute("UPDATE subscriptions SET lifeline_denied=true WHERE id=$1",self.sid)
                self.assertEqual(await c.fetchval(access,idx),policy.DENIED)
                await c.execute("UPDATE subscriptions SET lifeline_denied=false WHERE id=$1",self.sid)
                for flag in ('is_deleted','is_frozen','subscription_stopped','is_chargeback_banned'):
                    await c.execute(f"UPDATE users SET {flag}=true WHERE user_id=$1",self.uid)
                    self.assertEqual(await c.fetchval(access,idx),policy.DENIED)
                    await c.execute(f"UPDATE users SET {flag}=false WHERE user_id=$1",self.uid)
                await c.execute("INSERT INTO device_hwid_blocks(device_id,hwid,permanent) VALUES($1,$2,true)",self.did,hw)
                self.assertEqual(await c.fetchval(access,idx),policy.DECOY)
                self.assertEqual((await slots.admit(c,self.sid,self.token,{"hwid":hw}))[0],0)
                await c.execute("DELETE FROM device_hwid_blocks WHERE device_id=$1",self.did)
                await c.execute("INSERT INTO hwid_blacklist(hwid) VALUES($1)",hw)
                self.assertEqual(await c.fetchval(access,idx),policy.DECOY)
                await c.execute("UPDATE billing_settings SET lifeline_mode='disabled'")
                self.assertEqual(await c.fetchval(access,idx),policy.DENIED)
                self.assertEqual(sub_swr.swr_state(dict(access=policy.LIFELINE,stale=True),0,100),"miss")
            finally:
                await t.rollback()

    async def test_policy_admin_access_and_replay(self):
        from api.admin import subscription_settings as api
        from stores import subscription_policy
        async with self.p.acquire() as c:
            t=c.transaction()
            await t.start()
            try:
                req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=False))
                self.assertNotEqual(getattr(await api.state(req),"status_code",403),200)
                await c.execute("UPDATE billing_settings SET links_beta=false")
                old=await api.overview(c)
                data=dict(policy_revision=old["policy_revision"],lifeline_mode="disabled",
                          lifeline_days=3,lifeline_domains=[],links_beta=True,geo_mode="server",sources=[],rules=[],sub_decoy="")
                p=api.Settings(**data)
                await api.validate(p)
                with self.assertRaisesRegex(ValueError,"beta"):
                    await api.save(c,p,"qa")
                p.confirm_beta=True
                await api.save(c,p,"qa")
                with self.assertRaisesRegex(ValueError,"revision"):
                    await api.save(c,p,"qa")
                await subscription_policy.migrate(c)
                self.assertEqual(await c.fetchval("SELECT lifeline_domains FROM billing_settings"),[])
                self.assertEqual(await c.fetchval("SELECT sub_decoy FROM billing_settings"),"")
                data.update(policy_revision=(await api.overview(c))["policy_revision"],links_beta=False,
                            lifeline_domains="GeoSite:Telegram, full:PLATEGA.io, LaVa.top\ndomain:lava.top")
                updated=api.Settings(**data)
                await api.validate(updated)
                await api.save(c,updated,"qa")
                rules=["geosite:telegram","full:platega.io","lava.top","domain:lava.top"]
                self.assertEqual(await c.fetchval("SELECT lifeline_domains FROM billing_settings"),rules)
                self.assertEqual((await api.overview(c))["lifeline_domains"],rules)
                self.assertTrue(await c.fetchval("SELECT EXISTS(SELECT FROM audit_log WHERE action='subscription.policy')"))
                for d in ("*","*.example.com","http://example.com","example.com:443","127.0.0.1","bad value"):
                    with self.assertRaises(ValueError):
                        subscription_policy.domain(d)
                with self.assertRaises(ValueError):
                    subscription_policy.decoy("not-a-subscription")
            finally:
                await t.rollback()

    async def test_lifeline_inventory_rejects_normal_inbound_and_tolerates_outage(self):
        from stores import pool_store
        from panel import xray_api
        from panel.slot_adapter import PanelError
        from core import config
        fake=SimpleNamespace(request=AsyncMock(return_value=[dict(port=config.NODE_LIFELINE_PORT,
            remark="lifeline",tag="ordinary",enable=True,protocol="vless",network="ws")]))
        with self.assertRaisesRegex(PanelError,"unsafe_inbound"):
            await xray_api.inspect_lifeline(fake,[])
        async with self.p.acquire() as c:
            t=c.transaction()
            await t.start()
            try:
                domains=await c.fetchval("SELECT lifeline_domains FROM billing_settings")
                await pool_store.lifeline_record(c,self.node,domains,(4,"dedicated",{"protocol":"vless"}))
                await pool_store.lifeline_record(c,self.node,domains,error="TimeoutError")
                r=await c.fetchrow("SELECT ready,error,inbound_id FROM lifeline_endpoints WHERE server_id=$1",self.node)
                self.assertEqual(tuple(r),(False,"TimeoutError",4))
                self.assertTrue(await c.fetchval("""SELECT EXISTS(SELECT FROM pool_connections pc JOIN server_pools sp
                    ON sp.id=pc.pool_id WHERE pc.server_id=$1 AND sp.pool_kind='lifeline')""",self.node))
                await pool_store.lifeline_record(c,self.node,domains,error="missing")
                self.assertFalse(await c.fetchval("""SELECT EXISTS(SELECT FROM pool_connections pc JOIN server_pools sp
                    ON sp.id=pc.pool_id WHERE pc.server_id=$1 AND sp.pool_kind='lifeline')""",self.node))
            finally:
                await t.rollback()
