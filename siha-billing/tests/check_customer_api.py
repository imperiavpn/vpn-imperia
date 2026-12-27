"""Rollback-only API rehearsal on the dedicated test database, called by check_storage."""
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx

from api import admin_app, web
from api.admin import _common
from bot.imperia_api import private_account, private_support
from core import admin_access, auth, config, imperia, ratelimit
from core.billing import Payment, Promo, Rules
from core.cabinet import Checkout
from core.draws import Policy
from core.subscriptions import TrialSettings
from stores import subscription_billing as billing, subscriptions


def checked(response, status=200):
    assert response.status_code == status, (response.request.method, response.status_code, status)
    assert "no-store" in response.headers["cache-control"]
    return response.json()


async def setup_browser(client, uid):
    client.headers["X-CSRF-Token"] = (await client.get("https://" + imperia.HOST + "/api/csrf")).json()["token"]
    client.cookies.set(config.SESSION_COOKIE_NAME, await auth.create_session_cookie(uid))


async def paid(conn, order):
    invoice = order["invoice"]
    assert order["status"] == "pending" and invoice["amount_kopecks"] == order["cash_kopecks"]
    payment = Payment(uuid4().hex, invoice["amount_kopecks"], True)
    assert await subscriptions.record_payment(
        conn, order_id=UUID(order["order_id"]), payment=payment, at=datetime.now(UTC),
    ) == "settled"


async def exercise(conn, tariff_id, with_redis):
    @asynccontextmanager
    async def acquire():
        yield conn

    pool = SimpleNamespace(acquire=acquire, fetchrow=conn.fetchrow, fetchval=conn.fetchval,
                           fetch=conn.fetch, execute=conn.execute)
    admin_origin = "https://" + admin_app.LOCAL_ADMIN

    def browser():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url="https://" + imperia.HOST + "/api/v1/")

    def operator():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app),
                                 base_url=admin_origin + "/admin/api/v1/", headers={"Origin": admin_origin})

    tx = conn.transaction()
    await tx.start()
    try:
        with patch.object(web.app.state, "db", pool, create=True), patch.object(
            admin_app.app.state, "db", pool, create=True
        ):
            async with browser() as first, browser() as other, operator() as admin:
                admin.cookies.set(_common.COOKIE_NAME, _common._session_token("127.0.0.1"))
                if with_redis:
                    await run(conn, pool, tariff_id, first, other, admin)
                    await sessions(conn, browser)
                else:
                    with patch.object(auth, "_get_user_epoch", AsyncMock(return_value=0)):
                        await run(conn, pool, tariff_id, first, other, admin)
    finally:
        await tx.rollback()


async def sessions(conn, browser):
    # No generated personal data or launch details leave this process.
    address = uuid4().hex + "@example.invalid"
    password = uuid4().hex
    tg_id = 1000000000 + uuid4().int % 1000000000
    await conn.execute(
        """INSERT INTO users(tg_id,email,password_hash,email_verified_at)
           VALUES ($1,$2,$3,now())""", tg_id, address, await auth.hash_password_async(password),
    )
    async with browser() as api:
        api.headers["X-CSRF-Token"] = (await api.get("https://" + imperia.HOST + "/api/csrf")).json()["token"]
        with patch.object(ratelimit, "check", AsyncMock(return_value=SimpleNamespace(allowed=True))):
            checked(await api.post("auth/login", json={"email": address, "password": password}))
        profile = checked(await api.get("profile"))
        assert profile["user"]["email"] == address
        checked(await api.post("auth/logout"))
        assert (await api.get("profile")).status_code == 401
        with patch.object(admin_access, "admin_bot_id", return_value=12345), patch.object(
            admin_access, "verify_launch", return_value=(tg_id, uuid4().bytes + uuid4().bytes)
        ):
            checked(await api.post("auth/telegram", json={"initData": "fixture"}))
            checked(await api.post("auth/telegram", json={"initData": "fixture"}), 401)
            assert checked(await api.get("profile"))["user"] == profile["user"]
            checked(await api.post("auth/logout"))
    print("API sessions: verified email, Telegram mapping, launch replay and Redis logout passed")


