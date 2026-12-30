"""PostgreSQL regression tests. Run only on a fresh isolated tariff test database."""
from datetime import UTC
import os
import unittest

from pydantic import ValidationError

from stores import tariffs


def offer(**changes):
    values = dict(name="Месяц", duration_days=30, is_active=True, pool_ids=[],
                  tiers=[dict(devices=1, price="99.90"), dict(devices=5, price="500")])
    return tariffs.Plan(**{**values, **changes})


class ValidationTest(unittest.TestCase):
    def test_exact_price_and_ranges(self):
        plan = offer(duration_days=365, tiers=[{"devices": 17, "price": "250,01"}])
        self.assertEqual(str(plan.tiers[0].price), "250.01")
        self.assertEqual(plan.base_tickets, 0)
        self.assertIsNone(plan.data_quota_gb)
        self.assertIsNone(offer(data_quota_gb="0").data_quota_gb)
        self.assertFalse(plan.is_private)
        for bad in (dict(data_quota_gb="-1"), dict(data_quota_gb="0.001"), dict(data_quota_gb="NaN"),
                    dict(is_private="true"), dict(name="  "), dict(duration_days=0), dict(duration_days=True), dict(base_tickets=-1),
                    dict(pool_ids=[1, 1]), dict(tiers=[]), dict(billing_period="month"),
                    dict(tiers=[{"devices": 3, "price": "7"}] * 2),
                    dict(tiers=[{"devices": 0, "price": "7"}]),
                    dict(tiers=[{"devices": 1, "price": "1.234"}]),
                    dict(tiers=[{"devices": 1, "price": "NaN"}]),
                    dict(tiers=[{"devices": 1, "price": "-1"}])):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                offer(**bad)
        with self.assertRaises(ValidationError):
            tariffs.Trial(enabled=True, duration_days=1, device_limit=0, price="0", pool_ids=[])


