"""Offline contracts for subscription access, worker scheduling and admin controls."""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from api import admin_app, web
from core import imperia
from core.device_access import (
    BLOCKED, FULL, REMOVED, TOKEN, UNSUPPORTED, Policy, client_spec, hwid_hash, placeholder, sign_link,
)
from stores import subscription_devices as slots
from workers import arq_worker

START = datetime(2030, 1, 1, tzinfo=UTC)
PUBLIC_ID = "0123456789abcdef"
LINK = sign_link(PUBLIC_ID, "version1", "fixture")


def test_link_version_is_not_a_device_key():
    assert TOKEN.fullmatch(LINK)
    assert LINK == sign_link(PUBLIC_ID, "version1", "fixture")
    assert LINK != sign_link(PUBLIC_ID, "version2", "fixture")
    assert LINK != sign_link(PUBLIC_ID, "version1", "different")
    assert not TOKEN.fullmatch(LINK + "/other")
    assert not TOKEN.fullmatch("legacy")


@pytest.mark.parametrize("value", [None, "", "  ", "a,b", "a b", "a\0b", "a\nb", "а", "a" * 257])
def test_invalid_hwid_cannot_claim_a_slot(value):
    assert hwid_hash(PUBLIC_ID, value) is None


def test_fingerprint_is_scoped_and_case_sensitive():
    key = hwid_hash(PUBLIC_ID, "device+One")
    assert key and len(key) == 32
    assert key == hwid_hash(PUBLIC_ID, " device+One ")
    assert key != hwid_hash(PUBLIC_ID, "device+one")
    assert key != hwid_hash("fedcba9876543210", "device+One")


def test_panel_client_mapping():
    assert client_spec({"short_id": "xxxx", "public_id": "xxxx"}, 1) == {
        "email": "xxxx_xxxx_1", "limitIp": 4,
    }


@pytest.mark.parametrize("ttl", [1, 24, 48, 72])
def test_independent_expiry_boundaries(ttl):
    settings = Policy(ttl, 12)
    for requested, hours in [(True, ttl), (False, 72)]:
        end = START + timedelta(hours=hours)
        assert not settings.due(START, end - timedelta(microseconds=1), requested=requested)
        assert settings.due(START, end, requested=requested)


@pytest.mark.parametrize("hours", [0, -1, 73, True, 1.1, "24", None])
def test_policy_is_bounded(hours):
    with pytest.raises(ValueError):
        Policy(hours)
    with pytest.raises(ValueError):
        Policy(24, hours)


@pytest.mark.parametrize("title", [BLOCKED, FULL, REMOVED, UNSUPPORTED])
def test_denial_never_contains_access(title):
    profile, = placeholder(title)
    assert profile["remarks"] == title
    assert profile["outbounds"] == [{"tag": "blocked", "protocol": "blackhole", "settings": {}}]


@pytest.mark.asyncio
async def test_http_does_not_fall_back_to_legacy_or_trust_debug_headers(monkeypatch):
    legacy = AsyncMock()
    monkeypatch.setattr(web, "_get_subscription_impl", legacy)
    pool = MagicMock()
    monkeypatch.setattr(web.app.state, "db", pool, raising=False)
    fetch = AsyncMock(side_effect=[(placeholder(UNSUPPORTED), 12), (placeholder(FULL), 24),
                                   None, ([], 24), RuntimeError("unavailable")])
    monkeypatch.setattr(slots, "fetch_subscription", fetch)
    path = "/sub/" + LINK
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=imperia.SITE) as client:
        for method in ("HEAD", "OPTIONS", "POST"):
            assert (await client.request(method, path)).status_code == 403
        assert (await client.get("/sub/legacy")).status_code == 403
        fetch.assert_not_awaited()
        duplicate = [("X-HWID", "1"), ("X-HWID", "2"), ("X-Sub-Debug", "ignored")]
        res = await client.get(path, headers=duplicate)
        assert res.status_code == 200 and res.json() == placeholder(UNSUPPORTED)
        assert res.headers["profile-update-interval"] == "12"
        assert res.headers["vary"] == "X-HWID" and "no-store" in res.headers["cache-control"]
        assert fetch.await_args.args[-1] is None
        res = await client.get(path + "?format=plain", headers={"X-HWID": "device"})
        assert res.json() == placeholder(FULL) and fetch.await_args.args[-1] == "device"
        for status in (404, 503, 503):
            res = await client.get(path)
            assert res.status_code == status and res.json() == []
    legacy.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_failure_isolated_and_retryable(monkeypatch):
    pool = MagicMock()
    pool.fetch = AsyncMock(return_value=[{"user_id": 1}, {"user_id": 2}])
    maintain = AsyncMock(side_effect=[RuntimeError(), None, None, None])
    monkeypatch.setattr(slots, "maintain", maintain)
    ctx = {"db": pool}
    assert await arq_worker.maintain_devices(ctx) == {"checked": 2, "failed": 1}
    assert await arq_worker.maintain_devices(ctx) == {"checked": 2, "failed": 0}
    assert [call.args[1] for call in maintain.await_args_list] == [1, 2, 1, 2]


@pytest.mark.asyncio
async def test_admin_requires_auth_and_checks_hours(monkeypatch):
    pool = object()
    monkeypatch.setattr(admin_app.app.state, "db", pool, raising=False)
    read = AsyncMock(return_value=Policy())
    save = AsyncMock()
    monkeypatch.setattr(slots, "policy", read)
    monkeypatch.setattr(slots, "set_policy", save)
    path = "/admin/api/config/device-policy"
    origin = f"http://{imperia.HOST}:{imperia.WEB_PORT + 1}"
    payload = {"ttl_hours": 48, "update_hours": 12}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app),
                                 base_url=origin, headers={"Origin": origin}) as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.post(path, json=payload)).status_code == 401
        read.assert_not_awaited()
        from api.admin import _common
        client.cookies.set(_common.COOKIE_NAME, _common._session_token("127.0.0.1"))
        assert (await client.get(path)).json() == {"ttl_hours": 24, "update_hours": 24}
        for bad in ([], {}, dict(payload, force=500), dict(payload, ttl_hours=73),
                    dict(payload, update_hours=False)):
            assert (await client.post(path, json=bad)).status_code == 422
        assert (await client.post(path, json=payload, headers={"Origin": "https://other.invalid"})).status_code == 403
        save.assert_not_awaited()
        assert (await client.post(path, json=payload)).json() == payload
        save.assert_awaited_once_with(pool, Policy(48, 12))
