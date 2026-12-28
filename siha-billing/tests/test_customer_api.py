"""Versioned account boundaries. Never open external connections."""
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from api import admin_app, customer, web
from bot.imperia_api import private_account
from core import auth, imperia
from core.cabinet import Attachment, Checkout, DeviceAction, Question, Selection
from core.subscriptions import Order
from stores import cabinet

BASE = "https://" + imperia.HOST
CHOICE = {"operation": "purchase", "devices": 2, "tariff_id": 1}


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=BASE)


@pytest.mark.parametrize("changes", [
    {"user_id": 5}, {"role": "full"}, {"cash_kopecks": 0}, {"due_kopecks": 1},
    {"discount_kopecks": 100}, {"confirmed_at": "2030"}, {"received_at": "2030"},
    {"draw_code": "winner"}, {"operation": "confirm"}, {"tariff_id": True},
    {"devices": 1.0}, {"devices": 0}, {"devices": 2**31}, {"referral_kopecks": -1},
    {"referral_kopecks": True}, {"payment": "settled"}, {"order_id": "bad"},
])
def test_order_contract(changes):
    payload = dict(CHOICE, order_id=uuid4())
    with pytest.raises(ValidationError):
        Checkout(**(payload | changes))


@pytest.mark.parametrize("action, number", [
    ("reset", 1), ("remove", None), ("rotate", None), ("rotate", 0), ("unknown", 1), ("block", False), ("unblock", 0),
])
def test_devices_require_explicit_scope(action, number):
    with pytest.raises(ValidationError):
        DeviceAction(action=action, device_num=number)


@pytest.mark.parametrize("name", ["../secret", "a\\b", "a:b", "\0", "\nx", ""])
def test_attachment_name(name):
    with pytest.raises(ValidationError):
        Attachment(name=name, content="YWJj")


def test_support_limits():
    with pytest.raises(ValidationError):
        Question(request_id=uuid4(), text=" ")
    with pytest.raises(ValidationError):
        Question(request_id=uuid4(), text="test", thread_id=2)
    for invalid in ("!!!!", b64encode(b"a" * (2**21 + 1)).decode()):
        with pytest.raises(ValueError):
            Attachment(name="test", content=invalid).decode()


@pytest.mark.asyncio
async def test_public_and_private_contracts(monkeypatch):
    monkeypatch.setattr(web.app.state, "db", MagicMock(), raising=False)
    monkeypatch.setattr(cabinet, "catalogue", AsyncMock(return_value={"tariffs": [], "trial": None}))
    async with client() as api:
        res = await api.get("/api/v1/tariffs")
        assert res.status_code == 200 and res.json()["tariffs"] == []
        for route in customer.router.routes:
            if "/auth/" in route.path or route.path.endswith("/tariffs"):
                continue
            path = route.path.replace("{order_id}", str(uuid4())).replace("{message_id}", "1")
            method, = route.methods
            if method == "POST":
                assert (await api.post(path, json={})).status_code == 403
            else:
                assert (await api.get(path, headers={"X-Telegram-ID": "1"})).status_code == 401
        csrf = (await api.get("/api/csrf")).json()["token"]
        api.headers["X-CSRF-Token"] = csrf
        res = await api.post("/api/v1/orders", json=dict(CHOICE, order_id=str(uuid4())))
        assert res.status_code == 401
        for path in ("/api/v1/confirm", "/api/v1/orders/settle", "/api/v1/admin/access",
                     "/admin/api/v1/config/trial", "/api/payment/webhook/test"):
            assert (await api.post(path, json={})).status_code == 403
        assert (await api.get("/api/v1/profile?user_id=1")).status_code == 401


