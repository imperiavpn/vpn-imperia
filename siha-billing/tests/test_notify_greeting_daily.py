"""Тесты «универсальное приветствие раз в день» (stores/notifications).

Приветствие уходит ОТДЕЛЬНЫМ сообщением один раз в сутки
(`_maybe_send_daily_greeting`, `notify_user(greet=True)`), а не приклеивается к
каждому «уведомлению существующим» (nudge/warn/unused).

Покрываем:
  1. 6 продюсеров НЕ клеят приветствие в tg_text и просят greet=True;
  2. `_maybe_send_daily_greeting` — АТОМАРНЫЙ claim: шлёт один раз в сутки, а
     параллельный второй вызов (гонка asyncio.gather у юзера с ≥2 устройствами)
     видит занятый claim и молчит (раньше был check-then-act → дубль);
  3. сетевой фейл приветствия СНИМАЕТ claim → следующий пуш повторит.

Без БД/TG: notify_user патчится, отправитель инъектируется (_sender), conn
подменяется фейком, моделирующим `INSERT … ON CONFLICT DO NOTHING RETURNING 1`
(claim) и `DELETE` (откат claim'а при неудачной отправке)."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from stores import notifications

pytestmark = pytest.mark.usefixtures("default_bot_messages")


def _fake_config(monkeypatch):
    monkeypatch.setattr(notifications.config, "CABINET_BASE_URL",
                        "https://sihavpn.site")
    monkeypatch.setattr(notifications.config, "REFERRAL_FIRST_TOPUP_BONUS_RUB",
                        50.0)
    monkeypatch.setattr(notifications.config, "REFERRAL_REVSHARE_PERCENT", 3.0)


# ─────────── 1. Продюсеры: без приветствия в tg_text, с greet=True ───────────


@pytest.mark.asyncio
@pytest.mark.parametrize("make_call", [
    lambda: notifications.notify_nudge_has_balance(1, 100.0, 5.0, "k"),
    lambda: notifications.notify_nudge_no_balance(2, "k"),
    lambda: notifications.notify_nudge_stopped(3, 2, 10.0, "k"),
    lambda: notifications.notify_devices_deletion_warning(4, 48, 14, 3, "k"),
    lambda: notifications.notify_user_deletion_warning(5, 24, 30, "k"),
    lambda: notifications.notify_device_unused(6, "AB12", 3.33, 8, "k"),
])
async def test_producer_no_inline_greeting_but_greet_flag(monkeypatch, make_call):
    _fake_config(monkeypatch)
    fake = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_user", fake):
        await make_call()
    kwargs = fake.await_args.kwargs
    # приветствие вынесено из тела уведомления…
    assert "Ассаламу" not in kwargs["tg_text"]
    # …но продюсер просит дневное приветствие отдельным сообщением
    assert kwargs["greet"] is True


# ─────────── 2/3. _maybe_send_daily_greeting: атомарный claim ───────────


class _FakeConn:
    """Минимальный async-conn: notification_log поверх in-memory set.

    Моделирует атомарный claim: `fetchval` = INSERT … ON CONFLICT DO NOTHING
    RETURNING 1 (пусто если ключ уже застолблён), `execute` = DELETE (откат
    claim'а). Параметры новых запросов — (user_id, ref_key); kind='greeting_daily'
    зашит в SQL-литерал."""

    def __init__(self):
        self.claimed: set[tuple] = set()

    async def fetchval(self, sql, user_id, ref_key, *rest):
        key = (int(user_id), "greeting_daily", ref_key)
        if key in self.claimed:
            return None          # ON CONFLICT DO NOTHING → пусто
        self.claimed.add(key)
        return 1                 # claim выигран

    async def execute(self, sql, user_id, ref_key, *rest):
        self.claimed.discard((int(user_id), "greeting_daily", ref_key))
        return "DELETE 1"


@pytest.mark.asyncio
async def test_daily_greeting_sends_once_and_dedups():
    conn = _FakeConn()
    sender = AsyncMock(return_value=(True, ""))
    # три «уведомления» за день у одного юзера
    for _ in range(3):
        await notifications._maybe_send_daily_greeting(
            conn, 42, 555, _sender=sender,
        )
    # приветствие ушло РОВНО один раз (второй/третий claim проиграли)
    assert sender.await_count == 1
    sent_text = sender.await_args_list[0].args[1]
    assert "Ассаламу" in sent_text                       # это реально приветствие
    # claim застолблён ровно один
    assert len(conn.claimed) == 1


@pytest.mark.asyncio
async def test_daily_greeting_concurrent_no_duplicate():
    """Гонка (два устройства одного юзера): даже при параллельном запуске
    claim атомарный — приветствие уходит один раз, не дублируется."""
    import asyncio
    conn = _FakeConn()
    sender = AsyncMock(return_value=(True, ""))
    await asyncio.gather(
        notifications._maybe_send_daily_greeting(conn, 42, 555, _sender=sender),
        notifications._maybe_send_daily_greeting(conn, 42, 555, _sender=sender),
    )
    assert sender.await_count == 1
    assert len(conn.claimed) == 1


@pytest.mark.asyncio
async def test_daily_greeting_network_fail_rolls_back_claim_and_retries():
    conn = _FakeConn()
    sender = AsyncMock(return_value=(False, "ConnectTimeout: proxy blink"))
    await notifications._maybe_send_daily_greeting(conn, 7, 999, _sender=sender)
    # неуспех → claim снят (следующий пуш за день повторит попытку)
    assert conn.claimed == set()
    # повторный вызов снова застолбляет и пытается отправить
    await notifications._maybe_send_daily_greeting(conn, 7, 999, _sender=sender)
    assert sender.await_count == 2
