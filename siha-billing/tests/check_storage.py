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
from core.draws import Policy as TicketPolicy
from core.draw_export import tickets
from core.simulation import Simulator
from stores import draws
from core.device_access import BLOCKED, FULL, REMOVED, UNSUPPORTED, Policy
from panel.imperia_local import LocalNodes
from stores import subscription_devices as slots
from tests.check_node_deploy import check_postgres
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


async def check_pages(pool, name, with_redis, user, tariff_id):
    from api import web
    web.app.state.db = pool
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=imperia.SITE) as client:
        for route in ("/cabinet", "/mini"):
            page = await client.get(route)
            assert page.status_code == 200 and 'src="/assets/cabinet.js"' in page.text
            assert "no-store" in page.headers["cache-control"]
            assert "/sub/" not in page.text and name not in page.text
        for path in ("/", "/pricing"):
            res = await client.get(path)
            assert res.status_code == 200 and name in res.text, (path, res.status_code)
            assert 'data-example="false"' in res.text and 'value="demo-90"' not in res.text
            assert 'data-days="90 дней"' in res.text
            assert 'data-price="900 ₽" data-devices="2 устройства"' in res.text
            assert 'data-price="1 800 ₽" data-devices="5 устройств"' in res.text
        choice = await client.get("/pricing", params={"tariff": tariff_id, "devices": 5})
        assert choice.status_code == 200 and f"{name} · 5 устройств" in choice.text
        assert "<strong data-total>1 800 ₽</strong>" in choice.text
        assert "Вариант по ссылке недоступен" not in choice.text
        if with_redis:
            ready = await client.get("/health/ready")
            assert ready.status_code == 200 and ready.json() == {"status": "ready"}
            print("ASGI: /health/ready 200, PostgreSQL + Redis")
            from core import auth, config
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                         base_url="https://" + imperia.HOST) as account:
                assert (await account.get("/draw")).status_code == 401
                token = await auth.create_session_cookie(user)
                account.cookies.set(config.SESSION_COOKIE_NAME, token)
                try:
                    assert (await account.get("/draw")).status_code == 200
                    csrf = (await account.get("/api/csrf")).json()["token"]
                    for phone in ("+00000000001", "00000000002"):
                        response = await account.post("/api/draw", headers={"X-CSRF-Token": csrf},
                                                      json={"phone": phone})
                        assert response.status_code == 200 and response.json()["phone"] == phone
                        assert (await account.get("/api/draw")).json()["phone"] == phone
                finally:
                    await auth.revoke_session(token)
                assert (await account.get("/draw")).status_code == 401
                print("ASGI: signed draw session, CSRF, phone entry and edit passed")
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
        first_draw = uuid4().hex.upper()
        await billing.save_rules(conn, Rules(active_draw=first_draw), TicketPolicy(True))
        await conn.execute("UPDATE tariffs SET base_tickets=3 WHERE id=$1", tariff_id)
        trial_id = await store.configure_trial(conn, TrialSettings(True, 1, 10_000, 1))
        trial = await checkout(user, "trial", trial_id, 1)
        assert await pay(trial) == "settled"
        assert (await draws.profile(conn, user))["tickets"] == 1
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
        await conn.execute("UPDATE tariffs SET base_tickets=12 WHERE id=$1", tariff_id)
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
        assert upgrade.base_tickets == 0
        assert (await draws.profile(conn, user))["tickets"] == 7
        assert (await draws.profile(conn, second))["tickets"] == 0
        assert await conn.fetchval(
            "SELECT remainder FROM draw_awards WHERE order_id=$1", upgrade.order_id,
        ) == 16_000
        sim = Simulator()
        assert await draws.remind(conn, first_draw, sim.telegram) == {"sent": 1, "failed": 0}
        assert [msg[0] for msg in sim.messages] == [user]
        await reject(draws.snapshot(conn, first_draw), "No tickets")
        await draws.save_phone(conn, user, "+00 (000) 000-01")
        frozen = await draws.snapshot(conn, first_draw)
        await draws.save_phone(conn, user, "00000000002", support_case=101)
        assert await conn.fetchval("SELECT count(*) FROM draw_contact_events WHERE user_id=$1", user) == 2
        assert [(n, phone) for n, _, phone in tickets(frozen)] == [
            (n, "+0000000001") for n in range(1, 8)
        ]
        assert (await draws.profile(conn, user))["phone"] == "00000000002"
        assert (await draws.remind(conn, first_draw, sim.telegram))["sent"] == 0
        custom = Rules(50, 20, 1250, draw)
        await billing.save_rules(conn, custom)
        assert await billing.rules(conn) == custom
        await reject(draws.remind(conn, first_draw, sim.telegram), "Inactive")
        assert not next(d for d in await draws.campaigns(conn) if d["code"] == draw)["extra_enabled"]
        await reject(checkout(inviter, referral_kopecks=100), "disabled")
        await billing.save_rules(conn, Rules(50, 20, 1250, draw, True))
        await reject(checkout(inviter, referral_kopecks=13_001), "Insufficient")
        mixed = await checkout(inviter, referral_kopecks=10_000)
        assert mixed.draw_code == draw and mixed.cash_kopecks == 80_000
        await billing.save_rules(conn, custom)
        assert await pay(mixed) == "review"
        assert await billing.balance(conn, inviter) == 13_000

        await billing.save_rules(conn, Rules(50, 20, 1250, draw, True))
        await billing.save_rules(conn, Rules(50, 20, 1250, draw, True), TicketPolicy(True))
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
        assert await conn.fetchval(
            "SELECT remainder FROM draw_awards WHERE order_id=$1", mixed.order_id,
        ) == 9000
        assert await conn.fetchval(
            "SELECT remainder FROM draw_awards WHERE order_id=$1", renewal.order_id,
        ) == 19000
        assert (await draws.profile(conn, inviter))["tickets"] == 26
        stats = next(d for d in await draws.campaigns(conn) if d["code"] == draw)
        assert (stats["participants"], stats["missing"], stats["tickets"], stats["eligible"]) == (2, 1, 40, 14)
        assert (await draws.remind(conn, draw, sim.telegram))["sent"] == 1
        assert sim.messages[-1][0] == inviter
        eligible = list(tickets(await draws.snapshot(conn, draw)))
        assert [(n, phone) for n, _, phone in eligible] == [(n, "00000000002") for n in range(1, 15)]
        await billing.save_rules(conn, Rules())
        assert (await draws.profile(conn, user))["tickets"] == 0
        assert list(tickets(await draws.snapshot(conn, draw))) == eligible
        print("Draws: trial, frozen tariff, upgrade carry, replay, campaign isolation, contacts and export passed")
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