@pytest.mark.asyncio
async def test_owner_identity_and_validation_redaction(monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(web.app.state, "db", pool, raising=False)
    monkeypatch.setattr(auth, "read_session", AsyncMock(return_value=7))
    service = SimpleNamespace(profile=AsyncMock(return_value={"user": {"user_id": "7"}}),
                              price=AsyncMock(return_value={"cash_kopecks": 25000}))
    monkeypatch.setattr(cabinet, "account", AsyncMock(return_value=service))
    async with client() as api:
        csrf = (await api.get("/api/csrf")).json()["token"]
        api.headers.update({"X-CSRF-Token": csrf, "X-User-ID": "123", "X-Admin-Role": "full"})
        res = await api.get("/api/v1/profile?user_id=999")
        assert res.json()["user"]["user_id"] == "7"
        assert "no-store" in res.headers["cache-control"]
        cabinet.account.assert_awaited_once_with(pool.acquire.return_value.__aenter__.return_value, 7)
        data = dict(CHOICE, order_id=str(uuid4()))
        res = await api.post("/api/v1/orders", json=dict(data, user_id=999, password="redact-me"))
        assert res.status_code == 422 and "redact-me" not in res.text
        service.price.assert_not_awaited()
        assert (await api.post("/api/v1/orders/preview", json=CHOICE)).status_code == 200
        assert type(service.price.await_args.args[0]) is Selection
        assert (await api.post("/api/v1/orders", json=data)).status_code == 200
        assert isinstance(service.price.await_args.args[0], Checkout)
        service.price.side_effect = ValueError("Unknown promo")
        res = await api.post("/api/v1/orders/preview", json=CHOICE)
        assert res.status_code == 409 and res.json()["error"] == "promo_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 50, 51])
async def test_referral_history_paging(size):
    conn = AsyncMock()
    rows = [{"kind": "share", "amount_kopecks": i} for i in range(size)]
    conn.fetch.return_value = rows
    user = cabinet.Cabinet(conn, 17, {}, MagicMock())
    page = await user.referral_history(50)
    assert page["items"] == rows[:50]
    assert page["next_offset"] == (100 if size > 50 else None)
    assert conn.fetch.await_args.args[1:] == (17, 50)


@pytest.mark.asyncio
async def test_customer_mini_login(monkeypatch):
    monkeypatch.setattr(customer.admin_access, "admin_bot_id", lambda: None)
    async with client() as api:
        path = "/api/v1/auth/telegram"
        data = {"initData": "private"}
        assert (await api.post(path, json=data)).status_code == 403
        api.headers["X-CSRF-Token"] = (await api.get("/api/csrf")).json()["token"]
        assert (await api.post(path, json=data)).status_code == 503
        monkeypatch.setattr(customer.admin_access, "admin_bot_id", lambda: 12345)
        assert (await api.post(path, json=data)).status_code == 401
        res = await api.post(path, json=dict(data, telegram_id=12))
        assert res.status_code == 422 and "private" not in res.text


@pytest.mark.asyncio
@pytest.mark.parametrize("chat, sender, bot", [("group", 1, False), ("private", 2, False), ("private", 1, True)])
async def test_bots_only_use_verified_private_sender(chat, sender, bot):
    pool = MagicMock()
    event = SimpleNamespace(chat=SimpleNamespace(type=chat, id=1),
                            from_user=SimpleNamespace(id=sender, is_bot=bot))
    with pytest.raises(PermissionError):
        async with private_account(pool, event):
            pytest.fail("untrusted actor")
    pool.acquire.assert_not_called()


def test_preview_is_not_an_invoice():
    now = datetime.now(UTC)
    order = Order(uuid4(), 11, "purchase", 1, 90, 2, 90000, 90000, now, now + timedelta(minutes=15))
    preview = cabinet.order_view(order, now, preview=True)
    assert not set(preview).intersection({"order_id", "invoice", "user_id", "expires_at"})
    assert cabinet.order_view(order, now)["invoice"]["amount_kopecks"] == 90000
    assert "invoice" not in cabinet.order_view(order, now + timedelta(hours=1))


def test_admin_aliases_share_permission_and_handler():
    routes = {(m, r.path): r.endpoint for r in admin_app.app.routes for m in getattr(r, "methods", ())}
    for rules in (admin_app.PUBLIC, admin_app.READ, admin_app.FULL_ONLY):
        for method, path in rules:
            if path.startswith("/admin/api/") and not path.startswith("/admin/api/v1/"):
                alias = path.replace("/admin/api/", "/admin/api/v1/")
                assert (method, alias) in rules
                assert routes[method, alias] is routes[method, path]
    assert not admin_app.READ.intersection(admin_app.FULL_ONLY)
