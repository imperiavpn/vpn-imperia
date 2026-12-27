"""Тесты классификатора чарджбэка (stores/chargeback.is_fraud). Без БД.

Политика: после отзыва платежа списываем сумму с баланса; если итог
(main+bonus) уходит ниже -порога — деньги были потрачены → фрод (бан +
блэклист hwid). Иначе — просто минус на балансе, без санкций.
"""
from __future__ import annotations

from stores.chargeback import is_fraud

T = 20  # CHARGEBACK_FRAUD_THRESHOLD_RUB по умолчанию


def test_money_spent_is_fraud():
    # Пополнил 1000, потратил → после клоубэка баланс -980 < -20 → фрод.
    assert is_fraud(-980.0, T) is True


def test_untouched_balance_not_fraud():
    # Пополнил 1000 и не тратил → после клоубэка ~0 → не фрод.
    assert is_fraud(0.0, T) is False


def test_within_threshold_not_fraud():
    # Потратил чуть-чуть — баланс -15, в пределах -20 → не фрод.
    assert is_fraud(-15.0, T) is False


def test_exactly_at_threshold_not_fraud():
    # Ровно -20 — не строго ниже → не фрод (граница включительно benign).
    assert is_fraud(-20.0, T) is False


def test_just_below_threshold_is_fraud():
    assert is_fraud(-20.01, T) is True


def test_positive_balance_not_fraud():
    assert is_fraud(500.0, T) is False


def test_threshold_sign_normalized():
    # Порог берём по модулю — передача положительного/отрицательного эквивалентна.
    assert is_fraud(-25.0, 20) is True
    assert is_fraud(-25.0, -20) is True
