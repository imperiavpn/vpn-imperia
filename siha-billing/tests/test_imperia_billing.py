"""Offline checks for the subscription accounting and admin boundaries."""
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from core import imperia
from core.billing import Payment, Promo, Rules, normalize_code
from core.subscriptions import Order
from stores import subscription_billing as billing
from stores import subscriptions

NOW = datetime(2030, 1, 1, tzinfo=UTC)
ORDER = Order(uuid4(), 11, "purchase", 1, 30, 2, 20_000, 20_000, NOW, NOW + timedelta(minutes=15))
PROMO = Promo(" sPrIng-01 ", "percent", 1000, 3, NOW + timedelta(days=1))


def test_invoice_uses_only_cash_due():
    order = replace(ORDER, discount_kopecks=1000, referral_kopecks=5000)
    invoice = order.invoice_at(NOW)
    assert invoice.order_id == order.order_id and invoice.expires_at == order.expires_at
    assert invoice.amount_kopecks == 14000 and invoice.currency == "RUB"
    for closed in [replace(ORDER, confirmed_at=NOW), replace(ORDER, cancelled_at=NOW),
                   replace(ORDER, referral_kopecks=20000), replace(ORDER, expires_at=NOW)]:
        with pytest.raises(ValueError):
            closed.invoice_at(NOW)


def test_first_qualifying_payment_then_all_money():
    rules = Rules()
    for cash in (0, 1, 9999, 10000):
        assert rules.reward(cash, qualified=False) is None
    assert rules.reward(10001, qualified=False) == ("first", 5000)
    assert rules.reward(10001, qualified=True) == ("share", 1000)
    assert rules.reward(105, qualified=True) == ("share", 11)
    assert rules.reward(0, qualified=True) is None
    assert Rules(0, 0, 1250).reward(1, qualified=False) == ("first", 0)
    assert Rules(100, 25, 1250).reward(100, qualified=True) == ("share", 13)


@pytest.mark.parametrize("kwargs", [
    {"threshold_kopecks": -1}, {"bonus_kopecks": 0.1}, {"rate_bps": 10001},
    {"rate_bps": False}, {"active_draw": ""}, {"active_draw": []},
    {"allow_referral": True}, {"allow_referral": "false", "active_draw": "sale"},
])
def test_bad_rules(kwargs):
    with pytest.raises(ValueError):
        Rules(**kwargs)


def test_draw_spending_is_opt_in():
    assert Rules().spending_allowed
    assert not Rules(active_draw="draw").spending_allowed
    assert Rules(active_draw="draw", allow_referral=True).spending_allowed


@pytest.mark.parametrize("code", ["", "   ", "a b", "a?", "ß", "<b>", "a" * 49, None])
def test_code_validation(code):
    with pytest.raises(ValueError):
        normalize_code(code)


def test_discount_rounding_expiry_cap():
    assert PROMO.code == "SPRING-01"
    assert PROMO.discount(105, NOW) == 11
    assert replace(PROMO, kind="fixed", value=2000).discount(1999, NOW) == 1999
    for promo, at in [(PROMO, PROMO.expires_at), (replace(PROMO, enabled=False), NOW)]:
        with pytest.raises(ValueError):
            promo.discount(100, at)


@pytest.mark.parametrize("kwargs", [
    {"kind": "wallet"}, {"value": True}, {"value": 0}, {"value": 10_001},
    {"max_uses": 0}, {"max_uses": 2**31}, {"expires_at": NOW.replace(tzinfo=None)},
])
def test_promo_validation(kwargs):
    with pytest.raises(ValueError):
        replace(PROMO, **kwargs)


@pytest.mark.parametrize("args", [
    ("", 10, True), ("id", 1, True, "USD"), ("id", 0, True), ("id", -1, True),
    ("id", 1.5, True), ("id", True, True), ("id", 10, 1), ("id", 2**63, False),
])
def test_payment_validation(args):
    with pytest.raises(ValueError):
        Payment(*args)