async def run(conn, pool, tariff_id, first, other, admin):
    tg_id = 1000000000 + uuid4().int % 1000000000
    event = SimpleNamespace(from_user=SimpleNamespace(id=tg_id, is_bot=False),
                            chat=SimpleNamespace(type="private", id=tg_id))
    async with private_account(pool, event) as bot:
        uid = bot.uid
    second = await conn.fetchval("INSERT INTO users DEFAULT VALUES RETURNING user_id")
    await setup_browser(first, uid)
    await setup_browser(other, second)
    await billing.save_rules(conn, Rules(active_draw="DEMO"), Policy(True))
    await conn.execute("UPDATE tariffs SET base_tickets=3 WHERE id=$1", tariff_id)
    trial_id = await subscriptions.configure_trial(conn, TrialSettings(True, 3, 0, 1))
    plans = checked(await first.get("tariffs"))
    assert plans["trial"]["tariff_id"] == trial_id
    plan = next(t for t in plans["tariffs"] if t["id"] == tariff_id)
    assert [t["device_limit"] for t in plan["tiers"]] == [2, 5]
    invite = checked(await other.get("referrals"))["invitation"]
    checked(await first.post("referrals/bind", json={"invitation": invite}))
    trial = dict(order_id=str(uuid4()), operation="trial", tariff_id=trial_id, devices=1)
    assert checked(await other.post("orders", json=trial))["status"] == "confirmed"
    assert checked(await other.get("draw"))["tickets"] == 1
    assert checked(await other.post("orders", json=trial))["status"] == "confirmed"
    checked(await other.post("orders", json=dict(trial, order_id=str(uuid4()))), 409)

    now = datetime.now(UTC)
    await billing.issue_promo(conn, Promo("DEMO", "fixed", 1000, 1, now + timedelta(hours=1)), now)
    selection = dict(operation="purchase", tariff_id=tariff_id, devices=2, promo_code="DEMO")
    preview = checked(await first.post("orders/preview", json=selection))
    assert preview["cash_kopecks"] == 89000 and preview["status"] == "preview"
    assert not checked(await first.get("orders"))["items"]
    payload = dict(selection, order_id=str(uuid4()))
    order = checked(await first.post("orders", json=payload))
    async with private_account(pool, event) as bot:
        assert (await bot.price(Checkout(**payload)))["cash_kopecks"] == 89000
    path = "orders/" + order["order_id"]
    checked(await other.get(path), 404)
    checked(await other.post(path + "/cancel"), 409)
    await paid(conn, order)
    assert checked(await first.get(path))["status"] == "confirmed"
    assert checked(await other.get("referrals"))["balance_kopecks"] == 5000
    assert checked(await first.get("draw"))["needs_phone"]
    checked(await first.post("draw/phone", json={"phone": "+00000000001"}))
    assert checked(await other.get("draw"))["phone"] is None
    async with private_account(pool, event) as bot:
        assert (await bot.draw())["phone"] == "+00000000001"

    upgrade = dict(operation="upgrade", tariff_id=tariff_id, devices=5, order_id=str(uuid4()))
    await paid(conn, checked(await first.post("orders", json=upgrade)))
    renew = dict(operation="renew", tariff_id=tariff_id, devices=2, order_id=str(uuid4()))
    checked(await first.post("orders", json=renew))
    checked(await first.post("orders/" + renew["order_id"] + "/cancel"))
    await paid(conn, checked(await first.post("orders", json=dict(renew, order_id=str(uuid4())))))
    checked(await first.post("subscription/auto-renew", json={"enabled": True}))
    profile = checked(await first.get("profile"))
    assert profile["active"]["auto_renew"] and profile["active"]["device_limit"] == 5
    assert profile["last_period"]["device_limit"] == 2 and profile["pending"] is None
    assert checked(await admin.get("account", params={"user_id": uid}))["profile"]["user"] == profile["user"]

    link = checked(await first.post("subscription/link"))["url"]
    sub_path = "https://" + imperia.HOST + "/" + link.split("/", 3)[-1]
    assert (await first.get(sub_path, headers={"X-HWID": "fixture-device"})).status_code == 200
    assert len(checked(await first.get("devices"))["items"]) == 1
    assert not checked(await other.get("devices"))["items"]
    checked(await other.post("devices", json={"action": "block", "device_num": 1}), 409)
    for action in ("block", "unblock", "remove"):
        checked(await first.post("devices", json={"action": action, "device_num": 1}))
    checked(await first.post("devices", json={"action": "reset"}))
    assert checked(await first.post("subscription/link/reissue"))["url"] != link
    assert (await first.get(sub_path, headers={"X-HWID": "fixture-device"})).status_code == 404

    message = dict(request_id=str(uuid4()), topic="devices", text="Тест",
                   attachment=dict(name="file.txt", content=b64encode(b"sample").decode()))
    receipt = checked(await first.post("support", json=message))
    assert checked(await first.post("support", json=message)) == receipt
    checked(await first.post("support", json=dict(message, text="changed")), 409)
    assert not checked(await other.get("support"))["messages"]
    file_path = "support/files/" + str(receipt["message_id"])
    checked(await other.get(file_path), 404)
    assert (await first.get(file_path)).content == b"sample"
    async with private_support(pool, event) as inbox:
        assert (await inbox.messages())["messages"][0]["text"] == "Тест"
    case = checked(await admin.get("support"))["items"][0]
    assert case["session_id"] == receipt["session_id"]
    assert (await admin.get("support/file", params={"message_id": receipt["message_id"]})).content == b"sample"
    reply = dict(request_id=str(uuid4()), session_id=case["session_id"], text="Ответ")
    checked(await admin.post("support/reply", json=reply))
    history = checked(await first.get("support"))
    assert history["unread"] == 1 and history["messages"][-1]["text"] == "Ответ"
    checked(await first.post("support/read"))
    assert checked(await first.get("support"))["unread"] == 0
    checked(await admin.post("support/close", json={"session_id": case["session_id"]}))
    checked(await admin.post("support/reply", json=reply), 409)
    assert checked(await first.get("support"))["session"] is None
    await conn.execute("UPDATE users SET is_frozen=true WHERE user_id=$1", uid)
    checked(await first.get("profile"), 403)
    print("Unified API: checkout, trial, tier, promo, referrals, devices, draw, bots, support and isolation passed")
