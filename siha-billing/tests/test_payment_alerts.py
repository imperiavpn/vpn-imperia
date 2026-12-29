"""Алерт владельцу «клиенты не могут пополнить» (`stores/payment_alerts`) — тест=бой.

Боевой кейс ноя-2026: Platega/DDoS-Guard перестала принимать соединения с мастера, клиенты
видели «Платёжный сервис временно недоступен», а владелец узнал случайно. Теперь первая же
неудача create_payment → алерт в админ-форум (повторы с троттлом + счётчик), первая успешная
оплата после сбоя → «восстановлено». Redis/Telegram не нужны — мокаются.
"""
from __future__ import annotations

import json

import pytest

from stores import payment_alerts as pa
from stores import payments


class FakeRedis:
    def __init__(self):
        self.d: dict[str, str] = {}

    async def set(self, key, val, nx=False, ex=None):
        if nx and key in self.d:
            return None
        self.d[key] = str(val)
        return True

    async def get(self, key):
        return self.d.get(key)

    async def incr(self, key):
        self.d[key] = str(int(self.d.get(key, "0")) + 1)
        return int(self.d[key])

    async def expire(self, key, ttl):
        return True

    async def getdel(self, key):
        return self.d.pop(key, None)

    async def delete(self, key):
        return 1 if self.d.pop(key, None) is not None else 0


@pytest.fixture
def env(monkeypatch):
    sent: list[str] = []
    fr = FakeRedis()

    async def fake_get_redis():
        return fr

    async def fake_send(text):
        sent.append(text)
        return True

    monkeypatch.setattr(pa.redis_store, "get_redis", fake_get_redis)
    monkeypatch.setattr(pa, "_send", fake_send)
    monkeypatch.setattr(pa.config, "PAYMENT_FAIL_ALERT_ENABLED", True, raising=False)
    monkeypatch.setattr(pa.config, "PAYMENT_FAIL_ALERT_THROTTLE_MIN", 15, raising=False)
    monkeypatch.setattr(pa, "_mem", {"since": 0.0, "count": 0, "sent": 0.0})
    return {"sent": sent, "redis": fr}


FAIL = dict(kind="connect_timeout", side="theirs_or_route",
            hint="Platega не приняла подключение вовремя", detail="ConnectTimeout через 20.1 с",
            user_id=306, amount=300)


# ────────────── чистые тексты ──────────────
@pytest.mark.parametrize("sec,want", [(45, "45 с"), (720, "12 мин"), (3900, "1 ч 05 мин"), (-5, "0 с")])
def test_fmt_duration(sec, want):
    assert pa.fmt_duration(sec) == want


def test_down_alert_text_escapes_and_has_facts():
    t = pa.format_down_alert(kind="http_4xx", side="ours", hint="a<b", detail="<html>x</html>",
                             user_id=306, amount=300, count=3, since_ts=0, throttle_min=15)
    assert "Клиенты не могут пополнить" in t and "наша сторона" in t
    assert "&lt;html&gt;" in t and "<html>" not in t and "a&lt;b" in t     # HTML экранирован
    assert "юзер 306, 300₽" in t and "попыток: 3" in t and "15 мин" in t


def test_recovered_alert_text():
    t = pa.format_recovered_alert(since_ts=1000, now_ts=1000 + 720, count=4)
    assert "снова работает" in t and "12 мин" in t and "попыток: 4" in t


@pytest.mark.parametrize("code,kind,side", [
    (401, "auth", "ours"), (502, "http_5xx", "theirs_or_route"), (400, "http_4xx", "unknown"),
])
def test_classify_http_failure(code, kind, side):
    k, s, hint = payments.classify_http_failure(code)
    assert (k, s) == (kind, side) and hint


# ────────────── поток: первый алерт сразу, повтор с троттлом, «восстановлено» ──────────────
@pytest.mark.asyncio
async def test_first_failure_alerts_then_throttles_then_recovers(env):
    assert await pa.alert_create_failed(**FAIL) is True               # первая — сразу
    assert await pa.alert_create_failed(**FAIL) is False              # повтор в окне — молчим
    assert len(env["sent"]) == 1 and "попыток: 1" in env["sent"][0]
    assert env["redis"].d[pa._K_COUNT] == "2"                         # но попытки считаем
    assert await pa.alert_create_ok() is True                         # заработало → «восстановлено»
    assert "снова работает" in env["sent"][1] and "попыток: 2" in env["sent"][1]
    assert not any(k in env["redis"].d for k in (pa._K_DOWN, pa._K_COUNT, pa._K_SENT))


@pytest.mark.asyncio
async def test_success_without_outage_sends_nothing(env):
    assert await pa.alert_create_ok() is False and env["sent"] == []


