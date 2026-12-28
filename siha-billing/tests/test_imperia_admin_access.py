"""Offline Telegram proofs and HTTP authorization tests without Telegram accounts."""
from base64 import urlsafe_b64encode
import json
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
import pytest

from api import admin_app
from api.admin import _common
from core import admin_access as identity
from core.admin_access import FULL, READ_ONLY, Principal
from stores import admin_access as access

ORIGIN = "https://" + admin_app.LOCAL_ADMIN
USER = 1234567890123456
BOT = 12345
NOW = 1_800_000_000


def signed(key, user, timestamp):
    pairs = {"user": json.dumps(user), "query_id": "test one", "auth_date": str(timestamp)}
    check = f"{BOT}:WebAppData\nauth_date={timestamp}\nquery_id=test one\nuser={pairs['user']}"
    signature = urlsafe_b64encode(key.sign(check.encode())).decode().rstrip("=")
    return urlencode(dict(pairs, signature=signature, hash="fixture"))


@pytest.fixture
def key(monkeypatch):
    private = Ed25519PrivateKey.generate()
    monkeypatch.setattr(identity, "TELEGRAM_KEY", private.public_key())
    return private


@pytest.mark.parametrize("bad", [None, 42, False, [], "0", "01", "-1", "3.2", "123\n",
                                  " 11", "１２", str(2**52), "1" * 17])
def test_id_is_canonical_decimal(bad):
    with pytest.raises(ValueError):
        identity.telegram_id(bad)
    assert identity.telegram_id(str(2**52 - 1)) == 2**52 - 1


def test_bot_id_is_local_only(monkeypatch, tmp_path):
    monkeypatch.setattr(identity.imperia, "HOME", tmp_path)
    monkeypatch.setenv("ADMIN_BOT_ID", "123")
    assert identity.admin_bot_id() is None
    (tmp_path / "admin_bot_id").write_text("12345\n", encoding="ascii")
    assert identity.admin_bot_id() == BOT


def test_telegram_proof_scope_age_and_replay_key(key):
    raw = signed(key, {"id": USER, "first_name": "Иван"}, NOW)
    uid, digest = identity.verify_launch(raw, BOT, NOW + 300)
    assert uid == USER
    reordered = "&".join(reversed(raw.replace("hash=fixture", "hash=other").split("&")))
    assert identity.verify_launch(reordered, BOT, NOW) == (uid, digest)
    for wrong in (raw.replace(str(USER), "1"), raw + "&user=1", raw + "&hash=test",
                  raw + "&other=test", raw.replace("signature=", "sig="), "", None, 123, "x" * 17000):
        with pytest.raises(ValueError):
            identity.verify_launch(wrong, BOT, NOW)
    for bot, now in [(BOT + 1, NOW), (BOT, NOW + 301), (BOT, NOW - 1)]:
        with pytest.raises(ValueError):
            identity.verify_launch(raw, bot, now)


@pytest.mark.parametrize("user", [{"id": True}, {"id": 0}, {"id": -4}, {"id": "1"}, {"id": 2**52},
                                  {"id": 1, "is_bot": True}, {"telegram_id": 1}, []])
def test_rejects_bad_signed_users(key, user):
    with pytest.raises(ValueError):
        identity.verify_launch(signed(key, user, NOW), BOT, NOW)


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app),
                             base_url=ORIGIN, headers={"Origin": ORIGIN})


@pytest.mark.asyncio
async def test_mini_login_identity_and_cookie(monkeypatch, key):
    import time
    pool = MagicMock()
    monkeypatch.setattr(admin_app.app.state, "db", pool, raising=False)
    monkeypatch.setattr(access, "open_session", AsyncMock(return_value=None))
    monkeypatch.setattr(identity, "admin_bot_id", lambda: None)
    data = {"initData": signed(key, {"id": USER}, int(time.time()))}
    async with client() as api:
        path = "/admin/api/telegram"
        assert (await api.post(path, json=data)).status_code == 503
        monkeypatch.setattr(identity, "admin_bot_id", lambda: BOT)
        for bad in (dict(data, role=FULL), {"id": USER}, {"initData": "unsigned"}, {}):
            assert (await api.post(path, json=bad)).status_code == 401
        access.open_session.assert_not_awaited()
        assert (await api.post(path, json=data)).status_code == 403
        assert access.open_session.await_args.args[1] == USER
        access.open_session.return_value = ("tg." + "a" * 64, READ_ONLY)
        response = await api.post(path, json=data)
        assert response.json() == {"status": "ok", "role": READ_ONLY}
        cookie = response.headers["set-cookie"].lower()
        assert all(item in cookie for item in ("httponly", "secure", "samesite=strict", "path=/admin"))
        assert "no-store" in response.headers["cache-control"]


