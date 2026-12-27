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
from core.billing import Payment, Promo, Rules
from core.subscriptions import Tariff, Tier, TrialSettings
from stores import subscription_billing as billing, subscriptions as store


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


async def confirm(conn, *, order_id, user_id, paid_kopecks, at):
    order = await store.get_order(conn, user_id, order_id)
    assert order
    if not paid_kopecks:
        assert order.status(at) == "confirmed" and not order.cash_kopecks
        return False
    result = await store.record_payment(
        conn, order_id=order_id, payment=Payment(f"test:{order_id}:{paid_kopecks}", paid_kopecks, True),
        at=at,
    )
    if result == "review":
        raise ValueError("Unallocated payment")
    return result == "settled"


async def exercise(owner, pool, user, tariff_id, start):
    ref = uuid4()

    async def place(op, limit, paid, day, order_id):
        async with pool.acquire() as conn:
            at = start + timedelta(days=day)
            await store.create_order(conn, order_id=order_id, user_id=user, operation=op,
                                     tariff_id=tariff_id, devices=limit, at=at)
            return await confirm(conn, order_id=order_id, user_id=user,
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
        assert await confirm(conn, order_id=upgrade, user_id=user, paid_kopecks=30_000,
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
                await confirm(conn, order_id=draft.order_id, user_id=user,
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
                    assert await confirm(conn, order_id=first.order_id, user_id=user,
                                                     paid_kopecks=price, at=paid_at)
                else:
                    assert first.status(start) == "confirmed"
                trial = await store.current_period(conn, user, paid_at)
                assert trial["is_trial"] and trial["device_limit"] == 1
                assert trial["ends_at"] == paid_at + timedelta(days=7)
                assert not await confirm(conn, order_id=first.order_id, user_id=user,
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
                assert await confirm(conn, order_id=purchase.order_id, user_id=user,
                                                 paid_kopecks=90_000, at=paid_at)
                regular = await store.current_period(conn, user, trial["ends_at"])
                assert not regular["is_trial"] and regular["device_limit"] == 2
                assert regular["subscription_id"] == trial["subscription_id"]
                assert regular["starts_at"] == trial["ends_at"]
            finally:
                await tx.rollback()
    assert await store.trial_settings(pool) == before
    print("PostgreSQL: free and paid trial, frozen settings, one use and transition passed")


async def exercise_billing(conn, user, tariff_id, start):
    """Use the application role. Roll back every fixture, including admin changes."""
    inviter = -secrets.randbelow(2**50) - 1
    second = -secrets.randbelow(2**50) - 1
    code = uuid4().hex.upper()
    draw = uuid4().hex.upper()

    async def checkout(uid, op="purchase", tariff=tariff_id, devices=2, at=start, **kwargs):
        return await store.create_order(conn, user_id=uid, order_id=uuid4(), operation=op,
                                        tariff_id=tariff, devices=devices, at=at, **kwargs)

    async def pay(order, success=True, ref=None, at=None):
        event = Payment(ref or uuid4().hex, order.cash_kopecks, success)
        return await store.record_payment(conn, order_id=order.order_id,
                                          payment=event, at=at or order.created_at)

    async def reject(coro, message):
        try:
            await coro
        except ValueError as exc:
            assert message in str(exc), exc
        else:
            raise AssertionError(f"Expected rejection: {message}")

    tx = conn.transaction()
    await tx.start()
    try:
        await conn.executemany("INSERT INTO users(user_id) VALUES ($1)", [(inviter,), (second,)])
        await billing.save_rules(conn, Rules())
        assert await billing.rules(conn) == Rules()
        await reject(billing.bind_referrer(conn, user, user), "Self")
        assert await billing.bind_referrer(conn, user, inviter)
        assert not await billing.bind_referrer(conn, user, second)
        assert await billing.bind_referrer(conn, second, inviter)
        trial_id = await store.configure_trial(conn, TrialSettings(True, 1, 10_000))
        trial = await checkout(user, "trial", trial_id, 1)
        assert await pay(trial) == "settled"
        assert await billing.balance(conn, inviter) == 0
        paid_trial_id = await store.configure_trial(conn, TrialSettings(True, 1, 10_001))
        paid_trial = await checkout(second, "trial", paid_trial_id, 1)
        assert await pay(paid_trial) == "settled"
        assert await billing.balance(conn, inviter) == 5000

        await billing.issue_promo(conn, Promo(code, "percent", 1000, 1, start + timedelta(days=2)), start)
        draft = await checkout(user, promo_code=code.lower())
        assert draft.discount_kopecks == 9000 and draft.cash_kopecks == 81_000
        await reject(checkout(second, promo_code=code), "limit")
        assert await pay(draft, False) == "failed"
        assert await pay(draft) == "review"
        assert await billing.balance(conn, inviter) == 5000
        order = await checkout(user, promo_code=code)
        ref = uuid4().hex
        assert await pay(order, ref=ref) == "settled"
        assert await pay(order, ref=ref) == "duplicate"
        assert await pay(order) == "review"
        assert await billing.balance(conn, inviter) == 10_000
        await reject(checkout(second, promo_code=code), "limit")
        assert next(p for p in await billing.promos(conn) if p["code"] == code)["redeemed"] == 1
        await billing.disable_promo(conn, code)

        upgrade = await checkout(user, "upgrade", devices=5, at=start + timedelta(days=61))
        assert upgrade.cash_kopecks == 30_000 and await pay(upgrade) == "settled"
        assert await billing.balance(conn, inviter) == 13_000
        assert await billing.balance(conn, user) == 0
        assert await billing.balance(conn, second) == 0
        for source, kind, amount in ((order, "first", 5000), (upgrade, "share", 3000)):
            entry = await conn.fetchrow(
                """SELECT user_id, payer_id, kind, amount_kopecks FROM referral_entries
                   WHERE order_id=$1""", source.order_id,
            )
            assert tuple(entry) == (inviter, user, kind, amount)
        print("Referral: only the inviter received the first bonus and subsequent share")
        custom = Rules(50, 20, 1250, draw)
        await billing.save_rules(conn, custom)
        assert await billing.rules(conn) == custom
        await reject(checkout(inviter, referral_kopecks=100), "disabled")
        await billing.save_rules(conn, Rules(50, 20, 1250, draw, True))
        await reject(checkout(inviter, referral_kopecks=13_001), "Insufficient")
        mixed = await checkout(inviter, referral_kopecks=10_000)
        assert mixed.draw_code == draw and mixed.cash_kopecks == 80_000
        await billing.save_rules(conn, custom)
        assert await pay(mixed) == "review"
        assert await billing.balance(conn, inviter) == 13_000

        await billing.save_rules(conn, Rules(50, 20, 1250, draw, True))
        fixed = uuid4().hex
        await billing.issue_promo(conn, Promo(fixed, "fixed", 1000, 5, start + timedelta(days=90)), start)
        mixed = await checkout(inviter, referral_kopecks=10_000, promo_code=fixed)
        assert mixed.cash_kopecks == 79_000
        await reject(pay(mixed, ref=ref), "conflict")
        assert await pay(mixed) == "settled"
        assert await billing.balance(conn, inviter) == 3000
        await reject(checkout(inviter, "renew", promo_code=fixed), "limit")
        full = uuid4().hex
        await billing.issue_promo(conn, Promo(full, "fixed", 87_000, 3, start + timedelta(days=3)), start)
        covered = await checkout(inviter, "renew", referral_kopecks=3000, promo_code=full)
        assert covered.cash_kopecks == 0 and covered.status(start) == "confirmed"
        assert await billing.balance(conn, inviter) == 0
        renewal = await checkout(user, "renew", promo_code=fixed, at=start + timedelta(days=62))
        assert await pay(renewal) == "settled"
        assert await billing.balance(conn, inviter) == 11_125
        assert await conn.fetchval(
            "SELECT paid_kopecks FROM subscription_orders WHERE order_id=$1", mixed.order_id,
        ) == 79_000
        print("Billing: trial threshold, rewards, draw, mixed payments, promos and review passed")
    finally:
        await tx.rollback()


async def exercise_last_promo(owner, pool, tariff_id, start):
    """Two committed accounts competing for one claim on independent connections."""
    buyers = [-secrets.randbelow(2**50) - 1 for _ in range(2)]
    inviter = -secrets.randbelow(2**50) - 1
    code = uuid4().hex.upper()
    async with owner.transaction():
        await owner.execute("INSERT INTO users(user_id) VALUES ($1)", inviter)
        await owner.executemany("INSERT INTO users(user_id,invited_by) VALUES ($1,$2)",
                                [(buyer, inviter) for buyer in buyers])
        await billing.issue_promo(owner, Promo(code, "fixed", 100, 1, start + timedelta(days=1)), start)

    async def claim(uid):
        async with pool.acquire() as conn:
            try:
                return await store.create_order(
                    conn, order_id=uuid4(), user_id=uid, operation="purchase",
                    tariff_id=tariff_id, devices=2, at=start, promo_code=code,
                )
            except ValueError as exc:
                assert "limit" in str(exc)
                return None

    async def notify(invoice, event):
        async with pool.acquire() as conn:
            return await store.record_payment(conn, order_id=invoice.order_id, payment=event, at=start)

    try:
        results = await asyncio.gather(*(claim(uid) for uid in buyers))
        winner, = [order for order in results if order]
        invoice = winner.invoice_at(start)
        assert invoice.amount_kopecks == 89_900
        event = Payment(uuid4().hex, invoice.amount_kopecks, True)
        outcomes = await asyncio.gather(*(notify(invoice, event) for _ in range(4)))
        assert outcomes.count("settled") == 1 and outcomes.count("duplicate") == 3
        reward = (await billing.rules(pool)).reward(invoice.amount_kopecks, qualified=False)
        assert await billing.balance(pool, inviter) == (reward[1] if reward else 0)
        assert await pool.fetchval("SELECT count(*) FROM referral_entries WHERE user_id=$1",
                                   inviter) == int(reward is not None)
        print("Billing: one promo winner, one settlement and idempotent referral award passed")
    finally:
        async with owner.transaction():
            await owner.execute("DELETE FROM referral_entries WHERE user_id=$1", inviter)
            await owner.execute(
                """DELETE FROM subscription_payments WHERE order_id IN
                   (SELECT order_id FROM subscription_checkouts WHERE promo_code=$1)""", code,
            )
            await owner.execute("DELETE FROM subscription_checkouts WHERE promo_code=$1", code)
            await owner.execute("DELETE FROM subscription_promos WHERE code=$1", code)
            for table in ("subscription_orders", "subscription_periods"):
                await owner.execute(
                    f"""DELETE FROM {table} WHERE subscription_id IN
                        (SELECT id FROM subscriptions WHERE user_id=ANY($1))""", buyers,
                )
            await owner.execute("DELETE FROM subscriptions WHERE user_id=ANY($1)", buyers)
            await owner.execute("DELETE FROM users WHERE user_id=ANY($1)", buyers + [inviter])


async def run(with_redis):
    owner = await asyncpg.connect(
        host=imperia.HOST, port=imperia.PG_PORT, database=imperia.DATABASE,
        user=imperia.OWNER, password=imperia.secret("OWNER_PASSWORD"), ssl=False,
    )
    try:
        assert await owner.fetchval("SELECT current_setting('imperia.profile',true)") == "test"
        assert await owner.fetchval("SELECT max(version) FROM imperia_meta.migrations") == 4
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
                async with pool.acquire() as conn:
                    await exercise_billing(conn, user, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await exercise_last_promo(owner, pool, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await exercise_trial(pool, user, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await exercise(owner, pool, user, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await check_pages(pool, name, with_redis)
            finally:
                # Delete only this run's unique test data, never flush a DB.
                async with owner.transaction():
                    sub = await owner.fetchval("SELECT id FROM subscriptions WHERE user_id=$1", user)
                    await owner.execute(
                        """DELETE FROM subscription_payments WHERE order_id IN
                           (SELECT order_id FROM subscription_checkouts WHERE user_id=$1)""", user,
                    )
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
