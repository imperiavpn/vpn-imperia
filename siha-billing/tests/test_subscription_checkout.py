"""Stage 7.2. Exercise pricing and the admin HTTP boundary without network access."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from core import imperia
from core.subscriptions import Tariff, Tier, TrialSettings, quote

START = datetime(2030, 1, 1, tzinfo=UTC)
PLAN = Tariff("Месяц", 30, (Tier(2, 30_000), Tier(5, 60_000)))
TRIAL = Tariff("Пробный доступ", 7, (Tier(1, 0),))
CURRENT = dict(id=45, tariff_id=3, device_limit=2, total_kopecks=30_000,
               starts_at=START, ends_at=START + timedelta(days=30), is_trial=False)


def draft(operation="purchase", *, tariff=PLAN, devices=2, at=START, current=None, tail=None):
    return quote(order_id=uuid4(), user_id=1, operation=operation, tariff_id=3,
                 tariff=tariff, devices=devices, at=at, is_trial=tariff is TRIAL,
                 current=current, tail=tail)


def test_purchase_and_replay():
    order = draft()
    assert order.status(START) == "pending"
    assert order.due_kopecks == order.total_kopecks == 30_000
    assert order.check_confirmation(30_000, START)
    confirmed = replace(order, confirmed_at=START)
    assert confirmed.status(order.expires_at) == "confirmed"
    assert not confirmed.check_confirmation(30_000, order.expires_at)
    with pytest.raises(ValueError):
        confirmed.check_confirmation(29_999, START)


@pytest.mark.parametrize("price", [True, 30_000.0, 0, 29_999, 30_001, -1, "30000"])
def test_payment_must_match_integer_amount(price):
    with pytest.raises(ValueError):
        draft().check_confirmation(price, START)


def test_order_window():
    order = draft()
    assert order.expires_at == START + timedelta(minutes=15)
    assert order.status(order.expires_at) == "expired"
    for at in (START - timedelta(seconds=1), order.expires_at):
        with pytest.raises(ValueError):
            order.check_confirmation(30_000, at)
    cancelled = replace(order, cancelled_at=START)
    assert cancelled.status(START) == "cancelled"
    with pytest.raises(ValueError):
        cancelled.check_confirmation(30_000, START)


def test_upgrade_quote_locked_before_payment():
    at = START + timedelta(days=20)
    order = draft("upgrade", devices=5, current=CURRENT, tail=CURRENT, at=at)
    assert order.previous_limit == 2 and order.device_limit == 5
    assert order.previous_end == CURRENT["ends_at"] and order.upgrade_period_id == 45
    assert order.total_kopecks == 60_000 and order.due_kopecks == 10_000
    assert order.check_confirmation(10_000, at + timedelta(minutes=13))
    near_end = draft("upgrade", devices=5, current=CURRENT, tail=CURRENT,
                     at=CURRENT["ends_at"] - timedelta(minutes=5))
    assert near_end.expires_at == CURRENT["ends_at"]
    with pytest.raises(ValueError):
        near_end.check_confirmation(near_end.due_kopecks, near_end.expires_at)


def test_downgrade_only_for_next_term():
    current = dict(CURRENT, device_limit=5, total_kopecks=60_000)
    with pytest.raises(ValueError, match="higher tier"):
        draft("upgrade", current=current, tail=current)
    order = draft("renew", tail=current)
    assert order.previous_limit == 5 and order.previous_end == current["ends_at"]
    assert order.upgrade_period_id is None and order.due_kopecks == 30_000


@pytest.mark.parametrize(("op", "kwargs"), [
    ("topup", {}), ("purchase", {"tail": CURRENT}), ("renew", {}), ("upgrade", {}),
    ("upgrade", {"current": dict(CURRENT, tariff_id=5), "devices": 5}),
    ("purchase", {"tariff": TRIAL, "devices": 1}),
    ("trial", {"tariff": PLAN}), ("trial", {"tariff": TRIAL, "devices": 2}),
    ("trial", {"tariff": TRIAL, "devices": 1, "tail": CURRENT}),
    ("trial", {"tariff": TRIAL, "devices": 1, "tail": dict(CURRENT, is_trial=True)}),
    ("purchase", {"tariff": Tariff("Free", 10, (Tier(2, 0),))}),
])
def test_reject_invalid_checkout(op, kwargs):
    with pytest.raises(ValueError):
        draft(op, **kwargs)


def test_trial_and_first_purchase():
    assert not draft("trial", tariff=TRIAL, devices=1).due_kopecks
    tail = dict(CURRENT, is_trial=True, device_limit=1)
    assert draft(tail=tail).previous_end == tail["ends_at"]


@pytest.mark.parametrize("values", [
    (1, 7, 0), ("true", 7, 0), (False, True, 0), (True, 0, 0), (True, 3651, 0),
    (True, 7, -1), (False, 7, 0.1), (True, 7, False), (True, 7, 2**53),
])
def test_strict_trial_settings(values):
    with pytest.raises(ValueError):
        TrialSettings(*values)


@pytest.mark.asyncio
async def test_trial_admin_access_validation_and_roundtrip(monkeypatch):
    from api import admin_app
    from stores import subscriptions

    settings = TrialSettings(True, 7, 1205, 1)
    payload = dict(enabled=True, duration_days=7, price_kopecks=1205, base_tickets=1)
    save = AsyncMock(return_value=4)
    read = AsyncMock(return_value=(4, settings))
    monkeypatch.setattr(subscriptions, "configure_trial", save)
    monkeypatch.setattr(subscriptions, "trial_settings", read)
    from unittest.mock import MagicMock
    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.transaction = MagicMock()
    conn.fetchval = AsyncMock(side_effect=[[], 0])
    pool.fetchval = AsyncMock(return_value=[])
    monkeypatch.setattr(admin_app.app.state, "db", pool, raising=False)
    path = "/admin/api/config/trial"
    origin = f"http://{imperia.HOST}:{imperia.WEB_PORT + 1}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app),
                                 base_url=origin, headers={"Origin": origin}) as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.post(path, json=payload)).status_code == 401
        read.assert_not_awaited()
        from api.admin import _common
        client.cookies.set(_common.COOKIE_NAME, _common._session_token("127.0.0.1"))
        assert (await client.post(path, json=payload,
                                  headers={"Origin": "https://other.invalid"})).status_code == 403
        for bad in ([], {}, {"enabled": False}, dict(payload, duration_days=0),
                    dict(payload, price_kopecks=True), dict(payload, enabled=1),
                    dict(payload, base_tickets=True), dict(payload, device_limit=3)):
            assert (await client.post(path, json=bad)).status_code == 422
        save.assert_not_awaited()
        assert (await client.post(path, json=payload)).json()["trial"] == payload
        save.assert_awaited_once_with(conn, settings)
        assert (await client.get(path)).json()["trial"] == payload