async def exercise_devices(pool, user, start):
    """The main fixture has five devices until day 90 and two for the next term."""
    from api import web

    sid = await pool.fetchval("SELECT id FROM subscriptions WHERE user_id=$1", user)
    web.app.state.db = pool
    async with pool.acquire() as conn:
        initial = await slots.subscription_link(conn, user)
        assert initial == await slots.subscription_link(conn, user)
        tx = conn.transaction()
        await tx.start()
        try:
            await slots.set_policy(conn, Policy(48, 12))
            assert await slots.policy(conn) == Policy(48, 12)
        finally:
            await tx.rollback()
    settings = await slots.policy(pool)
    ttl = settings.ttl_hours
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=imperia.SITE) as client:
        path = "/sub/" + initial.rsplit("/", 1)[1]
        response = await client.get(path, headers={"X-Sub-Debug": "ignored"})
        assert response.status_code == 200 and response.json()[0]["remarks"] == UNSUPPORTED
        assert response.headers["profile-update-interval"] == str(settings.update_hours)
        assert "no-store" in response.headers["cache-control"]
        assert not await pool.fetchval(
            "SELECT count(*) FROM subscription_devices WHERE subscription_id=$1", sid,
        )
        first = await client.get(path, headers={"X-HWID": "owner-device"})
        assert first.status_code == 200 and len(first.json()) == 3
        auto, alpha, beta = first.json()
        assert auto["remarks"] == "Автовыбор"
        assert auto["outbounds"] == alpha["outbounds"] + beta["outbounds"]
        assert auto["routing"]["balancers"][0]["strategy"]["type"] == "leastPing"
        assert all(p["protocol"] == "vless" for p in auto["outbounds"])
        # Exercise the entire HTTP route through a temporary node outage. Pause
        # the last response while the owner revokes the link on another connection.
        calls = {"alpha": 0, "beta": 0}
        waiting, release = asyncio.Event(), asyncio.Event()

        class Intermittent(LocalNodes):
            def transport(self, sources):
                panel = super().transport(sources)

                async def reply(request):
                    name = request.url.host.split(".")[0]
                    calls[name] += 1
                    if calls[name] == 1 and name == "beta":
                        return httpx.Response(503)
                    if calls[name] == 3:
                        return httpx.Response(200, text="vless://invalid")
                    if calls[name] == 4 and name == "beta":
                        waiting.set()
                        await release.wait()
                    return await panel.handle_async_request(request)

                return httpx.MockTransport(reply)

        web.app.state.subscription_nodes = Intermittent()
        headers = {"X-HWID": "owner-device"}
        try:
            partial_response = await client.get(path, headers=headers)
            assert partial_response.status_code == 200 and len(partial_response.json()) == 2
            assert partial_response.json()[0]["outbounds"] == alpha["outbounds"]
            assert (await client.get(path, headers=headers)).json() == first.json()
            unavailable = await client.get(path, headers=headers)
            assert unavailable.status_code == 503 and unavailable.json() == []
            task = asyncio.create_task(client.get(path, headers=headers))
            try:
                await asyncio.wait_for(waiting.wait(), timeout=3)
                async with pool.acquire() as conn:
                    link = await asyncio.wait_for(slots.subscription_link(conn, user, renew=True), 2)
            finally:
                release.set()
                stale = await task
            assert stale.status_code == 404 and stale.json() == []
            assert calls == {"alpha": 4, "beta": 4}
        finally:
            del web.app.state.subscription_nodes
        assert link != initial and (await client.get(path)).status_code == 404
        print("3x-ui: auto/manual profiles, per-GET retry, JSON-only and concurrent URL revocation passed")
        token = link.rsplit("/", 1)[1]
        refreshed = await client.get("/sub/" + token, headers={"X-HWID": "owner-device"})
        assert refreshed.json() == first.json()

    async def get(hwid, moment, nodes=slots.NODES):
        async with pool.acquire() as conn:
            value = await slots.fetch_subscription(conn, token, hwid, at=moment, nodes=nodes)
            return value[0] if value else None

    async def clients():
        rows = await pool.fetch(
            """SELECT * FROM simulated_device_clients WHERE subscription_id=$1
               ORDER BY device_num,node""", sid,
        )
        return {(r["device_num"], r["node"]): r["client_uuid"] for r in rows}

    async def change(action, number, moment):
        async with pool.acquire() as conn:
            await slots.manage(conn, user, action, number, at=moment)

    async def maintain(moment, nodes=slots.NODES):
        async with pool.acquire() as conn:
            await slots.maintain(conn, user, at=moment, nodes=nodes)

    hour = timedelta(hours=1)
    now = start + timedelta(days=61, hours=1)
    for name in ("two", "three", "four"):
        await get(name, now)
    before = await clients()
    assert len(before) == 8
    claimants = ("five", "six", "seven")
    attempts = await asyncio.gather(*(get(name, now) for name in claimants))
    assert sum(body[0]["remarks"] == FULL for body in attempts) == 2
    assert len(await clients()) == 10
    assert await get("owner-device", now) == first.json()
    labels = await pool.fetch(
        """SELECT c.email, c.limit_ip, c.device_num, a.short_id, a.public_id
           FROM simulated_device_clients c JOIN subscription_access a USING(subscription_id)
           WHERE subscription_id=$1""", sid,
    )
    for row in labels:
        assert row["email"] == f"{row['short_id']}_{row['public_id']}_{row['device_num']}"
        assert row["limit_ip"] == 4

    initial_keys = await clients()
    await get("two", now + hour * ttl - timedelta(seconds=1))
    assert await clients() == initial_keys
    rotated = await asyncio.gather(*(get("two", now + hour * ttl) for _ in range(3)))
    assert rotated[0] == rotated[1] == rotated[2]
    keys = await clients()
    assert {k for k in keys if keys[k] != initial_keys[k]} == {(2, "alpha"), (2, "beta")}
    assert await pool.fetchval(
        "SELECT generation FROM subscription_devices WHERE subscription_id=$1 AND device_num=2", sid,
    ) == 2
    partial = LocalNodes(frozenset({"beta"}))
    assert len(await get("three", now + hour * (ttl + 1), partial)) == 2
    degraded = await clients()
    assert degraded[3, "beta"] == keys[3, "beta"] and degraded[3, "alpha"] != keys[3, "alpha"]
    offline_nodes = LocalNodes(frozenset({"alpha", "beta"}))
    assert await get("four", now + hour * (ttl + 1), offline_nodes) == []
    assert await clients() == degraded
    await maintain(now + hour * (ttl + 2))
    recovered = await clients()
    assert recovered[3, "beta"] != keys[3, "beta"]
    assert recovered[3, "alpha"] == degraded[3, "alpha"]
    assert recovered[4, "alpha"] != degraded[4, "alpha"]

    # A worker pass without a request rotates only keys that reached 72 hours.
    if ttl + 2 < 72:
        prior = await clients()
        await maintain(now + hour * 72)
        forced = await clients()
        assert {k[0] for k in forced if forced[k] != prior[k]} == {1, 5}
    race = now + hour * (ttl + 72)
    await asyncio.gather(maintain(race), get("two", race))
    assert await pool.fetchval(
        "SELECT generation FROM subscription_devices WHERE subscription_id=$1 AND device_num=2", sid,
    ) == 3

    end = start + timedelta(days=90)
    await get("three", end - 2 * hour)
    await get("four", end - hour)
    result = await slots.sweep(pool, at=end, user_id=user)
    assert result == {"checked": 1, "failed": 0}
    assert {key[0] for key in await clients()} == {3, 4}
    assert (await get("two", end))[0]["remarks"] == FULL
    await change("remove", 3, end)
    assert (await get("three", end))[0]["remarks"] == REMOVED
    assert len(await get("three", end + hour)) == 3
    await change("block", 4, end + hour)
    await change("reset", None, end + hour)
    assert not await clients()
    assert (await get("four", end + 2 * hour))[0]["remarks"] == BLOCKED
    await change("unblock", 4, end + 2 * hour)
    assert len(await get("four", end + 2 * hour)) == 3
    async with pool.acquire() as conn:
        listed = await slots.devices(conn, user, at=end + 2 * hour)
        assert len(listed) == 5 and all("hwid_hash" not in row for row in listed)
    assert await get("four", start + timedelta(days=180)) is None
    assert not await clients()
    print("Devices: signed GET, concurrent slots, per-node rotation, retry, downgrade and expiry passed")


