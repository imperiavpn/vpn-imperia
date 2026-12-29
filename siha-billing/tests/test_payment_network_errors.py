"""«Платёжный сервис временно недоступен» = СЕТЕВАЯ ошибка до Platega (httpx.HTTPError в
create_payment). Юзер видит одну фразу, а владельцу нужно понять, чья сторона: раньше в лог
шёл только str(e) — у таймаутов httpx он ПУСТОЙ («network error: »). Теперь
`classify_network_error` (тест=бой) даёт вид+сторону+подсказку, а create_payment пишет это в
«Журнал ошибок» админки. Сеть не нужна — клиент и журнал мокаются.
"""
from __future__ import annotations

import httpx
import pytest

from stores import payment_alerts, payments


@pytest.fixture(autouse=True)
def _no_background_alerts(monkeypatch):
    """Алерт владельцу уходит фоновой задачей — тут её не запускаем (проверяется в
    test_payment_alerts), чтобы тест не лез в Redis/Telegram."""
    fired: list = []

    def _collect(coro):
        fired.append(coro)
        coro.close()
    monkeypatch.setattr(payment_alerts, "fire", _collect)
    return fired

OURS, THEIRS = "ours", "theirs_or_route"


@pytest.mark.parametrize("exc,kind,side", [
    (httpx.ConnectTimeout(""), "connect_timeout", THEIRS),
    (httpx.ReadTimeout(""), "timeout", THEIRS),
    (httpx.ConnectError("[Errno -3] Temporary failure in name resolution"), "dns", OURS),
    (httpx.ConnectError("[Errno -2] Name or service not known"), "dns", OURS),
    (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                        "certificate has expired"), "tls", OURS),
    (httpx.ProxyError("502 Bad Gateway"), "proxy", OURS),
    (httpx.ConnectError("[Errno 101] Network is unreachable"), "no_route", OURS),
    (httpx.ConnectError("[Errno 111] Connection refused"), "refused", THEIRS),
    (httpx.RemoteProtocolError("Server disconnected without sending a response."), "dropped", THEIRS),
    (httpx.ConnectError("All connection attempts failed"), "network", THEIRS),
])
def test_classify_network_error(exc, kind, side):
    k, s, hint = payments.classify_network_error(exc)
    assert (k, s) == (kind, side) and hint


@pytest.mark.asyncio
async def test_create_payment_timeout_journals_kind_and_keeps_user_message(monkeypatch):
    journal: list[dict] = []

    class _Client:
        async def post(self, *a, **kw):
            raise httpx.ConnectTimeout("")

    async def fake_client(kind=None):
        return _Client()

    async def fake_log_error(message, **kw):
        journal.append({"message": message, **kw})

    from core import error_log, http_client
    monkeypatch.setattr(payments.config, "PLATEGA_MERCHANT_ID", "m", raising=False)
    monkeypatch.setattr(payments.config, "PLATEGA_API_KEY", "k", raising=False)
    monkeypatch.setattr(http_client, "get_external_client", fake_client)
    monkeypatch.setattr(error_log, "log_error", fake_log_error)

    with pytest.raises(payments.PaymentError) as ei:
        await payments.create_payment(user_id=7, amount=100)
    assert str(ei.value) == "Платёжный сервис временно недоступен."      # юзеру — как раньше
    assert len(journal) == 1
    j = journal[0]
    assert j["source"] == "platega" and "ConnectTimeout" in j["message"]
    assert j["context"]["kind"] == "connect_timeout" and j["context"]["side"] == THEIRS
    assert j["context"]["url"].endswith("/v2/transaction/process")


@pytest.mark.asyncio
async def test_journal_failure_never_breaks_payment_error(monkeypatch):
    class _Client:
        async def post(self, *a, **kw):
            raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution")

    async def fake_client(kind=None):
        return _Client()

    async def broken_log_error(*a, **kw):
        raise RuntimeError("disk full")

    from core import error_log, http_client
    monkeypatch.setattr(payments.config, "PLATEGA_MERCHANT_ID", "m", raising=False)
    monkeypatch.setattr(payments.config, "PLATEGA_API_KEY", "k", raising=False)
    monkeypatch.setattr(http_client, "get_external_client", fake_client)
    monkeypatch.setattr(error_log, "log_error", broken_log_error)
    with pytest.raises(payments.PaymentError):
        await payments.create_payment(user_id=7, amount=100)


# ───────── имя провайдера в сбоях (дек-2026) ─────────
# Боевая путаница: сбой LAVA (401 на api.lava.ru/business/invoice/create) попадал в
# «Журнал ошибок» админки как «Platega: платёж не создан … наша сторона» с подсказкой
# про X-MerchantId/X-Secret и source=platega — владелец искал проблему не там.
@pytest.mark.parametrize("prov,label", [
    ("lava", "LAVA"), ("LAVA", "LAVA"), (" lava ", "LAVA"),
    ("platega", "Platega"), ("", "Platega"), (None, "Platega"), ("unknown", "Platega"),
])
def test_provider_label(prov, label):
    assert payments.provider_label(prov) == label


def test_classify_http_failure_401_names_right_keys():
    """401 должен советовать ключи ИМЕННО этого провайдера."""
    _, _, lava_hint = payments.classify_http_failure(401, "lava")
    assert "LAVA_SECRET_KEY" in lava_hint and "LAVA_SHOP_ID" in lava_hint
    assert "X-MerchantId" not in lava_hint

    _, _, pl_hint = payments.classify_http_failure(401, "platega")
    assert "X-MerchantId" in pl_hint and "LAVA" not in pl_hint

    # дефолт (без аргумента) = прежнее поведение Platega
    assert payments.classify_http_failure(401) == payments.classify_http_failure(401, "platega")


def test_classify_network_error_mentions_provider():
    _, _, hint = payments.classify_network_error(httpx.ConnectTimeout("x"), "lava")
    assert "LAVA" in hint and "Platega" not in hint
    # дефолт не меняет поведение для Platega
    assert payments.classify_network_error(httpx.ConnectTimeout("x")) == \
        payments.classify_network_error(httpx.ConnectTimeout("x"), "platega")
