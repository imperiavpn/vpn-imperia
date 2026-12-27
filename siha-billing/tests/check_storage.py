"""Opt-in live checks against VPN Imperia test storage. Not collected by offline pytest."""
import argparse
import asyncio
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import secrets
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if os.environ.get("IMPERIA_PROFILE") != "test" or not __debug__:
    raise RuntimeError("Requires IMPERIA_PROFILE=test and enabled assertions")
os.environ["IMPERIA_PROCESS"] = "web"

from core import imperia, offline
offline.install()

import asyncpg
import httpx
from core import db, redis_store
from core.subscriptions import Tariff, Tier, TrialSettings
from stores import subscriptions as store


async def check_redis():
    key = f"imperia:test:{uuid4()}"
    for i in range(5):
        async with redis_store.create_pubsub_client(i) as client:
            assert await client.ping() and await client.get(key) is None
            assert await client.set(key, str(i), nx=True, ex=60)
            assert 0 < await client.ttl(key) <= 60
    for i in range(5):
        async with redis_store.create_pubsub_client(i) as client:
            assert await client.getdel(key) == str(i)
    await redis_store.setex(key, "one-time", 30)
    claims = await asyncio.gather(redis_store.getdel(key), redis_store.getdel(key))
    assert claims.count("one-time") == 1 and claims.count(None) == 1
    async with redis_store.create_pubsub_client() as sub, redis_store.create_pubsub_client() as pub:
        async with sub.pubsub() as ps:
            await ps.subscribe(key)
            assert (await ps.get_message(timeout=3))["type"] == "subscribe"
            assert await pub.publish(key, "sample") == 1
            message = await ps.get_message(timeout=3)
            assert message["channel"] == key and message["data"] == "sample"
    print("Redis: five isolated databases, TTL, GETDEL and Pub/Sub passed")


async def check_pages(pool, name, with_redis):
    from api import web
    web.app.state.db = pool
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=imperia.SITE) as client:
        for path in ("/", "/pricing"):
            res = await client.get(path)
            assert res.status_code == 200 and name in res.text, (path, res.status_code)
            assert "90 дн. · 2 устр. — 900 ₽ / 5 устр. — 1800 ₽" in res.text
        if with_redis:
            ready = await client.get("/health/ready")
            assert ready.status_code == 200 and ready.json() == {"status": "ready"}
            print("ASGI: /health/ready 200, PostgreSQL + Redis")
    print("Web catalogue: / and /pricing passed")


