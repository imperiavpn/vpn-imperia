"""Run DB cases only against a disposable copy. No real panel, provider or Redis calls."""
import asyncio
from datetime import datetime, timedelta, UTC
from decimal import Decimal
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch, AsyncMock
from uuid import uuid4

from pydantic import ValidationError

from stores import pricing, subscriptions as sub, tariffs, sub_cache, hwid_connections


class Prices(unittest.TestCase):
    def _cost(self, unit, rounding, left, delta="100", days=30):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = start + timedelta(days=days)
        prices = {"3": "250", "5": str(Decimal(250) + Decimal(delta))}
        return pricing.upgrade({"prices": prices}, 3, 5, start, end, end-left,
                               unit=unit, rounding=rounding)

    def test_all_proration_combinations(self):
        # Difference of one kopeck per second makes time rounding directly observable.
        left = timedelta(days=1, hours=12, minutes=30, microseconds=500000)
        for unit, amounts in {
            "hour": ("1296.00", "1332.00", "1332.00"),
            "day": ("864.00", "1728.00", "1728.00"),
            "second": ("1314.00", "1314.01", "1314.01"),
        }.items():
            for mode, expected in zip(("client", "half_up", "service"), amounts):
                with self.subTest(unit=unit, rounding=mode):
                    self.assertEqual(self._cost(unit, mode, left, "25920"), Decimal(expected))

    def test_kopecks_use_same_policy_as_time(self):
        for mode, expected in (("client","0.13"),("half_up","0.14"),("service","0.14")):
            self.assertEqual(self._cost("hour", mode, timedelta(hours=1)), Decimal(expected))
        for mode, expected in (("client","0.01"),("half_up","0.02"),("service","0.02")):
            self.assertEqual(self._cost("day", mode, timedelta(days=1), "0.03", 2), Decimal(expected))
        self.assertEqual(self._cost("hour","half_up",timedelta(minutes=90)),Decimal("0.28"))
        self.assertEqual(self._cost("hour","half_up",timedelta(minutes=89)),Decimal("0.14"))
        self.assertEqual(self._cost("day","service",timedelta(days=1)),Decimal("3.34"))
        self.assertEqual(self._cost("day","half_up",timedelta(days=1)),Decimal("3.33"))
        self.assertEqual(self._cost("second","half_up",timedelta(days=12)),Decimal("40.00"))

    def test_zero_time_or_zero_kopecks_never_gives_a_free_upgrade(self):
        for unit, step in (("day",timedelta(days=1)), ("hour",timedelta(hours=1)),
                           ("second",timedelta(seconds=1))):
            with self.subTest(unit=unit):
                with self.assertRaisesRegex(pricing.Invalid, "Продлите подписку"):
                    self._cost(unit,"client",step-timedelta.resolution)
                self.assertGreater(self._cost(unit,"service",timedelta.resolution),0)
                self.assertEqual(self._cost(unit,"client",timedelta(days=30)), Decimal("100.00"))
        with self.assertRaisesRegex(pricing.Invalid, "Продлите подписку"):
            self._cost("second","client",timedelta(seconds=1))
        with self.assertRaisesRegex(pricing.Invalid, "Продлите подписку"):
            self._cost("hour","half_up",timedelta(minutes=20))
        with self.assertRaisesRegex(pricing.Invalid, "Продлите подписку"):
            self._cost("hour","service",timedelta(days=1),"0")
        with self.assertRaises(pricing.Invalid):
            self._cost("day","service",timedelta(0))

    def test_invalid_proration_policy(self):
        for unit, mode in (("minute","client"), ("day","half_even")):
            with self.assertRaises(pricing.Invalid):
                self._cost(unit,mode,timedelta(days=1))

    def test_cache_guard(self):
        state = dict(allowed=True,revision=2,ends_at=datetime.now(UTC)+timedelta(days=1))
        self.assertTrue(sub_cache.valid_term_entry(dict(access_revision=2),state))
        for change in (dict(allowed=False),dict(revision=3),dict(ends_at=datetime.now(UTC))):
            self.assertFalse(sub_cache.valid_term_entry(dict(access_revision=2),{**state,**change}))
        self.assertFalse(sub_cache.valid_term_entry({},state))
        self.assertEqual(hwid_connections.cap_for("term",3,plan_slots=10),3)


