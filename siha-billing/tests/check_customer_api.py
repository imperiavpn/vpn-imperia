"""Rollback-only API rehearsal on the dedicated test database, called by check_storage."""
from base64 import b64decode, b64encode
import csv
from io import BytesIO, StringIO
from secrets import token_bytes
from xml.etree import ElementTree
from zipfile import ZipFile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx

from api import admin_app, web
from api.admin import _common
from bot.imperia_api import private_account, private_support
from core import admin_access, auth, config, imperia, ratelimit, redis_store
from core.billing import Payment
from core.cabinet import Checkout
from stores import admin_access as grants, subscription_devices as slots
from stores import subscriptions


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
    assert await subscriptions.record_payment(
        conn, order_id=UUID(order["order_id"]), payment=payment, at=datetime.now(UTC),
    ) == "duplicate"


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
            async with browser() as first, browser() as other, operator() as admin, operator() as viewer:
                admin.cookies.set(_common.COOKIE_NAME, _common._session_token("127.0.0.1"))
                if with_redis:
                    try:
                        await run(conn, pool, tariff_id, first, other, admin, viewer)
                        await sessions(conn, browser)
                    finally:
                        for client in (first, other):
                            await auth.revoke_session(client.cookies.get(config.SESSION_COOKIE_NAME, ""))
                else:
                    cache = {}
                    with patch.object(redis_store, "setex", AsyncMock(
                        side_effect=lambda key, value, ttl: cache.update({key: value})
                    )), patch.object(redis_store, "get", AsyncMock(side_effect=cache.get)):
                        await run(conn, pool, tariff_id, first, other, admin, viewer)
                from tests.check_identity import exercise as identities
                await identities(conn, browser, tariff_id, paid, with_redis)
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


async def verify_rotation(client, url):
    """Advance the device clock only. The paid period lasts another 90 days."""
    async def keys(name):
        response = await client.get(url, headers={"X-HWID": name})
        assert response.status_code == 200 and response.headers["profile-update-interval"] == "24"
        auto, alpha, beta = response.json()
        assert auto["remarks"] == "Автовыбор" and auto["observatory"]
        assert auto["routing"]["balancers"][0]["strategy"]["type"] == "leastPing"
        assert auto["outbounds"] == alpha["outbounds"] + beta["outbounds"]
        values = {item["settings"]["id"] for item in auto["outbounds"]}
        assert len(values) == 2
        return values

    start = datetime.now(UTC)
    with patch.object(slots, "_utc", return_value=start) as clock:
        first = await keys("fixture-device")
        second = await keys("fixture-tablet")
        assert first.isdisjoint(second)
        clock.return_value = start + timedelta(hours=23, minutes=59)
        assert await keys("fixture-device") == first
        clock.return_value = start + timedelta(hours=24)
        rotated = await keys("fixture-device")
        assert rotated.isdisjoint(first | second)
        devices = checked(await client.get("devices"))["items"]
        assert len(devices) == 2
        times = {row["device_num"]: datetime.fromisoformat(row["rotated_at"]) for row in devices}
        assert times == {1: clock.return_value, 2: start}
        assert await keys("fixture-device") == rotated
        assert second.isdisjoint(await keys("fixture-tablet"))


async def verify_draw(conn, admin, viewer, first, other, upgrade_cash):
    # A paid 90-day purchase, a prorated upgrade and one future renewal.
    count = 3 + 3 + (89000 + upgrade_cash + 90000) // 35000
    reward = 5000 + (upgrade_cash + 5) // 10 + 9000
    assert checked(await other.get("referrals"))["balance_kopecks"] == reward
    assert checked(await first.get("referrals"))["balance_kopecks"] == 0
    history = checked(await other.get("referrals/history"))
    assert history["next_offset"] is None
    assert all(set(r) == {"kind", "amount_kopecks", "confirmed_at"} for r in history["items"])
    assert sorted(r["kind"] for r in history["items"]) == ["first", "share", "share"]
    assert sum(r["amount_kopecks"] for r in history["items"]) == reward
    assert not checked(await first.get("referrals/history?user_id=1"))["items"]
    assert checked(await first.get("draw"))["tickets"] == count
    assert checked(await other.get("draw"))["tickets"] == 1
    tg = 1 + uuid4().int % 2**50
    grant = {"telegram_id": str(tg), "old_role": None, "role": "read_only"}
    checked(await admin.post("access", json=grant))
    token, role = await grants.open_session(conn, tg, token_bytes(32))
    assert role == "read_only"
    viewer.cookies.set(_common.COOKIE_NAME, token)
    checked(await viewer.get("summary"))
    for action in ("draw-export", "draw-remind"):
        assert (await viewer.post("config/" + action, json={"code": "DEMO"})).status_code == 403
    result = checked(await admin.post("config/draw-export", json={"code": "DEMO"}))
    assert result["tickets"] == count
    expected = [[str(i), "+00000000001"] for i in range(1, count + 1)]
    data = b64decode(result["csv"]).decode("utf-8-sig")
    assert list(csv.reader(StringIO(data), delimiter=";")) == expected
    with ZipFile(BytesIO(b64decode(result["xlsx"]))) as book:
        sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
        assert [list(row.itertext()) for row in sheet.findall(".//{*}row")] == expected
    checked(await admin.post("access", json=dict(grant, old_role=role, role=None)))
    assert (await viewer.get("summary")).status_code == 401


