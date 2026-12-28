"""Exercise both link directions with isolated ASGI clients, PG and optional real Redis."""
import asyncio
from contextlib import ExitStack
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from core import admin_access, auth, config, identity, imperia, mail, ratelimit, redis_store
from core.billing import Rules
from core.draws import Policy
from stores import draws, subscription_billing as billing, subscriptions
from stores.cabinet import order_view


def token(client):
    # HTTPX keeps the wire quoting of JSON-signed values. Decode like Starlette's Request.
    name = config.SESSION_COOKIE_NAME
    return SimpleCookie(f"{name}={client.cookies[name]}")[name].value


async def exercise(conn, browser, tariff_id, paid, with_redis):
    # Even on assertion failure remove exactly this run's transient credentials.
    keys = set()
    put, bump = redis_store.setex, redis_store.incr

    async def record(key, value, seconds):
        keys.add(key)
        await put(key, value, seconds)

    async def revoke(key):
        keys.add(key)
        return await bump(key)

    if not with_redis:
        return await exercise_links(conn, browser, tariff_id, paid, False)
    try:
        with patch.object(redis_store, "setex", record), patch.object(redis_store, "incr", revoke):
            await exercise_links(conn, browser, tariff_id, paid, True)
    finally:
        for key in keys:
            await redis_store.delete(key)