async def exercise(owner, pool, user, tariff_id, start):
    ref = uuid4()

    async def place(op, limit, paid, day, order_id):
        async with pool.acquire() as conn:
            at = start + timedelta(days=day)
            await store.create_order(conn, order_id=order_id, user_id=user, operation=op,
                                     tariff_id=tariff_id, devices=limit, at=at)
            return await store.confirm_order(conn, order_id=order_id, user_id=user,
                                              paid_kopecks=paid, at=at)

    async def reject(op, count, price, day, order_id):
        try:
            await place(op, count, price, day, order_id)
        except ValueError:
            return
        raise AssertionError("Invalid order accepted")

    await reject("purchase", 2, 1, 0, ref)
    assert not await pool.fetchval("SELECT 1 FROM subscriptions WHERE user_id=$1", user)
    results = await asyncio.gather(*(place("purchase", 2, 90_000, 0, ref) for _ in range(4)))
    assert results.count(True) == 1 and results.count(False) == 3
    await reject("purchase", 5, 180_000, 0, ref)
    await reject("purchase", 2, 90_000, 0, uuid4())
    upgrade = uuid4()
    await reject("upgrade", 5, 29_999, 60, upgrade)
    pending = await store.get_order(pool, user, upgrade)
    assert await store.pending_order(pool, user, pending.created_at) == pending
    assert pending.due_kopecks == 30_000 and pending.previous_limit == 2
    assert (await store.current_period(pool, user, pending.created_at))["device_limit"] == 2
    assert not await store.get_order(pool, user - 1, upgrade)
    await reject("renew", 2, 90_000, 60, uuid4())
    async with pool.acquire() as conn:
        assert await store.confirm_order(conn, order_id=upgrade, user_id=user, paid_kopecks=30_000,
                                         at=pending.created_at + timedelta(minutes=10))
    assert await store.pending_order(pool, user, pending.created_at + timedelta(minutes=11)) is None
    assert not await place("upgrade", 5, 30_000, 61, upgrade)
    await reject("upgrade", 2, 0, 61, uuid4())
    renewal = uuid4()
    renewals = await asyncio.gather(*(place("renew", 2, 90_000, 61, renewal) for _ in range(3)))
    assert renewals.count(True) == 1
    assert not await place("purchase", 2, 90_000, 80, ref)
    current = await store.current_period(pool, user, start + timedelta(days=89))
    assert current["device_limit"] == 5 and not current["auto_renew"]
    next_term = await store.current_period(pool, user, current["ends_at"])
    assert next_term["device_limit"] == 2 and next_term["starts_at"] == current["ends_at"]
    assert next_term["ends_at"] == start + timedelta(days=180)
    assert await store.current_period(pool, user, next_term["ends_at"]) is None
    async with pool.acquire() as conn:
        for cancel in (True, False):
            draft = await store.create_order(
                conn, order_id=uuid4(), user_id=user, operation="renew", tariff_id=tariff_id,
                devices=2, at=next_term["ends_at"] + timedelta(hours=int(not cancel)),
            )
            if cancel:
                assert await store.cancel_order(conn, order_id=draft.order_id, user_id=user,
                                               at=draft.created_at)
            try:
                await store.confirm_order(conn, order_id=draft.order_id, user_id=user,
                                          paid_kopecks=90_000,
                                          at=draft.created_at if cancel else draft.expires_at)
            except ValueError:
                pass
            else:
                raise AssertionError("Closed order extended the subscription")
    assert await place("renew", 2, 90_000, 182, uuid4())
    latest = await store.current_period(pool, user, start + timedelta(days=182))
    assert latest["ends_at"] == start + timedelta(days=272)
    assert latest["subscription_id"] == current["subscription_id"]
    assert await owner.fetchval(
        "SELECT count(*) FROM subscription_orders WHERE subscription_id=$1",
        current["subscription_id"]) == 4
    try:
        await pool.execute("UPDATE subscription_orders SET paid_kopecks=0 WHERE order_id=$1", ref)
    except asyncpg.InsufficientPrivilegeError:
        pass
    else:
        raise AssertionError("Application can overwrite order history")
    try:
        await owner.execute(
            """INSERT INTO subscription_periods (subscription_id, starts_at, ends_at,
                    tariff_id, duration_days, device_limit, total_kopecks)
               SELECT subscription_id, starts_at, ends_at, tariff_id, duration_days,
                      device_limit, total_kopecks FROM subscription_periods WHERE id=$1""",
            current["id"],
        )
    except asyncpg.ExclusionViolationError:
        pass
    else:
        raise AssertionError("Database accepted overlapping terms")
    print("PostgreSQL: concurrency, replay, upgrade, renewal, expiry and overlap checks passed")


