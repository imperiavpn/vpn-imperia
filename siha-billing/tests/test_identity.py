"""No provider, mailbox, database or Redis connection is required by these tests."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from api import customer, web
from core import auth, identity, imperia, mail, redis_store
from stores import cabinet

BASE = "https://" + imperia.HOST
ADDRESS = "person@example.invalid"


@pytest.mark.parametrize("value", ["", "person", "a@localhost", "a@-example.com", ".x@a.ru", "a@a..ru",
                                    "a@@a.ru", "a@a.ru\nbcc:x@example.com", "x" * 65 + "@a.ru", "a\0b@a.ru"])
def test_bad_address(value):
    with pytest.raises(ValueError):
        identity.address(value)


def test_normalization_does_not_merge_aliases():
    assert identity.address(" A+tag@EXAMPLE.invalid ") == "a+tag@example.invalid"
    assert identity.address("A.b@example.invalid") != identity.address("ab@example.invalid")


@pytest.fixture
def memory(monkeypatch):
    cache = {}

    async def put(key, value, seconds):
        assert 0 < seconds <= 86400
        cache[key] = value

    monkeypatch.setattr(redis_store, "setex", put)
    monkeypatch.setattr(redis_store, "get", AsyncMock(side_effect=cache.get))
    monkeypatch.setattr(redis_store, "getdel", AsyncMock(side_effect=lambda k: cache.pop(k, None)))
    monkeypatch.setattr(redis_store, "delete", AsyncMock(side_effect=lambda k: cache.pop(k, None)))
    return cache


@pytest.mark.asyncio
async def test_proof_purpose_expiration_and_revocation(memory):
    code = await identity.site_code(12, "link")
    assert len(code) == 22 and code not in str(memory)
    assert await identity.redeem(code, "login") is None
    assert await identity.redeem(code, "link") == 12
    assert await identity.redeem(code, "link") is None
    code = await identity.site_code(12, "login")
    memory["sess:epoch:12"] = "1"
    assert await identity.redeem(code, "login") is None
    code = await identity.site_code(12, "login")
    memory.clear()
    assert await identity.redeem(code, "login") is None


@pytest.mark.asyncio
async def test_mail_proof_is_private_and_bound(monkeypatch, memory):
    send = AsyncMock()
    monkeypatch.setattr(mail, "send_verification_code", send)
    challenge = await identity.send_code(ADDRESS, "signed-session")
    address, otp = send.await_args.args
    assert address == ADDRESS and len(otp) == 8 and otp.isdigit()
    assert all(v not in str(memory) for v in (ADDRESS, "signed-session", challenge))
    assert list(memory.values()) == ["5" + identity.digest(challenge, otp)]
    await identity.send_code(ADDRESS, "signed-session")
    assert len(memory) == 1
    await identity.send_code(ADDRESS, "")
    assert len(memory) == 2


@pytest.mark.asyncio
async def test_recent_cookie_has_shorter_lifetime(monkeypatch, memory):
    import itsdangerous.timed

    token = await auth.create_session_cookie(17)
    assert auth.recent_session(token) and not auth.recent_session(token + "bad")
    original = itsdangerous.timed.time.time()
    monkeypatch.setattr(itsdangerous.timed.time, "time", lambda: original + 901)
    assert not auth.recent_session(token)
    assert await auth.read_session_token(token) == 17


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["register", "link/email", "link/telegram", "email/code",
                                  "telegram/code", "telegram/redeem"])
async def test_boundaries(path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=BASE) as client:
        url = "/api/v1/auth/" + path
        assert (await client.post(url, json={})).status_code == 403
        client.headers["X-CSRF-Token"] = (await client.get("/api/csrf")).json()["token"]
        response = await client.post(url, json={"password": "do-not-echo", "tg_id": 1})
        assert response.status_code == (401 if path.startswith("link/") else 422)
        assert "do-not-echo" not in response.text and "no-store" in response.headers["cache-control"]
        assert (await client.get(url)).status_code == 403


@pytest.mark.asyncio
async def test_mail_unavailable_and_throttle(monkeypatch, memory):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=BASE) as client:
        client.headers["X-CSRF-Token"] = (await client.get("/api/csrf")).json()["token"]
        url = "/api/v1/auth/email/code"
        request = dict(intent="register", email=ADDRESS)
        limiter = AsyncMock(return_value=SimpleNamespace(allowed=False))
        monkeypatch.setattr(customer.ratelimit, "check", limiter)
        assert (await client.post(url, json=request)).status_code == 429
        limiter.return_value = SimpleNamespace(allowed=True)
        assert (await client.post(url, json=dict(request, intent="link"))).status_code == 401
        result = await client.post(url, json=request)
        assert result.status_code == 503 and result.json() == {"error": "mail_unavailable"}
        assert not memory
        send = AsyncMock()
        monkeypatch.setattr(mail, "send_verification_code", send)
        result = await client.post(url, json=request)
        assert result.status_code == 200 and set(result.json()) == {"challenge", "expires_in"}
        assert send.await_args.args[1] not in result.text and ADDRESS not in result.text


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["short", "x" * 73, "я" * 37])
async def test_registration_password_bound(monkeypatch, password):
    monkeypatch.setattr(customer, "limited", AsyncMock(return_value=False))
    verify = AsyncMock()
    monkeypatch.setattr(identity, "verify_code", verify)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=BASE) as client:
        client.headers["X-CSRF-Token"] = (await client.get("/api/csrf")).json()["token"]
        result = await client.post("/api/v1/auth/register", json={
            "email": ADDRESS, "password": password, "challenge": "a" * 32, "code": "12345678",
        })
        assert result.status_code == 422 and password not in result.text
        verify.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_subscription_ownership():
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[{"id": 33, "user_id": 8}, {"id": 41, "user_id": 9}])
    customer = cabinet.Cabinet(conn, 8, {}, None)
    with pytest.raises(ValueError, match="Choose subscription"):
        await customer.owner(None)
    assert await customer.owner(41) == 9
    with pytest.raises(cabinet.OrderNotFound):
        await customer.owner(9)