async def exercise_links(conn, browser, tariff_id, paid, with_redis):
    async def call(client, path, status=200, **payload):
        post = payload or path.startswith("subscription/link")
        response = await client.post(path, json=payload) if post else await client.get(path)
        assert response.status_code == status, (path, response.status_code, status)
        assert "no-store" in response.headers["cache-control"]
        return response.json()

    async def csrf(client):
        client.headers["X-CSRF-Token"] = (await client.get("https://" + imperia.HOST + "/api/csrf")).json()["token"]

    async def telegram(intent):
        with patch.object(admin_access, "admin_bot_id", return_value=12345), patch.object(
            admin_access, "verify_launch", return_value=(tg_id, uuid4().bytes + uuid4().bytes)
        ):
            code = await call(tg, "auth/telegram/code", initData="fixture", intent=intent)
            await call(tg, "auth/telegram/code", 401, initData="fixture", intent=intent)
            return code["code"]

    async def proof(client, intent):
        res = await call(client, "auth/email/code", email=email, intent=intent)
        addr, code = mailbox.await_args.args
        assert addr == email and code not in res.values()
        return dict(email=email, challenge=res["challenge"], code=code, password=password)

    async def purchase(client, limit):
        order = await call(client, "orders", order_id=str(uuid4()), operation="purchase",
                           tariff_id=tariff_id, devices=limit)
        await paid(conn, order)
        link = await call(client, "subscription/link")
        path = "https://" + imperia.HOST + "/" + link["url"].split("/", 3)[-1]
        for i in range(limit - 1):
            assert (await client.get(path, headers={"X-HWID": f"fixture-device-{i}"})).status_code == 200
        await call(client, "draw/phone", phone="+00000000002")
        await call(client, "support", request_id=str(uuid4()), topic="devices", text=f"Message {limit}")
        return link

    with ExitStack() as stack:
        mailbox = stack.enter_context(patch.object(mail, "send_verification_code", AsyncMock()))
        stack.enter_context(patch.object(ratelimit, "check", AsyncMock(return_value=SimpleNamespace(allowed=True))))
        if not with_redis:
            cache = {}
            for name, impl in {
                "setex": lambda k, v, ttl: cache.update({k: v}),
                "get": cache.get, "getdel": lambda k: cache.pop(k, None),
                "incr": lambda k: cache.update({k: str(int(cache.get(k, 0)) + 1)}),
                "delete": lambda k: cache.pop(k, None),
            }.items():
                stack.enter_context(patch.object(redis_store, name, AsyncMock(side_effect=impl)))

            async def verify(email, session, challenge, code):
                key = "imperia:email:" + identity.digest(email, session)
                if cache.get(key) != "5" + identity.digest(challenge, code):
                    return False
                del cache[key]
                return True

            stack.enter_context(patch.object(identity, "verify_code", verify))
        email, password = uuid4().hex + "@example.invalid", uuid4().hex
        tg_id = uuid4().int % 2**48 + 1
        async with browser() as site, browser() as tg:
            await csrf(site)
            await csrf(tg)
            if with_redis:
                attempt = await proof(site, "register")
                actual = attempt["code"]
                wrong = "1" * 8 if actual == "0" * 8 else "0" * 8
                for _ in range(5):
                    assert not await identity.verify_code(email, "", attempt["challenge"], wrong)
                assert not await identity.verify_code(email, "", attempt["challenge"], actual)
                attempt = await proof(site, "register")
                async def redeem():
                    return await identity.verify_code(email, "", attempt["challenge"], attempt["code"])

                assert sorted(await asyncio.gather(redeem(), redeem())) == [False, True]
                print("Redis ownership proof: attempt limit and atomic double redemption passed")
            registration = await proof(site, "register")
            await call(site, "auth/register", **registration)
            await call(site, "auth/register", 401, **registration)
            code = await telegram("login")
            await call(site, "auth/link/telegram", 401, code=code, password=password)
            await call(tg, "auth/telegram/redeem", code=code)
            await call(tg, "auth/telegram/redeem", 401, code=code)
            a, b = [int((await call(c, "profile"))["user"]["user_id"]) for c in (site, tg)]
            assert a != b
            settings = Rules(10000, 5000, 1000, "LINK", True)
            await billing.save_rules(conn, settings, Policy(True, 35000))
            for uid in (a, b):
                payer = await conn.fetchval("INSERT INTO users(invited_by) VALUES ($1) RETURNING user_id", uid)
                order = await subscriptions.create_order(
                    conn, order_id=uuid4(), user_id=payer, operation="purchase", devices=2,
                    tariff_id=tariff_id, at=datetime.now(UTC),
                )
                await paid(conn, dict(order_view(order, datetime.now(UTC)), order_id=str(order.order_id)))
            links = [await purchase(site, 2), await purchase(tg, 5)]
            before = [await call(c, "profile") for c in (site, tg)]
            plans = [p["subscriptions"][0] for p in before]
            ids = [p["subscription_id"] for p in plans]
            await call(site, f"devices?subscription_id={ids[1]}", 404)
            assert sum(b.count for b in await draws.snapshot(conn, "LINK")) == sum(
                p["draw"]["tickets"] for p in before
            )
            previous = [token(c) for c in (site, tg)]
            assert [await auth.read_session_token(t) for t in previous] == [a, b]
            stale = await telegram("login")
            code = await telegram("link")
            await call(site, "auth/link/telegram", 409, code=code, password="wrong-password")
            await call(site, "auth/link/telegram", 401, code=code, password=password)
            code = await telegram("link")
            await conn.execute("UPDATE users SET is_frozen=true WHERE user_id=$1", b)
            await call(site, "auth/link/telegram", 403, code=code, password=password)
            await conn.execute("UPDATE users SET is_frozen=false WHERE user_id=$1", b)
            assert not await conn.fetchval("SELECT EXISTS(SELECT FROM imperia_identity_links WHERE account_id=$1)", a)
            await call(site, "auth/link/telegram", code=await telegram("link"), password=password)
            for cookie in previous:
                assert await auth.read_session_token(cookie) is None
                await auth.revoke_session(cookie)
            await call(tg, "auth/telegram/redeem", 401, code=stale)
            await call(tg, "auth/telegram/redeem", code=await telegram("login"))
            merged = await call(site, "profile")
            assert (await call(tg, "profile")) == merged and merged["subscriptions"] == plans
            await call(site, "auth/link/telegram", 409, code=code, password=password)
            assert merged["referrals"]["balance_kopecks"] == 10000 and merged["referrals"]["invited"] == 2
            assert not merged["trial_eligible"] and merged["draw"]["phone"] == "+00000000002"
            for field in ("tickets", "remainder_kopecks"):
                assert merged["draw"][field] == sum(p["draw"][field] for p in before)
            assert sum(b.count for b in await draws.snapshot(conn, "LINK")) == merged["draw"]["tickets"]
            assert len((await call(site, "support"))["messages"]) == 2
            orders = await call(site, "orders")
            assert orders["paid_kopecks"] == 270000 and orders["next_offset"] is None
            assert len((await call(site, "orders?offset=1"))["items"]) == 1
            history = orders["items"]
            assert sorted(o["subscription_id"] for o in history) == sorted(ids)
            for item in history:
                assert (await call(site, "orders/" + item["order_id"]))["status"] == "confirmed"
            await call(site, "devices", 409)
            for i, sid in enumerate(ids):
                query = f"?subscription_id={sid}"
                assert len((await call(site, "devices" + query))["items"]) == (1, 4)[i]
                assert await call(site, "subscription/link" + query) == links[i]
            await call(site, f"subscription/auto-renew?subscription_id={ids[1]}", enabled=True)
            upgrade = dict(operation="upgrade", devices=5, tariff_id=tariff_id)
            await call(site, "orders/preview", 409, **upgrade)
            await call(site, f"orders/preview?subscription_id={ids[0]}", **upgrade)
            order = await call(site, f"orders?subscription_id={ids[1]}", operation="renew", devices=2,
                               order_id=str(uuid4()), tariff_id=tariff_id, referral_kopecks=10000)
            waiting = await call(site, "profile")
            assert waiting["pending_orders"][0]["subscription_id"] == ids[1]
            assert waiting["pending"]["order_id"] == order["order_id"]
            assert "user_id" not in waiting["pending"]
            assert waiting["subscriptions"][1]["active"]["device_limit"] == 5
            await paid(conn, order)
            after = await call(site, "profile")
            assert not after["pending_orders"]
            renewed = after["subscriptions"][1]
            assert renewed["next_period"] == renewed["last_period"]
            assert renewed["active"]["name"] == renewed["last_period"]["name"]
            assert renewed["last_period"]["starts_at"] == renewed["active"]["ends_at"]
            assert renewed["active"]["device_limit"] == 5 and renewed["last_period"]["device_limit"] == 2
            ledger = (await call(site, "referrals/history"))["items"]
            assert sorted(r["amount_kopecks"] for r in ledger) == [-10000, 5000, 5000]
            assert (await call(site, "referrals/history?offset=1"))["items"] == ledger[1:]
            assert after["referrals"]["balance_kopecks"] == 0
            assert after["referrals"]["spent_kopecks"] == after["referrals"]["earned_kopecks"] == 10000
            assert (await call(site, "orders"))["paid_kopecks"] == 350000
            await call(site, f"devices?subscription_id={ids[0]}", action="block", device_num=1)
            assert (await call(site, f"devices?subscription_id={ids[1]}"))["items"][0]["state"] == "active"
            replacement = await call(site, f"subscription/link/reissue?subscription_id={ids[1]}")
            assert replacement != links[1]
            assert await call(site, f"subscription/link?subscription_id={ids[0]}") == links[0]
            await call(tg, f"devices?subscription_id={ids[1]}", action="remove", device_num=1)
            slots = (await call(site, f"devices?subscription_id={ids[1]}"))["items"]
            assert slots[0]["state"] == "removed" and slots[0]["blocked_until"]
            assert not any("hwid" in key for slot in slots for key in slot)
            assert (await call(site, f"devices?subscription_id={ids[0]}"))["items"][0]["state"] == "blocked"
            assert after["subscriptions"][0] == plans[0] and after["subscriptions"][1]["auto_renew"]
            assert after["subscriptions"][1]["last_period"]["ends_at"] > plans[1]["last_period"]["ends_at"]
            assert after["draw"]["remainder_kopecks"] == (merged["draw"]["remainder_kopecks"] + 80000) % 35000
            # Repeated renewals must not hide a scheduled downgrade behind the final paid tier.
            queued = await call(site, f"orders?subscription_id={ids[1]}", operation="renew", devices=5,
                                order_id=str(uuid4()), tariff_id=tariff_id)
            await paid(conn, queued)
            contracts = (await call(tg, "profile"))["subscriptions"]
            assert contracts[1]["next_period"] == renewed["last_period"]
            assert contracts[1]["last_period"]["device_limit"] == 5
            assert contracts[0] == plans[0]
            print("Cabinet: subscription selection, shared invoice, next downgrade and independent HWID removal passed")
            for client in (site, tg):
                await auth.revoke_session(token(client))
            # Reverse direction, including first-time email confirmation and existing email login.
            for existing in (True, False):
                tg_id = uuid4().int % 2**48 + 1
                email = uuid4().hex + "@example.invalid"
                if existing:
                    await call(site, "auth/register", **await proof(site, "register"))
                    await auth.revoke_session(token(site))
                await call(tg, "auth/telegram/redeem", code=await telegram("login"))
                old_session = token(tg)
                challenge = await proof(tg, "link")
                await call(tg, "auth/register", 401, **challenge)
                await call(tg, "auth/link/email", **challenge)
                await auth.revoke_session(old_session)
                await call(site, "auth/login", email=email, password=password)
                profile = await call(tg, "profile")
                assert profile["user"]["tg_id"] == str(tg_id) and (await call(site, "profile")) == profile
                for client in (site, tg):
                    await auth.revoke_session(token(client))
        print("Identity: both link directions, two contracts, HWIDs, orders, referrals, shared phone and tickets passed")