async def exercise_trial(pool, user, tariff_id, start):
    # Roll back all changes to the admin offer, including its enabled state.
    before = await store.trial_settings(pool)
    async with pool.acquire() as conn:
        for price in (0, 1005):
            tx = conn.transaction()
            await tx.start()
            try:
                settings = TrialSettings(True, 7, price)
                trial_id = await store.configure_trial(conn, settings)
                assert await store.trial_settings(conn) == (trial_id, settings)
                assert all(t["id"] != trial_id for t in await store.catalogue(conn))

                async def begin(ref, when, version):
                    return await store.create_order(
                        conn, order_id=ref, user_id=user, operation="trial",
                        tariff_id=version, devices=1, at=when,
                    )

                disabled = await store.configure_trial(conn, TrialSettings(False, 7, price))
                for version in (trial_id, disabled):
                    try:
                        await begin(uuid4(), start, version)
                    except ValueError as exc:
                        assert "unavailable" in str(exc)
                    else:
                        raise AssertionError("Inactive trial accepted")
                trial_id = await store.configure_trial(conn, settings)
                first = await begin(uuid4(), start, trial_id)
                assert first.due_kopecks == price
                assert await begin(first.order_id, start, trial_id) == first
                paid_at = start + timedelta(minutes=2) if price else start
                if price:
                    assert first.status(start) == "pending"
                    assert await store.current_period(conn, user, start) is None
                    await store.configure_trial(conn, TrialSettings(False, 10, 0))
                    assert await store.confirm_order(conn, order_id=first.order_id, user_id=user,
                                                     paid_kopecks=price, at=paid_at)
                else:
                    assert first.status(start) == "confirmed"
                trial = await store.current_period(conn, user, paid_at)
                assert trial["is_trial"] and trial["device_limit"] == 1
                assert trial["ends_at"] == paid_at + timedelta(days=7)
                assert not await store.confirm_order(conn, order_id=first.order_id, user_id=user,
                                                      paid_kopecks=price, at=paid_at)
                trial_id = await store.configure_trial(conn, settings)
                try:
                    await begin(uuid4(), trial["ends_at"], trial_id)
                except ValueError:
                    pass
                else:
                    raise AssertionError("Trial granted twice")
                purchase = await store.create_order(
                    conn, order_id=uuid4(), user_id=user, operation="purchase",
                    tariff_id=tariff_id, devices=2, at=paid_at,
                )
                assert await store.confirm_order(conn, order_id=purchase.order_id, user_id=user,
                                                 paid_kopecks=90_000, at=paid_at)
                regular = await store.current_period(conn, user, trial["ends_at"])
                assert not regular["is_trial"] and regular["device_limit"] == 2
                assert regular["subscription_id"] == trial["subscription_id"]
                assert regular["starts_at"] == trial["ends_at"]
            finally:
                await tx.rollback()
    assert await store.trial_settings(pool) == before
    print("PostgreSQL: free and paid trial, frozen settings, one use and transition passed")


async def run(with_redis):
    owner = await asyncpg.connect(
        host=imperia.HOST, port=imperia.PG_PORT, database=imperia.DATABASE,
        user=imperia.OWNER, password=imperia.secret("OWNER_PASSWORD"), ssl=False,
    )
    try:
        assert await owner.fetchval("SELECT current_setting('imperia.profile',true)") == "test"
        assert await owner.fetchval("SELECT max(version) FROM imperia_meta.migrations") == 3
        if with_redis:
            await check_redis()
        async with await db.create_pool(min_size=1, max_size=5) as pool:
            user = -secrets.randbelow(2**50) - 1
            name = f"Fixture {uuid4().hex}"
            async with owner.transaction():
                await owner.execute("INSERT INTO users(user_id) VALUES ($1)", user)
                tariff_id = await store.create_tariff(
                    owner, Tariff(name, 90, (Tier(2, 90_000), Tier(5, 180_000))), active=True,
                )
            try:
                await exercise_trial(pool, user, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await exercise(owner, pool, user, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await check_pages(pool, name, with_redis)
            finally:
                # Delete only this run's unique test data, never flush a DB.
                async with owner.transaction():
                    sub = await owner.fetchval("SELECT id FROM subscriptions WHERE user_id=$1", user)
                    await owner.execute("DELETE FROM subscription_checkouts WHERE user_id=$1", user)
                    await owner.execute("DELETE FROM subscription_orders WHERE subscription_id=$1", sub)
                    await owner.execute("DELETE FROM subscription_periods WHERE subscription_id=$1", sub)
                    await owner.execute("DELETE FROM subscriptions WHERE user_id=$1", user)
                    await owner.execute("DELETE FROM users WHERE user_id=$1", user)
                    await owner.execute("DELETE FROM tariffs WHERE id=$1 AND name=$2", tariff_id, name)
    finally:
        await owner.close()
    assert not offline.denied, offline.denied


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-only", action="store_true")
    asyncio.run(run(not parser.parse_args().postgres_only))
