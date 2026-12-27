"""Platega Disputed-статус (спор по платежу, ноя-2026) + инвариант
идемпотентности начисления. Чистые функции, без БД.

Контекст: Platega с 3 ноября шлёт статус Disputed (открыт спор). На время спора
сумма заморожена; разрешение → обратно Confirmed (в нашу пользу) или Chargebacked
(деньги вернули клиенту). Требование Platega: повторный Confirmed по уже
обработанному заказу НЕ должен приводить к новому начислению.
"""
from __future__ import annotations

from stores.payments import (
    STATUS_CHARGEBACKED,
    STATUS_CONFIRMED,
    STATUS_DISPUTED,
    STATUS_PENDING,
    credits_balance,
    dispute_effect,
    map_provider_status,
)


# ─── Распознавание нового статуса ───
def test_disputed_status_constant():
    assert STATUS_DISPUTED == "disputed"


def test_map_disputed():
    assert map_provider_status("DISPUTED") == STATUS_DISPUTED
    assert map_provider_status("disputed") == STATUS_DISPUTED  # регистронезависимо


def test_map_known_statuses_unchanged():
    assert map_provider_status("CONFIRMED") == STATUS_CONFIRMED
    assert map_provider_status("CHARGEBACKED") == STATUS_CHARGEBACKED
    assert map_provider_status("PENDING") == STATUS_PENDING


def test_map_unknown_defaults_to_pending():
    # Дефолт для неизвестного статуса остаётся PENDING — так реконсайлер
    # (fetch_reconcilable WHERE status='pending') продолжит опрашивать платёж,
    # а не застрянет. Менять дефолт нельзя (регресс реконсайлера).
    assert map_provider_status("SOME_FUTURE_STATUS") == STATUS_PENDING
    assert map_provider_status("") == STATUS_PENDING


# ─── Идемпотентность начисления (credits_balance = боевой гейт credit) ───
def test_credits_only_on_first_pending_to_confirmed():
    assert credits_balance(STATUS_PENDING, STATUS_CONFIRMED) is True


def test_no_recredit_on_repeat_confirmed():
    # Возврат спора в Confirmed по уже confirmed-платежу → НЕ начисляем повторно.
    assert credits_balance(STATUS_CONFIRMED, STATUS_CONFIRMED) is False


def test_disputed_never_credits():
    assert credits_balance(STATUS_PENDING, STATUS_DISPUTED) is False
    assert credits_balance(STATUS_CONFIRMED, STATUS_DISPUTED) is False


def test_other_statuses_never_credit():
    assert credits_balance(STATUS_PENDING, "canceled") is False
    assert credits_balance(STATUS_CHARGEBACKED, STATUS_CONFIRMED) is False
    assert credits_balance("disputed", STATUS_CONFIRMED) is False


# ─── dispute_effect: заморозка/разморозка аккаунта по вебхуку ───
def test_dispute_effect_disputed_always_freezes():
    assert dispute_effect(STATUS_DISPUTED, False, 0) == "freeze"
    # Даже если есть другие споры — freeze (идемпотентно, аккаунт и так замораживаем).
    assert dispute_effect(STATUS_DISPUTED, True, 3) == "freeze"


def test_dispute_effect_confirmed_from_dispute_unfreezes():
    # Был в споре, вернулся в Confirmed, других открытых споров нет → разморозка.
    assert dispute_effect(STATUS_CONFIRMED, True, 0) == "unfreeze"


def test_dispute_effect_confirmed_keeps_frozen_if_other_disputes():
    # Есть ещё открытый спор → НЕ размораживаем.
    assert dispute_effect(STATUS_CONFIRMED, True, 2) == "none"


def test_dispute_effect_normal_confirmed_no_op():
    # Обычное подтверждение (не из спора) заморозку не трогает.
    assert dispute_effect(STATUS_CONFIRMED, False, 0) == "none"


def test_dispute_effect_chargeback_keeps_frozen_for_admin():
    # Чарджбэк оставляет заморозку на решение админа (бан/разморозка).
    assert dispute_effect(STATUS_CHARGEBACKED, True, 0) == "none"
    assert dispute_effect("canceled", True, 0) == "none"