async def check_inventory(admin, reader):
    root = "/admin/api/v1/"
    tariff = {"name": "First", "duration_days": 30, "is_active": True, "base_tickets": 2,
              "tiers": [{"device_limit": 2, "total_kopecks": 21000}, {"device_limit": 1, "total_kopecks": 10000}]}
    plans = root + "tariffs"
    assert (await reader.post(plans, json=tariff)).status_code == 403
    original = (await admin.post(plans, json=tariff)).json()["id"]
    revised = dict(tariff, previous=original, tiers=[{"device_limit": 3, "total_kopecks": 30000}], is_active=False)
    replacement = (await admin.post(plans, json=revised)).json()["id"]
    assert replacement != original
    assert (await admin.post(plans, json=revised)).status_code == 409
    items = (await reader.get(plans)).json()["items"]
    assert not any(t["id"] == original for t in items)
    assert next(t for t in items if t["id"] == replacement)["tiers"] == revised["tiers"]
    nodes = root + "nodes"
    data = {"label": "Demo", "origin": "https://demo.invalid", "enabled": True}
    key = (await admin.post(nodes, json=data)).json()["id"]
    check = {"id": key, "revision": 1}
    assert (await reader.post(nodes + "/check", json=check)).status_code == 403
    assert (await admin.post(nodes + "/check", json=check)).json()["status"] == "simulated"
    item = next(n for n in (await reader.get(nodes)).json()["items"] if n["id"] == key)
    assert item["checked_at"] and "origin" not in item and item["status"] == "simulated"
    update = dict(data, **check, origin="https://other.invalid")
    assert (await admin.post(nodes, json=update)).status_code == 200
    assert (await admin.post(nodes, json=update)).status_code == 409
    assert (await admin.post(nodes + "/check", json=check)).status_code == 409
    check["revision"] = 2
    assert (await admin.post(nodes + "/check", json=check)).json()["status"] == "isolated"
    print("Admin: versioned prices and tiers, isolated node registry, probes, revision checks and roles passed")