@pytest.mark.asyncio
async def test_every_restricted_route_denied_to_reader(monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(admin_app.app.state, "db", pool, raising=False)
    monkeypatch.setattr(access, "identify", AsyncMock(return_value=Principal(USER, READ_ONLY)))
    async with client() as api:
        api.cookies.set(_common.COOKIE_NAME, "tg." + "a" * 64)
        api.headers.update({"X-Admin-Role": FULL, "X-Admin-Tier": "2"})
        response = await api.get("/admin")
        assert "Только чтение" in response.text and "draw-remind" not in response.text
        assert all(m == "GET" for m, _ in admin_app.READ)
        assert {p.rsplit("/", 1)[1] for _, p in admin_app.READ} == {
            "admin", "billing", "device-policy", "trial", "tariff-tickets", "payments", "summary", "tariffs", "nodes", "pools",
        }
        for method, path in admin_app.FULL_ONLY:
            result = await api.request(method, path, json={"role": FULL, "telegram_id": str(USER)})
            assert result.status_code == 403, (method, path)
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/admin/api/access", "/admin/api/config/draw-remind", "/admin/api/config/file",
                         "/admin/api/config/trial", "/admin/api/config/payments", "/admin/api/unknown"):
                assert (await api.request(method, path)).status_code == 403
        pool.acquire.assert_not_called()
        assert not pool.mock_calls
        pool.fetch = AsyncMock(return_value=[dict(payment_id="private", order_id="private", received_at="fixture",
                                                result="review", user_id="123", amount_kopecks="100")])
        data = (await api.get("/admin/api/config/payments")).json()
        assert set(data["items"][0]) == {"received_at", "result", "user_id", "amount_kopecks"}
        access.identify.return_value = None
        assert (await api.get("/admin/api/config/trial")).status_code == 401


@pytest.mark.asyncio
async def test_owner_access_and_csrf(monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(admin_app.app.state, "db", pool, raising=False)
    monkeypatch.setattr(access, "change", AsyncMock())
    path = "/admin/api/access"
    body = {"telegram_id": str(USER), "old_role": None, "role": READ_ONLY}
    async with client() as api:
        assert (await api.get(path)).status_code == 401
        assert (await api.post(path, json=body)).status_code == 401
        api.cookies.set(_common.COOKIE_NAME, _common._session_token("127.0.0.1"))
        for origin in ("null", "https://other.invalid", "https://127.0.0.1:7777"):
            assert (await api.post(path, json=body, headers={"Origin": origin, "Referer": ORIGIN})).status_code == 403
        api.headers.pop("Origin")
        assert (await api.post(path, json=body)).status_code == 403
        api.headers["Origin"] = ORIGIN
        for bad in (dict(body, actor="fake"), dict(body, telegram_id=USER), {}, []):
            assert (await api.post(path, json=bad)).status_code == 422
        access.change.assert_not_awaited()
        assert (await api.post(path, json=body)).status_code == 200
        access.change.assert_awaited_once_with(pool.acquire.return_value.__aenter__.return_value,
                                               Principal(None, FULL), USER, None, READ_ONLY)
        assert (await api.get("/admin/api/servers")).status_code == 403


@pytest.mark.asyncio
async def test_storage_authorization_before_writes():
    conn = MagicMock()
    for actor in (Principal(USER, FULL), Principal(11, READ_ONLY)):
        with pytest.raises(PermissionError):
            await access.change(conn, actor, USER, FULL, None)
    for old, new in [(FULL, FULL), (None, None), (None, "owner"), (None, 1), ([], FULL)]:
        with pytest.raises(ValueError):
            await access.change(conn, Principal(None, FULL), USER, old, new)
    assert not conn.mock_calls


@pytest.mark.asyncio
async def test_owner_session_binding_expiry_and_logout(monkeypatch):
    now = 100.0
    monkeypatch.setattr(_common, "time", MagicMock(monotonic=lambda: now))
    monkeypatch.setattr(_common, "_owner_sessions", {})
    async with client() as api:
        token = _common._session_token("127.0.0.1")
        other = _common._session_token("127.0.0.1")
        assert token != other
        api.cookies.set(_common.COOKIE_NAME, token)
        assert (await api.get("/admin")).status_code == 200
        assert (await api.get("/admin", headers={"X-Real-IP": "192.0.2.1"})).status_code == 302
        assert (await api.get("/admin/logout")).status_code == 302
        api.cookies.set(_common.COOKIE_NAME, token)
        assert (await api.get("/admin")).status_code == 302
        api.cookies.set(_common.COOKIE_NAME, other)
        assert (await api.get("/admin")).status_code == 200
        now += 8 * 3600
        assert (await api.get("/admin")).status_code == 302


@pytest.mark.asyncio
async def test_owner_login_needs_trusted_proxy_tier_on_test_domain():
    site = "https://test.klac.website"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app), base_url=site) as api:
        for tier in ("", "1", "3", "invalid"):
            result = await api.post("/admin/login", json={"password": "sample"},
                                    headers={"Origin": site, "X-Admin-Tier": tier})
            assert result.status_code == 403 and not result.cookies