@unittest.skipUnless(os.environ.get("DB_NAME") == "imperia_tariffs_test", "isolated tariff database only")
class StoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from core import db

        conn = await db.connect()
        self.addAsyncCleanup(conn.close)
        self.assertEqual(await conn.fetchval("SELECT current_database()"), "imperia_tariffs_test")
        tx = conn.transaction()
        await tx.start()
        async def rollback():
            await tx.rollback()

        self.addAsyncCleanup(rollback)
        from stores import customer_schema
        await customer_schema.migrate(conn)
        self.conn = conn

    async def test_roundtrip(self):
        conn = self.conn
        self.assertEqual((await tariffs.catalog(conn))["items"], [])
        # Test-only fixtures. This transaction always rolls back.
        pools = [await conn.fetchval("INSERT INTO server_pools(name) VALUES($1) RETURNING id", name)
                 for name in ("Test pool A", "Test pool B")]
        original = await conn.fetch("SELECT * FROM server_pools ORDER BY id")
        first = await tariffs.save(conn, offer(pool_ids=pools))
        pid = first["id"]
        other = await tariffs.save(conn, offer(name="Неделя", duration_days=7, sort_order=-1))
        listing = await tariffs.catalog(conn)
        self.assertEqual([x["id"] for x in listing["items"]], [other["id"], pid])
        self.assertEqual(listing["items"][1]["pool_ids"], pools)
        self.assertEqual(listing["items"][1]["tiers"][0], {"devices": 1, "price": "99.90", "data_quota_gb": None})
        await tariffs.save(conn, offer(id=pid, duration_days=91, description="Новый срок", is_active=False,
                                       base_tickets=4, pool_ids=pools[1:], tiers=[dict(devices=9, price="750.51")]))
        with self.assertRaises(tariffs.Conflict):
            await tariffs.save(conn, offer(id=pid, pool_ids=[2147483647]))
        edited = (await tariffs.catalog(conn))["items"][1]
        self.assertEqual(edited["duration_days"], 91)
        self.assertEqual(edited["base_tickets"], 4)
        self.assertEqual(edited["pool_ids"], pools[1:])
        self.assertFalse(edited["is_active"])
        self.assertEqual(edited["tiers"], [{"devices": 9, "price": "750.51", "data_quota_gb": None}])
        self.assertTrue((await tariffs.toggle(conn, tariffs.PlanID(id=pid)))["is_active"])
        for enabled, price, links in [(True, "0.00", pools[:1]), (False, "1.75", pools)]:
            await tariffs.save_trial(conn, tariffs.Trial(enabled=enabled, duration_days=3, device_limit=2,
                                                         price=price, pool_ids=links))
            trial = (await tariffs.catalog(conn))["trial"]
            self.assertEqual(trial, dict(enabled=enabled, duration_days=3, device_limit=2,
                                         price=price, pool_ids=links))
        for item in (first, other):
            await tariffs.delete(conn, tariffs.PlanID(**item))
        self.assertEqual((await tariffs.catalog(conn))["items"], [])
        self.assertEqual(await conn.fetchval("SELECT count(*) FROM plan_pools"), 0)
        self.assertEqual(await conn.fetch("SELECT * FROM server_pools ORDER BY id"), original)
        self.assertEqual(await conn.fetchval("SELECT count(*) FROM trial_settings"), 1)

    async def test_private_grant_and_gift(self):
        from datetime import datetime, timedelta
        from stores import users_store, promo_store

        conn = self.conn
        await conn.execute("INSERT INTO users(user_id) VALUES(17)")
        pool = await conn.fetchval("INSERT INTO server_pools(name) VALUES('QA pool') RETURNING id")
        pid = (await tariffs.save(conn, offer(pool_ids=[pool], is_private=True, data_quota_gb="1,25")))["id"]
        self.assertTrue((await tariffs.catalog(conn))["items"][0]["is_private"])
        self.assertEqual(await users_store.get_plans(conn), [])
        self.assertIsNone(await users_store.get_default_plan(conn))
        self.assertEqual(await users_store.get_plans_for_user(conn, 17), [])
        self.assertIsNone(await users_store.selectable_plan(conn, pid, 17))
        self.assertIsNone(await users_store.selectable_plan(conn, pid, None))
        await users_store.grant_plan_access(conn, 17, pid)
        self.assertEqual((await users_store.selectable_plan(conn, pid, 17))["data_quota_gb"], 1.25)
        await users_store.revoke_plan_access(conn, 17, pid)
        code = await promo_store.create_gift_code(conn, grant_plan_id=pid, until=datetime.now(UTC)+timedelta(days=7))
        self.assertEqual(await conn.fetchval("SELECT grant_plan_id FROM promo_codes WHERE code=$1", code), pid)
        self.assertIsNone(await users_store.selectable_plan(conn, pid, 17))
        from unittest.mock import patch
        with patch("stores.server_store.resolve_servers_for_plan", return_value=[1]):
            result = await promo_store.activate_gift_code(conn, 17, code)
            self.assertFalse(result["extended"])
            row = await conn.fetchrow("SELECT plan_id,user_id FROM subscriptions WHERE device_id=$1",
                                      result["device_id"])
            self.assertEqual((row["plan_id"],row["user_id"]),(pid,17))
            await conn.execute("INSERT INTO users(user_id) VALUES(18)")
            with self.assertRaises(promo_store.PromoError):
                await promo_store.activate_gift_code(conn,18,code,extend_device_id=result["device_id"])
            self.assertEqual(await conn.fetchval("SELECT current_uses FROM promo_codes WHERE code=$1",code),1)
        self.assertIsNone(await users_store.selectable_plan(conn, pid, 18))
        await tariffs.save(conn, offer(id=pid, pool_ids=[pool]))
        self.assertEqual([p["id"] for p in await users_store.get_plans(conn)], [pid])

    async def test_quota(self):
        from stores import device_service, term_quota

        conn = self.conn
        pid = (await tariffs.save(conn, offer(data_quota_gb="2.5", duration_days=7,
                tiers=[dict(devices=1, price=100), dict(devices=5, price=200, data_quota_gb="4")])))["id"]
        self.assertEqual((await tariffs.catalog(conn))["items"][0]["tiers"][1]["data_quota_gb"], 4)
        await conn.execute("INSERT INTO users(user_id) VALUES(17)")
        await conn.execute("""INSERT INTO devices(id,user_id,plan_id,user_count,activated_at,data_quota_gb_bonus)
                              VALUES('qa',17,$1,5,now()-interval '1 day',1)""", pid)
        # No server records or external calls, use only synthetic snapshot deltas.
        await conn.execute("""CREATE TEMP TABLE device_traffic_snapshots
            (id bigserial, device_id text DEFAULT 'qa', captured_at timestamptz DEFAULT now(),
             delta_up_bytes bigint, delta_down_bytes bigint) ON COMMIT DROP""")
        gb = 1024**3
        await conn.execute("INSERT INTO device_traffic_snapshots(delta_up_bytes,delta_down_bytes) VALUES($1,$2)",
                           gb, 3*gb)
        self.assertEqual(await term_quota.account(conn), [])
        self.assertEqual(await term_quota.account(conn), [])
        self.assertEqual(await device_service.bypass_quota_bytes(conn,17,'qa'), (4*gb,5*gb))
        await conn.execute("INSERT INTO device_traffic_snapshots(delta_up_bytes,delta_down_bytes) VALUES(0,$1)",gb)
        self.assertEqual(await term_quota.account(conn), [(17,"qa",True)])
        self.assertEqual(await term_quota.account(conn), [])
        self.assertEqual((await device_service.resume_device_on_sub(conn,'qa'))["reason"],"traffic_quota")
        await conn.execute("UPDATE devices SET activated_at=activated_at-interval '7 days', "
                           "term_period_start=term_period_start-interval '7 days' WHERE id='qa'")
        self.assertEqual(await term_quota.account(conn), [(17,"qa",False)])
        self.assertEqual(await device_service.bypass_quota_bytes(conn,17,'qa'),(0,4*gb))
        await conn.execute("UPDATE devices SET user_count=1 WHERE id='qa'")
        self.assertEqual(await device_service.bypass_quota_bytes(conn,17,'qa'),(0,int(2.5*gb)))
        await conn.execute("UPDATE devices SET data_quota_gb_bonus=2 WHERE id='qa'")
        await tariffs.save(conn, offer(id=pid, data_quota_gb=0))
        self.assertEqual(await term_quota.account(conn), [])
        self.assertIsNone(await device_service.bypass_quota_usage(conn,17,'qa'))
        self.assertEqual(await device_service.bypass_quota_usage_map(conn,17), {})
