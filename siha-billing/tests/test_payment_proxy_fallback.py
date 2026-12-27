"""Обход блокировки Platega: платёж создаётся через прокси-ноду, когда прямой путь
закрыт (боевой кейс ноя-2026 — ТСПУ режет IP Platega, с мастера TCP не встаёт, из США
те же адреса отвечают).

Контракт: прямой путь пробуем ПЕРВЫМ; сетевой сбой «соединение не состоялось» → сразу
повтор через прокси + метка в Redis на PAYMENT_PROXY_STICKY_MIN; успех по прямому пути
метку снимает; сбой самой прокси-ноды → `proxy_pool.mark_bad` (пул возьмёт другую).
⚠️ Таймаут ЧТЕНИЯ не ретраим — платёж мог уже создаться, повтор сделал бы ВТОРОЙ.
Сеть/Redis не нужны — мокаются.
"""
from __future__ import annotations

import httpx
import pytest

from stores import payment_alerts, payments, proxy_pool

PROXY = "http://u:p@nl.x:8888"


@pytest.mark.parametrize("exc,want", [
    (httpx.ConnectTimeout(""), True),                       # TCP не встал → дубля не будет
    (httpx.ConnectError("Network is unreachable"), True),
    (httpx.ProxyError("502"), True),
    (httpx.ReadTimeout(""), False),                         # ⚠️ платёж мог создаться
    (httpx.WriteTimeout(""), False),
    (httpx.RemoteProtocolError("disconnected"), False),
])
def test_should_retry_via_proxy(exc, want):
    assert payments.should_retry_via_proxy(exc) is want


class _Resp:
    status_code = 200
    text = "{}"

    def json(self):
        return {"transactionId": "t1", "url": "https://pay"}


class _Client:
    """Клиент, который либо отдаёт ответ, либо бросает заданное исключение."""

    def __init__(self, *, exc=None):
        self.exc, self.calls = exc, 0

    async def post(self, *a, **kw):
        self.calls += 1
        if self.exc:
            raise self.exc
        return _Resp()


@pytest.fixture
def env(monkeypatch):
    state: dict = {"redis": {}, "bad": [], "proxy": PROXY,
                   "direct": _Client(), "via": _Client()}

    async def fake_get(k):
        return state["redis"].get(k)

    async def fake_setex(k, v, ttl):
        state["redis"][k] = v

    async def fake_delete(k):
        state["redis"].pop(k, None)

    async def resolve_proxy():
        return state["proxy"]

    async def get_external_client():
        return state["direct"]

    async def get_via_proxy_client(proxy):
        state["via_proxy_url"] = proxy
        return state["via"]

    async def mark_bad(url, reason=""):
        state["bad"].append((url, reason))
        return True

    async def no_journal(*a, **kw):
        return None

    from core import error_log, http_client
    monkeypatch.setattr(payments.config, "PLATEGA_MERCHANT_ID", "m", raising=False)
    monkeypatch.setattr(payments.config, "PLATEGA_API_KEY", "k", raising=False)
    monkeypatch.setattr(payments.config, "PAYMENT_PROXY_FALLBACK_ENABLED", True, raising=False)
    monkeypatch.setattr(payments.redis_store, "get", fake_get)
    monkeypatch.setattr(payments.redis_store, "setex", fake_setex)
    monkeypatch.setattr(payments.redis_store, "delete", fake_delete)
    monkeypatch.setattr(http_client, "resolve_proxy", resolve_proxy)
    monkeypatch.setattr(http_client, "get_external_client", get_external_client)
    monkeypatch.setattr(http_client, "get_via_proxy_client", get_via_proxy_client)
    monkeypatch.setattr(proxy_pool, "mark_bad", mark_bad)
    monkeypatch.setattr(error_log, "log_error", no_journal)
    monkeypatch.setattr(payment_alerts, "fire", lambda coro: coro.close())
    return state


@pytest.mark.asyncio
async def test_direct_blocked_retries_via_proxy_and_remembers(env):
    env["direct"] = _Client(exc=httpx.ConnectTimeout(""))
    data = await payments.create_payment(user_id=306, amount=300)
    assert data["url"] == "https://pay"                     # клиент получил ссылку сразу
    assert env["direct"].calls == 1 and env["via"].calls == 1
    assert env["via_proxy_url"] == PROXY
    assert payments._K_PAY_PROXY in env["redis"]            # следующий запрос — через прокси


@pytest.mark.asyncio
async def test_marked_mode_goes_straight_via_proxy(env):
    env["redis"][payments._K_PAY_PROXY] = "1"
    env["direct"] = _Client(exc=httpx.ConnectTimeout(""))   # прямой не должен дёргаться
    data = await payments.create_payment(user_id=306, amount=300)
    assert data["url"] == "https://pay"
    assert env["direct"].calls == 0 and env["via"].calls == 1


@pytest.mark.asyncio
async def test_direct_success_clears_mark(env):
    env["redis"][payments._K_PAY_PROXY] = "1"
    env["via"] = _Client(exc=httpx.ConnectTimeout(""))
    env["redis"].pop(payments._K_PAY_PROXY)                 # метки нет → идём прямо
    data = await payments.create_payment(user_id=306, amount=300)
    assert data["url"] == "https://pay" and env["direct"].calls == 1
    assert payments._K_PAY_PROXY not in env["redis"]        # прямой путь жив


@pytest.mark.asyncio
async def test_read_timeout_is_not_retried_no_double_payment(env):
    env["direct"] = _Client(exc=httpx.ReadTimeout(""))
    with pytest.raises(payments.PaymentError):
        await payments.create_payment(user_id=306, amount=300)
    assert env["via"].calls == 0                            # ⚠️ второй платёж не создаём
    assert payments._K_PAY_PROXY not in env["redis"]


@pytest.mark.asyncio
async def test_proxy_node_failure_marks_it_bad(env):
    env["redis"][payments._K_PAY_PROXY] = "1"
    env["via"] = _Client(exc=httpx.ProxyError("502 Bad Gateway"))
    with pytest.raises(payments.PaymentError) as ei:
        await payments.create_payment(user_id=306, amount=300)
    assert env["bad"] and env["bad"][0][0] == PROXY         # пул возьмёт другую ноду
    assert "через прокси" in ei.value.detail
    assert payments._K_PAY_PROXY in env["redis"]            # прямой путь всё ещё закрыт


@pytest.mark.asyncio
async def test_no_proxy_configured_behaves_as_before(env):
    env["proxy"] = ""
    env["direct"] = _Client(exc=httpx.ConnectTimeout(""))
    with pytest.raises(payments.PaymentError) as ei:
        await payments.create_payment(user_id=306, amount=300)
    assert ei.value.kind == "connect_timeout" and env["via"].calls == 0


@pytest.mark.asyncio
async def test_fallback_disabled_keeps_direct_only(env, monkeypatch):
    monkeypatch.setattr(payments.config, "PAYMENT_PROXY_FALLBACK_ENABLED", False, raising=False)
    env["redis"][payments._K_PAY_PROXY] = "1"               # метка есть, но флаг выключен
    data = await payments.create_payment(user_id=306, amount=300)
    assert data["url"] == "https://pay" and env["via"].calls == 0
