"""7.9 regression checks run in the default offline CI suite."""
from unittest.mock import AsyncMock

import httpx
import pytest

import check_package
from api import admin_app, web
from core import auth, config, imperia, redis_store
from core.cabinet import Selection


@pytest.mark.parametrize("name", [
    "HAPP_CRYPTO_API_URL", "APP_LINK_HAPP_CRYPT5_ENABLED", "APP_LINK_V2RAYTUN_CRYPT_ENABLED",
    "MIN_TOPUP_AMOUNT", "PRICE_PER_DEVICE", "BONUS_SUBSCRIBE", "PROMO_MODE", "BONUS_MODE",
])
def test_old_settings_cannot_be_reactivated(name):
    assert not hasattr(config, name)
    with pytest.raises(ValueError):
        imperia.validate_business({name: 1})


def test_retired_modules_excluded_from_bundle():
    files = {path.relative_to(check_package.BASE).as_posix() for path in check_package.package_paths()}
    assert {"core/app_links.py", "stores/billing.py", "stores/bypass.py", "stores/payments.py",
            "workers/notify_balance.py", "workers/bypass_billing.py", "panel/xray_json.py",
            "api/admin/payments.py", "api/admin/users.py"}.isdisjoint(files)
    assert {"api/customer.py", "stores/subscription_billing.py", "panel/subscription_json.py"} <= files


@pytest.mark.parametrize("field", [
    "balance", "balance_main", "balance_bonus", "plan_id", "billing_period", "price_per_day", "topup",
])
def test_no_legacy_checkout_inputs(field):
    with pytest.raises(ValueError):
        Selection(operation="purchase", tariff_id=1, devices=2, **{field: 1})


def test_only_current_api_handlers_are_registered():
    paths = [route.path for route in web.app.routes]
    assert [path for path in paths if path.startswith("/sub/")] == ["/sub/{token}"]
    assert {path for path in paths if path.startswith("/api/") and not path.startswith("/api/v1/")} == {
        "/api/draw", "/api/csrf", "/api/brand/{name}",
    }
    admin = {(method, route.path) for route in admin_app.app.routes
             if route.path.startswith("/admin/api/") for method in route.methods}
    assert admin == {pair for pair in admin_app.PUBLIC | admin_app.READ | admin_app.FULL_ONLY
                     if pair[1].startswith("/admin/api/")}


@pytest.mark.asyncio
async def test_retired_routes_deny_even_valid_csrf():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url="https://" + imperia.HOST) as client:
        csrf = (await client.get("/api/csrf")).json()["token"]
        for path in ("/api/payment/create", "/api/payment/webhook/platega", "/api/device/create",
                     "/api/v1/wallet", "/api/v1/topup"):
            response = await client.post(path, headers={"X-CSRF-Token": csrf})
            assert response.status_code == 403 and response.json()["status"] == "disabled"
        for path in ("/api/applink", "/app/happ/test", "/connect/test"):
            assert (await client.get(path)).status_code == 403


@pytest.mark.asyncio
async def test_session_requires_live_nonce_and_current_account_epoch(monkeypatch):
    cache = {}

    async def put(key, value, ttl):
        assert 0 < ttl <= 86400
        cache[key] = value

    monkeypatch.setattr(redis_store, "setex", put)
    monkeypatch.setattr(redis_store, "get", AsyncMock(side_effect=cache.get))
    monkeypatch.setattr(redis_store, "delete", AsyncMock(side_effect=cache.pop))
    first = await auth.create_session_cookie(23)
    second = await auth.create_session_cookie(23)
    assert first != second and await auth.read_session_token(first) == 23
    await auth.revoke_session(first)
    assert await auth.read_session_token(first) is None
    assert await auth.read_session_token(second) == 23
    cache["sess:epoch:23"] = "1"
    assert await auth.read_session_token(second) is None
    assert await auth.read_session_token(await auth.create_session_cookie(23)) == 23