@pytest.mark.asyncio
async def test_outage_start_time_kept_across_failures(env):
    env["redis"].d[pa._K_DOWN] = json.dumps({"since": 1234.0})
    await pa.alert_create_failed(**FAIL)
    assert json.loads(env["redis"].d[pa._K_DOWN])["since"] == 1234.0  # начало сбоя не сдвигаем


@pytest.mark.asyncio
async def test_redis_down_falls_back_to_memory_throttle(env, monkeypatch):
    async def broken():
        raise ConnectionError("redis down")
    monkeypatch.setattr(pa.redis_store, "get_redis", broken)
    assert await pa.alert_create_failed(**FAIL) is True
    assert await pa.alert_create_failed(**FAIL) is False              # троттл в памяти
    assert await pa.alert_create_ok() is True and "попыток: 2" in env["sent"][-1]
    assert await pa.alert_create_ok() is False                        # один раз


@pytest.mark.asyncio
async def test_disabled_flag_sends_nothing(env, monkeypatch):
    monkeypatch.setattr(pa.config, "PAYMENT_FAIL_ALERT_ENABLED", False, raising=False)
    assert await pa.alert_create_failed(**FAIL) is False
    assert await pa.alert_create_ok() is False and env["sent"] == []


# ────────────── create_payment зовёт алерты (фоном) ──────────────
class _Resp:
    def __init__(self, code, body=None, text=""):
        self.status_code, self._body, self.text = code, body, text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def _patch_create(monkeypatch, resp):
    fired: list = []

    class _Client:
        async def post(self, *a, **kw):
            return resp

    async def fake_client(kind=None):
        return _Client()

    async def no_journal(*a, **kw):
        return None

    from core import error_log, http_client
    monkeypatch.setattr(payments.config, "PLATEGA_MERCHANT_ID", "m", raising=False)
    monkeypatch.setattr(payments.config, "PLATEGA_API_KEY", "k", raising=False)
    monkeypatch.setattr(http_client, "get_external_client", fake_client)
    monkeypatch.setattr(error_log, "log_error", no_journal)
    monkeypatch.setattr(pa, "fire", lambda coro: fired.append(coro))
    return fired


@pytest.mark.asyncio
async def test_create_payment_401_fires_auth_alert(env, monkeypatch):
    fired = _patch_create(monkeypatch, _Resp(401, text="bad key"))
    with pytest.raises(payments.PaymentError) as ei:
        await payments.create_payment(user_id=306, amount=300)
    assert "auth" in str(ei.value) and ei.value.kind == "auth" and ei.value.side == "ours"
    assert len(fired) == 1
    await fired[0]                                                    # выполняем фоновый алерт
    assert "наша сторона" in env["sent"][0] and "HTTP 401" in env["sent"][0]


@pytest.mark.asyncio
async def test_create_payment_success_fires_recovery_check(env, monkeypatch):
    env["redis"].d[pa._K_DOWN] = json.dumps({"since": 1.0})          # до этого был сбой
    fired = _patch_create(monkeypatch, _Resp(200, {"transactionId": "t", "url": "https://p"}))
    data = await payments.create_payment(user_id=306, amount=300)
    assert data["url"] == "https://p" and len(fired) == 1
    await fired[0]
    assert "снова работает" in env["sent"][0]


@pytest.mark.asyncio
async def test_validation_style_error_without_kind_fires_nothing(env, monkeypatch):
    """PaymentError без kind (не сбой Platega) алерт не шлёт."""
    fired: list = []
    monkeypatch.setattr(pa, "fire", lambda coro: fired.append(coro))

    async def boom(**kw):
        raise payments.PaymentError("что-то пользовательское")
    monkeypatch.setattr(payments, "_create_payment_call", boom)
    with pytest.raises(payments.PaymentError):
        await payments.create_payment(user_id=1, amount=100)
    assert fired == []


def test_down_alert_names_real_provider():
    """Алерт владельцу не должен подписывать сбой LAVA именем Platega (дек-2026)."""
    kw = dict(kind="auth", side="ours", hint="подпись не принята", detail="HTTP 401",
              user_id=301, amount=100, count=1, since_ts=0, throttle_min=15)
    lava = pa.format_down_alert(provider="lava", **kw)
    assert "LAVA: <code>HTTP 401</code>" in lava and "Platega" not in lava
    # сторона «их» тоже называет провайдера
    theirs = pa.format_down_alert(
        provider="lava", **{**kw, "side": "theirs_or_route"})
    assert "LAVA или сеть до неё" in theirs
    # дефолт = прежний текст Platega
    assert pa.format_down_alert(**kw) == \
        pa.format_down_alert(provider="platega", **kw)
    assert "Platega: <code>HTTP 401</code>" in pa.format_down_alert(**kw)


def test_method_provider_pure():
    assert payments.method_provider({"provider": "LAVA"}) == "lava"
    assert payments.method_provider({"provider": ""}) == "platega"
    assert payments.method_provider(None) == "platega"