async def run(conn, pool, tariff_id, first, other, admin, viewer):
    tg_id = 1000000000 + uuid4().int % 1000000000
    event = SimpleNamespace(from_user=SimpleNamespace(id=tg_id, is_bot=False),
                            chat=SimpleNamespace(type="private", id=tg_id))
    async with private_account(pool, event) as bot:
        uid = bot.uid
    second = await conn.fetchval("INSERT INTO users DEFAULT VALUES RETURNING user_id")
    await setup_browser(first, uid)
    await setup_browser(other, second)
    checked(await admin.post("config/billing", json=dict(
        active_draw="DEMO", threshold_kopecks=10000, bonus_kopecks=5000, rate_bps=1000,
        allow_referral=False, tickets={"extra_enabled": True, "step_kopecks": 35000},
    )))
    checked(await admin.post("config/tariff-tickets", json={"id": str(tariff_id), "base_tickets": 3}))
    checked(await admin.post("config/device-policy", json={"ttl_hours": 24, "update_hours": 24}))
    checked(await admin.post("config/trial", json=dict(
        enabled=True, duration_days=3, price_kopecks=0, base_tickets=1,
    )))
    plans = checked(await first.get("tariffs"))
    trial_id = plans["trial"]["tariff_id"]
    assert plans["trial"]["base_tickets"] == 1 and plans["trial"]["device_limit"] == 1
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
    checked(await admin.post("config/promos", json=dict(
        code="DEMO", kind="fixed", value=1000, max_uses=1, expires_at=(now + timedelta(hours=1)).isoformat(),
    )))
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

    # Changing the catalogue must not reprice this customer's current upgrade.
    tx = conn.transaction()
    await tx.start()
    try:
        changed = dict(previous=tariff_id, name="New", duration_days=90, base_tickets=2, is_active=True,
                       tiers=[dict(device_limit=2, total_kopecks=100000), dict(device_limit=5, total_kopecks=210000)])
        new_id = checked(await admin.post("tariffs", json=changed))["id"]
        assert new_id != tariff_id
        existing = checked(await first.get("profile"))["subscriptions"][0]
        assert existing["upgrade_tiers"] == [{"device_limit": 5, "total_kopecks": 180000}]
        old = dict(operation="upgrade", tariff_id=tariff_id, devices=5)
        assert checked(await first.post("orders/preview", json=old))["total_kopecks"] == 180000
        checked(await first.post("orders/preview", json=dict(old, operation="renew")), 409)

    finally:
        await tx.rollback()

    upgrade = dict(operation="upgrade", tariff_id=tariff_id, devices=5, order_id=str(uuid4()))
    upgrade_order = checked(await first.post("orders", json=upgrade))
    await paid(conn, upgrade_order)
    checked(await other.post("orders/preview", json=dict(
        operation="purchase", tariff_id=tariff_id, devices=2, referral_kopecks=5000,
    )), 409)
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
    await verify_rotation(first, sub_path)
    await verify_draw(conn, admin, viewer, first, other, upgrade_order["cash_kopecks"])
    print("E2E: tiers -> repeated settlements -> promo/referral -> HWID/JSON rotation -> CSV/XLSX -> roles passed")
    assert not checked(await other.get("devices"))["items"]
    checked(await other.post("devices", json={"action": "block", "device_num": 1}), 409)
    checked(await first.post("devices", json={"action": "rotate", "device_num": 1}))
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
    change = {"user_id": str(uid), "case": str(case["session_id"]), "phone": "+00000000004"}
    checked(await admin.post("config/draw-phone", json=dict(change, user_id=str(second))), 422)
    checked(await admin.post("config/draw-phone", json=change))
    assert checked(await first.get("draw"))["phone"] == change["phone"]
    assert (await admin.get("support/file", params={"message_id": receipt["message_id"]})).content == b"sample"
    reply = dict(request_id=str(uuid4()), session_id=case["session_id"], text="Ответ")
    checked(await admin.post("support/reply", json=reply))
    history = checked(await first.get("support"))
    assert history["unread"] == 1 and history["messages"][-1]["text"] == "Ответ"
    checked(await first.post("support/read"))
    assert checked(await first.get("support"))["unread"] == 0
    checked(await admin.post("support/close", json={"session_id": case["session_id"]}))
    checked(await admin.post("support/reply", json=reply), 409)
    checked(await admin.post("config/draw-phone", json=change), 422)
    assert checked(await first.get("support"))["session"] is None
    await conn.execute("UPDATE users SET is_frozen=true WHERE user_id=$1", uid)
    checked(await first.get("profile"), 403)
    print("Unified API: checkout, trial, tier, promo, referrals, devices, draw, bots, support and isolation passed")