@pytest.mark.asyncio
async def test_mixed_order_and_reward_only_on_cash(monkeypatch):
    conn = AsyncMock()
    monkeypatch.setattr(billing, "rules", AsyncMock(return_value=Rules()))
    monkeypatch.setattr(billing, "_claim", AsyncMock(return_value=PROMO))
    monkeypatch.setattr(billing, "balance", AsyncMock(return_value=8000))
    order = await billing.price_order(conn, ORDER, PROMO.code, 8000)
    assert order.cash_kopecks == 10000 and order.discount_kopecks == 2000
    assert order.check_confirmation(10000, NOW)
    with pytest.raises(ValueError):
        order.check_confirmation(order.due_kopecks, NOW)
    conn.fetchval.side_effect = [45, False, 45, True]
    await billing.settle(conn, order, Rules())
    assert conn.execute.await_count == 1
    assert conn.execute.await_args.args[1:] == (order.order_id, 11, -8000)
    await billing.settle(conn, replace(order, order_id=uuid4()), Rules())
    assert conn.execute.await_args.args[-4:] == (45, 11, "share", 1000)
    for spend in (-1, True, 8001, 18001):
        with pytest.raises(ValueError):
            await billing.price_order(conn, ORDER, PROMO.code, spend)


@pytest.mark.asyncio
async def test_zero_cash_no_referral_loop():
    conn = AsyncMock()
    await billing.settle(conn, replace(ORDER, referral_kopecks=20000), Rules())
    conn.fetchval.assert_not_awaited()
    assert conn.execute.await_args.args[-1] == -20000


@pytest.mark.asyncio
@pytest.mark.parametrize(("order", "amount"), [
    (ORDER, 19999), (replace(ORDER, confirmed_at=NOW), 20000),
    (replace(ORDER, cancelled_at=NOW), 20000), (replace(ORDER, expires_at=NOW), 20000),
])
async def test_unallocated_payment_has_no_effects(order, amount):
    conn = AsyncMock()
    assert await subscriptions._accept_payment(conn, order, amount, NOW) == "review"
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_billing_access_and_validation(monkeypatch):
    from api import admin_app
    from api.admin import billing as admin

    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.transaction = MagicMock()
    conn.fetch = AsyncMock(return_value=[])
    pool.fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(admin_app.app.state, "db", pool, raising=False)
    monkeypatch.setattr(billing, "rules", AsyncMock(return_value=Rules()))
    monkeypatch.setattr(billing, "promos", AsyncMock(return_value=[]))
    for name in ("save_rules", "issue_promo", "disable_promo"):
        monkeypatch.setattr(billing, name, AsyncMock())
    path = "/admin/api/config/"
    origin = f"http://{imperia.HOST}:{imperia.WEB_PORT + 1}"
    settings = Rules(9900, 4900, 1075, "DEC", True)
    data = asdict(settings)
    promo = dict(code="dec", kind="fixed", value=1200, max_uses=10,
                 expires_at="2099-01-01T00:00:00Z")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app),
                                 base_url=origin, headers={"Origin": origin}) as client:
        for endpoint in ("billing", "payments"):
            assert (await client.get(path + endpoint)).status_code == 401
        for endpoint in ("billing", "promos"):
            assert (await client.post(path + endpoint, json={})).status_code == 401
        from api.admin import _common
        client.cookies.set(_common.COOKIE_NAME, _common._session_token("127.0.0.1"))
        assert (await client.get(path + "billing")).json()["rules"] == asdict(Rules())
        assert (await client.get(path + "payments")).json() == {"items": []}
        assert (await client.post(path + "billing", headers={"Origin": "https://other.invalid"},
                                  json=data)).status_code == 403
        for bad in ([], {}, dict(data, rate_bps=True), dict(data, extra=5)):
            assert (await client.post(path + "billing", json=bad)).status_code == 422
        billing.save_rules.assert_not_awaited()
        assert (await client.post(path + "billing", json=data)).json()["rules"] == data
        billing.save_rules.assert_awaited_once_with(conn, settings)
        policy = dict(extra_enabled=True, step_kopecks=35000)
        for bad in (None, {}, dict(policy, extra_enabled=1), dict(policy, step_kopecks=0)):
            assert (await client.post(path + "billing", json=dict(data, tickets=bad))).status_code == 422
        assert (await client.post(path + "billing", json=dict(data, tickets=policy))).status_code == 200
        billing.save_rules.assert_awaited_with(conn, settings, admin.Policy(True, 35000))
        for bad in ([], {}, dict(promo, expires_at="bad"), dict(promo, max_uses=False)):
            assert (await client.post(path + "promos", json=bad)).status_code == 422
        billing.issue_promo.assert_not_awaited()
        assert (await client.post(path + "promos", json=promo)).status_code == 200
        assert billing.issue_promo.await_args.args[1].code == "DEC"
        assert (await client.post(path + "promos", json={"disable": "DEC"})).status_code == 200
        billing.disable_promo.assert_awaited_once_with(pool, "DEC")