async def exercise_admin(conn):
    """Use one real application transaction for HTTP + SQL and roll back all access records."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import patch

    from api import admin_app
    from api.admin import _common
    from stores import admin_access as grants

    @asynccontextmanager
    async def acquire():
        yield conn

    db = SimpleNamespace(acquire=acquire, fetchrow=conn.fetchrow, fetchval=conn.fetchval,
                         fetch=conn.fetch, execute=conn.execute)
    manager, viewer = (secrets.randbelow(2**50) + 1 for _ in range(2))
    origin = "https://" + admin_app.LOCAL_ADMIN
    path = "/admin/api/access"
    cookie = _common.COOKIE_NAME

    def browser():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app),
                                 base_url=origin, headers={"Origin": origin})

    async def edit(client, uid, old, role, expected=200):
        response = await client.post(path, json={"telegram_id": str(uid), "old_role": old, "role": role})
        assert response.status_code == expected, response.status_code

    tx = conn.transaction()
    await tx.start()
    try:
        assert not await conn.fetchval("SELECT has_table_privilege('imperia_admin_events','DELETE')")
        async with browser() as owner, browser() as admin, browser() as reader:
            owner.cookies.set(cookie, _common._session_token("127.0.0.1"))
            launch = secrets.token_bytes(32)
            assert await grants.open_session(conn, manager, launch) is None
            with patch.object(admin_app.app.state, "db", db, create=True):
                await edit(owner, manager, None, "full")
                token, role = await grants.open_session(conn, manager, launch)
                assert role == "full" and await grants.open_session(conn, manager, launch) is None
                admin.cookies.set(cookie, token)
                assert (await admin.get("/admin/access")).status_code == 200
                await edit(admin, manager, "full", None, 403)
                await edit(admin, viewer, None, "read_only")
                await edit(admin, viewer, None, "full", 422)
                assert len((await admin.get(path)).json()["items"]) == 2
                first, role = await grants.open_session(conn, viewer, secrets.token_bytes(32))
                assert role == "read_only"
                reader.cookies.set(cookie, first)
                from tests.check_fleet import exercise as exercise_fleet
                await check_inventory(admin, reader)
                await exercise_fleet(conn, db, admin, reader)
                for method, url in admin_app.READ:
                    assert (await reader.request(method, url)).status_code == 200, url
                for method, url in admin_app.FULL_ONLY:
                    assert (await reader.request(method, url)).status_code == 403, url
                await edit(reader, manager, "full", None, 403)
                await edit(admin, viewer, "read_only", "full")
                assert (await reader.get(path)).status_code == 401
                second, role = await grants.open_session(conn, viewer, secrets.token_bytes(32))
                assert role == "full"
                reader.cookies.set(cookie, second)
                assert (await reader.get(path)).status_code == 200
                await edit(admin, viewer, "full", "read_only")
                assert (await reader.get(path)).status_code == 403
                assert (await reader.get("/admin/api/config/billing")).status_code == 200
                assert (await reader.post("/admin/api/config/draw-remind")).status_code == 403
                await edit(admin, viewer, "read_only", None)
                assert (await reader.get("/admin/api/config/billing")).status_code == 401
                await edit(admin, viewer, None, "full")
                assert await grants.identify(conn, second) is None
                assert await conn.fetchval(
                    "SELECT count(*) FROM imperia_admin_events WHERE actor_id=$1 AND telegram_id=$2",
                    manager, viewer,
                ) == 5
                assert (await admin.get("/admin/logout")).status_code == 302
                assert await grants.identify(conn, token) is None
                assert await grants.open_session(conn, manager, launch) is None
        print("Admin: full/read-only HTTP matrix, audit, replay, promotion, downgrade and revocation passed")
    finally:
        await tx.rollback()


async def run(with_redis):
    owner = await asyncpg.connect(
        host=imperia.HOST, port=imperia.PG_PORT, database=imperia.DATABASE,
        user=imperia.OWNER, password=imperia.secret("OWNER_PASSWORD"), ssl=False,
    )
    try:
        assert await owner.fetchval("SELECT current_setting('imperia.profile',true)") == "test"
        assert await owner.fetchval("SELECT max(version) FROM imperia_meta.migrations") == 13
        assert not await owner.fetchval("SELECT EXISTS (SELECT FROM plans WHERE is_active)")
        for table in ("payments", "devices", "transactions"):
            assert not await owner.fetchval(f"SELECT EXISTS (SELECT FROM {table})")
        await check_postgres(owner)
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
                    from tests.check_customer_api import exercise as exercise_api
                    for column in ("balance_main", "balance_bonus"):
                        try:
                            async with conn.transaction():
                                await conn.execute(f"UPDATE users SET {column}=1 WHERE user_id=$1", user)
                        except asyncpg.CheckViolationError as exc:
                            assert exc.constraint_name == "imperia_no_wallet"
                        else:
                            raise AssertionError("A retired wallet accepted a credit")
                    print("Legacy billing: access revoked and both wallet columns locked at zero")
                    await exercise_admin(conn)
                    await exercise_api(conn, tariff_id, with_redis)
                    await exercise_billing(conn, user, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await exercise_last_promo(owner, pool, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                await exercise_trial(pool, user, tariff_id, datetime(2030, 1, 1, tzinfo=UTC))
                start = datetime.now(UTC) - timedelta(days=61, minutes=1)
                await exercise(owner, pool, user, tariff_id, start)
                await exercise_devices(pool, user, start)
                await check_pages(pool, name, with_redis, user, tariff_id)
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
                    await owner.execute("DELETE FROM draw_contact_events WHERE user_id=$1", user)
                    await owner.execute("DELETE FROM draw_contacts WHERE user_id=$1", user)
                    await owner.execute("DELETE FROM users WHERE user_id=$1", user)
                    await owner.execute("DELETE FROM tariffs WHERE id=$1 AND name=$2", tariff_id, name)
    finally:
        await owner.close()
    assert not offline.denied, offline.denied


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-only", action="store_true")
    asyncio.run(run(not parser.parse_args().postgres_only))
