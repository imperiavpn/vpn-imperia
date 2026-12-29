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
