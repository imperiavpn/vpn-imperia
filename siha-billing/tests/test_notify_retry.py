"""Тесты единого персонального нотифа: ретрай TG на транзиентных ошибках,
notify_personal (колокольчик+push) и notify_devices_paused.

Без БД/сети: sender/sleep инъектируются, notify_user/notifications_store/db
мокаются. Регресс на реальный прод-баг: ConnectTimeout через флейковый прокси
ронял balance_stopped у TG-only юзера (email пуст → «no available channel»).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from stores import notifications


# ═════════ Ретрай TG на транзиентных (сетевых) ошибках ═════════


@pytest.mark.asyncio
async def test_tg_retry_transient_then_success():
    # ConnectTimeout дважды → третья попытка ок. Ровно кейс с прода.
    sender = AsyncMock(side_effect=[
        (False, "ConnectTimeout: timed out"),
        (False, "ConnectError: "),
        (True, ""),
    ])
    sleep = AsyncMock()
    ok, err = await notifications._send_telegram_with_retry(
        123, "hi", attempts=3, backoff_ms=0, _sender=sender, _sleep=sleep,
    )
    assert ok is True
    assert sender.await_count == 3
    assert sleep.await_count == 2      # спим МЕЖДУ попытками, не после последней


@pytest.mark.asyncio
async def test_tg_retry_all_transient_exhausts():
    sender = AsyncMock(side_effect=[(False, "ConnectTimeout: ")] * 3)
    ok, err = await notifications._send_telegram_with_retry(
        1, "x", attempts=3, backoff_ms=0, _sender=sender, _sleep=AsyncMock(),
    )
    assert ok is False
    assert "ConnectTimeout" in err
    assert sender.await_count == 3


@pytest.mark.asyncio
async def test_tg_retry_fatal_not_retried():
    # blocked — фатальная, долбить бессмысленно: одна попытка и выходим.
    sender = AsyncMock(side_effect=[
        (False, "Forbidden: bot was blocked by the user"),
        (True, ""),   # не должно вызваться
    ])
    sleep = AsyncMock()
    ok, err = await notifications._send_telegram_with_retry(
        1, "x", attempts=3, backoff_ms=0, _sender=sender, _sleep=sleep,
    )
    assert ok is False
    assert sender.await_count == 1
    assert sleep.await_count == 0


@pytest.mark.asyncio
async def test_tg_retry_non_network_not_retried():
    # HTTP 400 / прочий отказ API — не сетевая, ретраить не надо.
    sender = AsyncMock(side_effect=[(False, "HTTP 400"), (True, "")])
    ok, err = await notifications._send_telegram_with_retry(
        1, "x", attempts=3, backoff_ms=0, _sender=sender, _sleep=AsyncMock(),
    )
    assert ok is False
    assert sender.await_count == 1


@pytest.mark.asyncio
async def test_tg_retry_success_first_try():
    sender = AsyncMock(side_effect=[(True, "")])
    ok, err = await notifications._send_telegram_with_retry(
        1, "x", attempts=3, backoff_ms=0, _sender=sender, _sleep=AsyncMock(),
    )
    assert ok is True
    assert sender.await_count == 1


# ═════════ notify_personal: колокольчик + push вместе ═════════


class _FakeAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *a):
        return False


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _FakeAcquire(self._conn)


@pytest.mark.asyncio
async def test_notify_personal_builds_tg_fallback_from_title_body():
    fake_user = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_user", fake_user):
        await notifications.notify_personal(
            5, kind="k", ref_key="r", title="Заголовок", body="Тело",
            inapp=False,
        )
    kw = fake_user.await_args.kwargs
    assert "<b>Заголовок</b>" in kw["tg_text"]
    assert "Тело" in kw["tg_text"]
    assert kw["ref_key"] == "r"
    # user_id/kind идут позиционно
    assert fake_user.await_args.args[0] == 5
    assert fake_user.await_args.args[1] == "k"


@pytest.mark.asyncio
async def test_notify_personal_explicit_tg_text_wins():
    fake_user = AsyncMock(return_value={"status": "ok"})
    with patch.object(notifications, "notify_user", fake_user):
        await notifications.notify_personal(
            5, kind="k", ref_key="r", title="T", tg_text="ЯВНЫЙ", inapp=False,
        )
    assert fake_user.await_args.kwargs["tg_text"] == "ЯВНЫЙ"


@pytest.mark.asyncio
async def test_notify_personal_writes_bell():
    fake_user = AsyncMock(return_value={"status": "ok"})
    create = AsyncMock(return_value=1)
    pool = _FakePool(object())
    with patch.object(notifications, "notify_user", fake_user), \
         patch.object(notifications.db, "get_pool", AsyncMock(return_value=pool)), \
         patch.object(notifications.notifications_store, "create_personal", create):
        await notifications.notify_personal(
            7, kind="devices_paused", ref_key="2026-09-01",
            title="⏸️ Устройства приостановлены", body="B",
        )
    assert create.await_count == 1
    ckw = create.await_args.kwargs
    assert ckw["title"] == "⏸️ Устройства приостановлены"
    assert ckw["dedup_key"] == "⏸️ Устройства приостановлены"   # default = title
    # TTL по умолчанию — колокольчик не висит вечно (уйдёт из ЛК и потом cleanup).
    assert ckw["expires_at"] is not None
    assert ckw["expires_at"] > datetime.now(UTC)
    assert fake_user.await_count == 1


@pytest.mark.asyncio
async def test_notify_personal_explicit_expiry_respected():
    # Явный inapp_expires_at не перетирается дефолтным TTL.
    fake_user = AsyncMock(return_value={"status": "ok"})
    create = AsyncMock(return_value=1)
    exp = datetime.now(UTC) + timedelta(days=99)
    with patch.object(notifications, "notify_user", fake_user), \
         patch.object(notifications.db, "get_pool",
                      AsyncMock(return_value=_FakePool(object()))), \
         patch.object(notifications.notifications_store, "create_personal", create):
        await notifications.notify_personal(
            7, kind="k", ref_key="r", title="T", inapp_expires_at=exp,
        )
    assert create.await_args.kwargs["expires_at"] == exp


@pytest.mark.asyncio
async def test_notify_personal_bell_failure_still_pushes():
    # Колокольчик — best-effort: даже если БД отвалилась, push должен уйти.
    fake_user = AsyncMock(return_value={"status": "ok"})
    with patch.object(notifications, "notify_user", fake_user), \
         patch.object(notifications.db, "get_pool",
                      AsyncMock(side_effect=RuntimeError("db down"))):
        await notifications.notify_personal(7, kind="k", ref_key="r", title="T")
    assert fake_user.await_count == 1


# ═════════ notify_devices_paused (пауза устройств из billing) ═════════


@pytest.mark.asyncio
@pytest.mark.parametrize("n,word", [
    (1, "подписка"), (2, "подписки"), (5, "подписок"),
    (21, "подписка"), (11, "подписок"),
])
async def test_notify_devices_paused_plural(n, word):
    fake = AsyncMock(return_value={"status": "ok"})
    with patch.object(notifications, "notify_personal", fake):
        await notifications.notify_devices_paused(9, n, "2026-09-01")
    kw = fake.await_args.kwargs
    assert kw["kind"] == "devices_paused"
    assert kw["ref_key"] == "2026-09-01"
    assert f"{n} {word}" in kw["tg_text"]
    assert f"{n} {word}" in kw["body"]
    assert "автоматически" in kw["tg_text"]      # ключевой UX: возобновится сам


# ═════════ notify_balance_low теперь роняет и колокольчик (через personal) ═══


@pytest.mark.asyncio
async def test_notify_balance_low_routes_through_personal_with_bell():
    fake = AsyncMock(return_value={"status": "ok"})
    with patch.object(notifications, "notify_personal", fake):
        await notifications.notify_balance_low(
            9, 0, 6.68, 13.32, ref_date="2026-08-31",
        )
    kw = fake.await_args.kwargs
    assert kw["kind"] == "balance_stopped"
    assert kw["title"] == "❌ Подписка остановлена"     # колокольчик
    assert kw["ref_key"] == "2026-08-31"
    assert "6.68₽" in kw["body"]
    assert "Подписка остановлена" in kw["tg_text"]      # push


# ═════════ classify_tg_send_error: единая health-модель доставки ═════════
# Регресс на боевой баг рассылки: 'chat not found' больше НЕ 'fatal' (иначе
# рассылка с неверным chat_id выкашивала живых юзеров в is_inactive).


def test_classify_chat_not_found_is_unreachable_not_blocked():
    # Главный фикс: 'chat not found' → 'unreachable' (НЕ метим is_inactive).
    assert notifications.classify_tg_send_error(
        "Bad Request: chat not found") == "unreachable"


def test_classify_blocked_is_blocked():
    assert notifications.classify_tg_send_error(
        "Forbidden: bot was blocked by the user") == "blocked"
    assert notifications.classify_tg_send_error(
        "Forbidden: user is deactivated") == "blocked"
    assert notifications.classify_tg_send_error(
        "Forbidden: user is deleted") == "blocked"


def test_classify_network_flake():
    # Сетевой флейк прокси (формат "ClassName: msg") → 'network'.
    assert notifications.classify_tg_send_error("ConnectTimeout: timed out") == "network"
    assert notifications.classify_tg_send_error("ProxyError: ") == "network"


def test_classify_other_and_empty():
    assert notifications.classify_tg_send_error("HTTP 500") == "other"
    assert notifications.classify_tg_send_error("") == "other"
    assert notifications.classify_tg_send_error(None) == "other"


@pytest.mark.asyncio
async def test_no_retry_after_ambiguous_post():
    sender=AsyncMock(return_value=(False,"ReadTimeout: ambiguous"))
    ok,_=await notifications._send_telegram_with_retry(123,"test",attempts=3,_sender=sender)
    assert not ok and sender.await_count==1