@unittest.skipUnless(os.getenv("DB_NAME")=="imperia_terms_test","requires disposable PostgreSQL")
class Periods(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from core import db
        c = self.c = await db.connect()
        self.addAsyncCleanup(c.close)
        self.assertEqual(await c.fetchval("SELECT current_database()"),"imperia_terms_test")
        tx = c.transaction()
        await tx.start()
        async def rollback():
            await tx.rollback()
        self.addAsyncCleanup(rollback)
        self.uid=8545
        await c.execute("INSERT INTO users(user_id) VALUES($1)",self.uid)
        self.pool = await c.fetchval("SELECT pool_id FROM pool_servers ORDER BY pool_id LIMIT 1")
        self.server = await c.fetchval("SELECT server_id FROM pool_servers WHERE pool_id=$1",self.pool)
        self.plan = dict(name='QA term',duration_days=30,is_active=True,is_private=True,
                         pool_ids=[self.pool],base_tickets=4,data_quota_gb=2,
                         tiers=[dict(devices=1,price='150'),dict(devices=3,price='250'),
                                dict(devices=5,price='350',data_quota_gb='5')])
        self.pid = (await tariffs.save(c,tariffs.Plan(**self.plan)))["id"]

    async def act(self,op="grant",**kwargs):
        if op=="grant":
            kwargs.setdefault("plan_id",self.pid)
        kwargs.setdefault("request_id",uuid4())
        return await sub.execute(self.c,uid=self.uid,operation=op,actor="test",**kwargs)

    async def detail(self,sid):
        return await self.c.fetchrow("""
            SELECT d.id,d.user_count,d.expires_at,d.is_paused,d.term_used_bytes,d.term_blocked,
                   s.next_tier,s.paid_until,s.sync_state,p.tier,p.terms,p.starts_at,p.ends_at,p.quota_gb
            FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
            JOIN devices d ON d.id=s.device_id WHERE s.id=$1
        """,sid)

    async def test_idempotent_private_grant_upgrade_and_delayed_downgrade(self):
        from stores import users_store
        self.assertIsNone(await users_store.selectable_plan(self.c,self.pid,self.uid))
        key = uuid4()
        grant = await self.act(tier=3,request_id=key,settlement='250')
        self.assertEqual(grant,await self.act(tier=3,request_id=key,settlement='250'))
        with self.assertRaises(pricing.Invalid):
            await self.act(tier=5,request_id=key)
        sid = grant["id"]
        d = await self.detail(sid)
        self.assertEqual(d["ends_at"]-d["starts_at"],timedelta(days=30))
        self.assertEqual(await self.c.fetchval("SELECT count(*) FROM subscriptions WHERE user_id=$1",self.uid),1)
        await self.c.execute("UPDATE devices SET term_used_bytes=777 WHERE id=$1",d["id"])
        await self.c.execute("UPDATE plans SET price_tiers=$2::jsonb WHERE id=$1",self.pid,
                             '{"1":"150","3":"300","5":"600"}')
        await self.c.execute("""
            UPDATE billing_settings SET upgrade_proration_unit='hour',upgrade_proration_rounding='client'
        """)
        estimate = await sub.quote(self.c,self.uid,sid,5)
        # Just after activation 719 full hours remain out of 720.
        self.assertEqual(estimate["amount"],"99.86")
        await self.act("upgrade",sid=sid,tier=5,settlement=estimate["amount"])
        after = await self.detail(sid)
        self.assertEqual(after["term_used_bytes"],777)
        self.assertEqual(after["user_count"],5)
        self.assertEqual(after["expires_at"],d["expires_at"])
        await self.act("down",sid=sid,tier=1)
        await self.act("cancel_down",sid=sid)
        self.assertIsNone((await self.detail(sid))["next_tier"])
        await self.act("down",sid=sid,tier=1)
        await self.c.execute("""
            INSERT INTO device_hwids(device_id,hwid) SELECT $1,'hwid-'||n FROM generate_series(1,5)n
        """,d["id"])
        slots = (await sub.overview(self.c,self.uid))["items"][0]["slots"]
        await self.act("down",sid=sid,tier=1,keep=[slots[-1]["key"]])
        first = await self.act("renew",sid=sid)
        self.assertTrue(first["scheduled"])
        current = await self.detail(sid)
        self.assertEqual(current["user_count"],5)
        self.assertEqual(current["paid_until"],d["ends_at"]+timedelta(days=30))
        await sub.advance(self.c,sid,d["ends_at"])
        latest = await self.detail(sid)
        self.assertEqual(latest["user_count"],1)
        self.assertEqual(latest["term_used_bytes"],0)
        self.assertEqual(await self.c.fetchval(
            "SELECT count(*) FROM subscription_slot_history WHERE subscription_id=$1",sid),4)
        self.assertEqual(await self.c.fetchval("SELECT hwid FROM devices WHERE id=$1",d["id"]),"hwid-5")

    async def test_trial(self):
        from stores import trial_store
        for enabled,price in ((False,'0'),(True,'3.50'),(True,'0')):
            await tariffs.save_trial(self.c,tariffs.Trial(enabled=enabled,price=price,
                device_limit=3,duration_days=7,pool_ids=[self.pool]))
            if not enabled or price!='0':
                with self.assertRaises(trial_store.TrialError):
                    await trial_store.grant_trial(self.c,self.uid)
                self.assertFalse(await self.c.fetchval("SELECT trial_granted FROM users WHERE user_id=$1",self.uid))
        grant = await trial_store.grant_trial(self.c,self.uid)
        self.assertEqual(grant["days"],7)
        with self.assertRaises(trial_store.TrialError):
            await trial_store.grant_trial(self.c,self.uid)
        self.assertEqual(await self.c.fetchval("SELECT count(*) FROM trial_claims WHERE user_id=$1",self.uid),1)
        self.assertEqual(await self.c.fetchval("SELECT user_count FROM devices WHERE id=$1",grant["device_id"]),3)

    async def test_paid_trial_without_provider(self):
        await tariffs.save_trial(self.c,tariffs.Trial(enabled=True,price=1,device_limit=1,
                                                      duration_days=1,pool_ids=[self.pool]))
        with self.assertRaises(pricing.Invalid):
            await self.act("trial",settlement="0.50")
        self.assertEqual((await self.act("trial",settlement="1"))["days"],1)
        with self.assertRaises(pricing.Invalid):
            await self.act("trial",settlement="1")

    async def test_quota_and_expiry(self):
        from stores import term_quota, device_service
        sid = (await self.act(tier=3))["id"]
        row = await self.detail(sid)
        did = row["id"]
        # Exercise only the pre-slot compatibility path. Slots are statistics-only.
        await self.c.execute("UPDATE subscriptions SET slot_mode=false WHERE id=$1",sid)
        await self.c.execute("""
            INSERT INTO device_traffic_snapshots(device_id,server_id,captured_at,delta_down_bytes)
            VALUES($1,$2,clock_timestamp(),$3)
        """,did,self.server,2*1024**3)
        self.assertEqual(await term_quota.account(self.c,device_ids=[did]),[(self.uid,did,True)])
        self.assertEqual(await term_quota.account(self.c,device_ids=[did]),[])
        await self.act("upgrade",tier=5,sid=sid)
        self.assertFalse((await self.detail(sid))["is_paused"])
        self.assertEqual(await device_service.bypass_quota_bytes(self.c,self.uid,did),(2*1024**3,5*1024**3))
        await sub.advance(self.c,sid,row["ends_at"])
        self.assertTrue((await self.detail(sid))["is_paused"])
        self.assertFalse((await sub_cache.term_access(self.c,did))["allowed"])

    async def test_gift(self):
        from stores import promo_store
        code = await promo_store.create_gift_code(self.c,until=datetime.now(UTC)+timedelta(days=2),
            grant_plan_id=self.pid,grant_days=7,grant_devices=3,max_uses=2)
        grant = await self.act(tier=3)
        first = await self.detail(grant["id"])
        res = await promo_store.activate_gift_code(self.c,self.uid,code,extend_device_id=first["id"])
        self.assertTrue(res["extended"])
        second=await self.detail(grant["id"])
        self.assertEqual(second["paid_until"]-first["paid_until"],timedelta(days=7))
        with self.assertRaises(promo_store.PromoError):
            await promo_store.activate_gift_code(self.c,self.uid,code)
        self.assertEqual(await self.c.fetchval("SELECT current_uses FROM promo_codes WHERE code=$1",code),1)

    async def test_settings(self):
        from stores.subscription_schema import migrate
        raw=await tariffs.settings(self.c)
        with self.assertRaises(ValidationError):
            tariffs.Settings(**{**raw,"referral_percent":"101"})
        settings=tariffs.Settings(**{**raw,"first_bonus":"74.31","order_ttl_minutes":13})
        await tariffs.save_settings(self.c,settings)
        with self.assertRaises(tariffs.Conflict):
            await tariffs.save_settings(self.c,settings)
        await migrate(self.c)
        self.assertEqual((await tariffs.settings(self.c))["first_bonus"],"74.31")

    async def test_proration_settings_validation_migration_and_audit(self):
        from contextlib import asynccontextmanager
        import asyncpg
        from api.admin import tariffs as api
        from stores.subscription_schema import migrate

        @asynccontextmanager
        async def acquire():
            yield self.c

        request = SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),
                                  client=SimpleNamespace(host="127.0.0.1"),headers={},
                                  app=SimpleNamespace(state=SimpleNamespace(db=SimpleNamespace(acquire=acquire))))
        original = await tariffs.settings(self.c)
        for field in ("upgrade_proration_unit", "upgrade_proration_rounding"):
            bad = {**original,field:"invalid"}
            self.assertEqual((await api.save_settings(request,bad)).status_code,400)
            with self.assertRaises(asyncpg.CheckViolationError):
                async with self.c.transaction():
                    await self.c.execute(f"UPDATE billing_settings SET {field}='invalid' WHERE id=1")
        self.assertEqual(await tariffs.settings(self.c),original)
        changed = dict(original,upgrade_proration_unit="second",upgrade_proration_rounding="half_up")
        result = await api.save_settings(request,changed)
        self.assertEqual(result["status"],"ok")
        await migrate(self.c)
        self.assertEqual(await tariffs.settings(self.c),result["settings"])
        saved = await self.c.fetchrow("""
            SELECT details->'settings'->>'upgrade_proration_unit' unit,
                   details->'settings'->>'upgrade_proration_rounding' rounding
            FROM audit_log WHERE action='billing.settings' ORDER BY id DESC LIMIT 1
        """)
        self.assertEqual(tuple(saved),("second","half_up"))
        with patch.object(sub,"audit",side_effect=RuntimeError("test")):
            reply = await api.save_settings(request,dict(result["settings"],upgrade_proration_unit="day"))
            self.assertEqual(reply.status_code,503)
        self.assertEqual(await tariffs.settings(self.c),result["settings"])

    async def test_quote_and_apply_reject_zero_before_any_change(self):
        sid = (await self.act(tier=3))["id"]
        await self.c.execute("""
            UPDATE subscription_periods SET
                starts_at=now()+interval '30 minutes'-interval '30 days',
                ends_at=now()+interval '30 minutes' WHERE subscription_id=$1
        """,sid)
        await self.c.execute("""
            UPDATE billing_settings SET upgrade_proration_unit='hour',upgrade_proration_rounding='client'
        """)
        before = await self.detail(sid)
        with self.assertRaisesRegex(pricing.Invalid,"Продлите подписку"):
            await sub.quote(self.c,self.uid,sid,5)
        with self.assertRaisesRegex(pricing.Invalid,"Продлите подписку"):
            await self.act("upgrade",sid=sid,tier=5,settlement="0.00")
        self.assertEqual(await self.detail(sid),before)
        self.assertEqual(await self.c.fetchval("""
            SELECT count(*) FROM subscription_actions WHERE subscription_id=$1 AND operation='upgrade'
        """,sid),0)
        settings = await tariffs.settings(self.c)
        await tariffs.save_settings(self.c,tariffs.Settings(**dict(settings,upgrade_proration_rounding="service")))
        self.assertEqual((await sub.quote(self.c,self.uid,sid,5))["amount"],"0.14")
        settings = await tariffs.settings(self.c)
        await tariffs.save_settings(self.c,tariffs.Settings(**dict(settings,upgrade_proration_unit="day")))
        estimate = await sub.quote(self.c,self.uid,sid,5)
        self.assertEqual(estimate["amount"],"3.34")
        result = await self.act("upgrade",sid=sid,tier=5,settlement=estimate["amount"])
        self.assertEqual((result["price"],result["unit"],result["rounding"]),("3.34","day","service"))

    async def test_rollback_on_audit_failure(self):
        with patch.object(sub,"audit",side_effect=RuntimeError("test")):
            with self.assertRaises(RuntimeError):
                await self.act(tier=3)
        self.assertEqual(await self.c.fetchval("SELECT count(*) FROM devices WHERE user_id=$1",self.uid),0)

    async def test_worker(self):
        from stores import device_service,subscription_access as access
        sid = (await self.act(tier=3))["id"]
        item=await access._prepare(self.c,sid)
        self.assertTrue(item["wanted"])
        await access._finish(self.c,item,{self.server:"timeout"})
        self.assertEqual((await self.detail(sid))["sync_state"],"error")
        await access._finish(self.c,item,{})
        self.assertEqual((await self.detail(sid))["sync_state"],"ready")
        self.assertTrue((await sub_cache.term_access(self.c,item["device_id"]))["allowed"])
        assigned=await device_service.list_plan_devices_for_resync(self.c,self.pid)
        self.assertEqual(assigned[0]["period_pools"],[self.pool])
        self.assertIn(item["device_id"],{r["id"] for r in await device_service.list_devices_needing_rebalance(self.c)})

    async def test_server_filter_and_period_snapshot(self):
        from api import web
        from stores import subscription_access as access
        sid=(await self.act(tier=3))["id"]
        await self.c.execute("DELETE FROM plan_pools WHERE plan_id=$1",self.pid)
        item=await access._prepare(self.c,sid)
        self.assertIn(self.server,item["wanted"])
        for plan_id in [self.pid,None]:
            state=dict(plan_id=plan_id,period_pools=[self.pool],assigned_server_ids=[3,8],
                       synced_server_ids=[3],term_sync="partial")
            self.assertEqual(await web._sub_servers_filter(state,"qa"),({3},False))
            state["synced_server_ids"]=[]
            self.assertEqual(await web._sub_servers_filter(state,"qa"),(set(),False))

    async def test_expired_renewal_and_disabled(self):
        sid=(await self.act(tier=3))["id"]
        await self.c.execute("""
            UPDATE subscription_periods SET starts_at=starts_at-interval '31 days',
                ends_at=ends_at-interval '31 days' WHERE subscription_id=$1
        """,sid)
        await self.c.execute("""
            UPDATE subscriptions SET paid_until=paid_until-interval '31 days',
                transition_at=transition_at-interval '31 days' WHERE id=$1
        """,sid)
        before=await self.c.fetchval("SELECT clock_timestamp()")
        await self.act("renew",sid=sid)
        d=await self.detail(sid)
        self.assertGreaterEqual(d["starts_at"],before)
        self.assertFalse(d["is_paused"])
        self.assertEqual(d["ends_at"]-d["starts_at"],timedelta(days=30))

    async def test_partial_panel_failure(self):
        from stores import subscription_access as access
        from panel import xray_api
        ctx=dict(panel_slots=asyncio.Semaphore(2),panel_locks={})
        async def panel(*a,servers_filter,**kw):
            if 1 in servers_filter:
                raise TimeoutError
            return ["ok"],[]
        item=dict(old=set(),wanted={1,2},device_id="qa",panel_email="qa",
                  client_uuid=None,title="QA")
        with patch.object(xray_api,"get_active_servers",return_value=[{"id":1},{"id":2}]), \
             patch.object(xray_api,"add_client_to_all_servers",side_effect=panel), \
             patch.object(xray_api,"toggle_client_enable",return_value=(True,"")) as toggle:
            self.assertEqual(await access._deliver(ctx,item),{1:"TimeoutError"})
            self.assertEqual(toggle.await_count,1)

    async def test_disallow_stale_access(self):
        from api import web
        req=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=self.c)))
        grant=await self.act(tier=1)
        d=await self.detail(grant["id"])
        with patch.object(web,"_sub_failsoft_response",new_callable=AsyncMock) as fallback:
            response=await web.get_subscription(req,d["id"])
            self.assertEqual(response.status_code,403)
            await self.c.execute("UPDATE subscriptions SET sync_state='ready' WHERE id=$1",grant["id"])
            await self.c.execute("UPDATE devices SET is_paused=true WHERE id=$1",d["id"])
            response=await web.get_subscription(req,d["id"])
            self.assertEqual(response.status_code,403)
            fallback.assert_not_awaited()

    async def test_reject_legacy_purchase(self):
        from stores import device_service
        await self.c.execute("UPDATE plans SET is_private=false WHERE id=$1",self.pid)
        with self.assertRaises(device_service.DeviceError):
            await device_service.add_device(self.c,self.uid,'QA','android',plan_id=self.pid)
        self.assertEqual(await self.c.fetchval("SELECT count(*) FROM devices WHERE user_id=$1",self.uid),0)
