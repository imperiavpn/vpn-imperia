"""Уведомление клиенту о возврате (notify_refund).

Боевой кейс: клиент пополнил 48₽ (пришёл «Платёж получен»), почти сразу сделан
возврат (банк / ручной refund в ЛК Platega — оба приходят как CHARGEBACKED) —
и клиенту НЕ приходило ничего. Теперь webhook на чарджбэк шлёт парное
уведомление о возврате. Здесь проверяем текст/дедуп самого notify_refund
(чистый: notify_user мокаем, без БД/сети).
"""
from __future__ import annotations

import pytest

from stores import notifications


def _capture(monkeypatch) -> dict:
    cap: dict = {}

    async def fake_notify_user(user_id, kind, **kwargs):
        cap.update(kwargs)
        cap["user_id"] = user_id
        cap["kind"] = kind
        return {"ok": True}

    monkeypatch.setattr(notifications, "notify_user", fake_notify_user)
    return cap


@pytest.mark.asyncio
async def test_refund_message_shows_amount_and_new_balance(monkeypatch):
    """Кейс чарджбэка из webhook: возврат=списание=сумма платежа, баланс после."""
    cap = _capture(monkeypatch)
    await notifications.notify_refund(
        123, refund_amount=48.0, deduct_amount=48.0,
        new_balance=0.0, ref_key="chargeback-tx1",
    )
    tg = cap["tg_text"]
    assert "Возврат средств" in tg
    assert "48.00₽" in tg                       # и на карту, и с баланса ЛК
    assert "Возвращено на карту/счёт" in tg
    assert "Списано с баланса ЛК" in tg
    assert "0.00₽" in tg                         # новый баланс ЛК
    assert cap["kind"] == "refund"
    assert cap["user_id"] == 123
    assert cap["category"] == "transactional"


@pytest.mark.asyncio
async def test_refund_ref_key_dedups_per_tx(monkeypatch):
    """ref_key = chargeback-<tx> → повторный webhook того же платежа не задвоит
    (дедуп в notify_user по ref_key)."""
    cap = _capture(monkeypatch)
    await notifications.notify_refund(
        7, refund_amount=100.0, deduct_amount=100.0,
        new_balance=-30.0, ref_key="chargeback-abc",
    )
    assert cap["ref_key"] == "chargeback-abc"
    # Отрицательный баланс (деньги успели потратить) показываем как есть — факт.
    assert "-30.00₽" in cap["tg_text"]


@pytest.mark.asyncio
async def test_refund_default_ref_key_when_omitted(monkeypatch):
    """Без ref_key — фолбэк refund-<user_id> (ручной возврат из нашей админки)."""
    cap = _capture(monkeypatch)
    await notifications.notify_refund(55, refund_amount=200.0, deduct_amount=0.0,
                                     new_balance=200.0)
    assert cap["ref_key"] == "refund-55"
    # deduct=0 → строку про списание с баланса не показываем.
    assert "Списано с баланса ЛК" not in cap["tg_text"]
