from __future__ import annotations

from core import config
from stores import payments


def test_topup_needed_rounds_up_gap():
    # нужно 16.65, есть 0.02 → gap 16.63 → ceil 17 (если это ≥ минимума)
    n = payments.topup_needed(16.65, 0.02)
    assert n == max(int(config.MIN_TOPUP_AMOUNT), 17)


def test_topup_needed_floor_is_min_topup():
    # маленький gap → не меньше минимума пополнения
    assert payments.topup_needed(1.0, 0.0) == int(config.MIN_TOPUP_AMOUNT)
    # уже хватает (gap ≤ 0) → всё равно минимум (кнопка всегда валидна)
    assert payments.topup_needed(5.0, 100.0) == int(config.MIN_TOPUP_AMOUNT)


def test_topup_needed_large_gap():
    # большой gap явно больше минимума
    assert payments.topup_needed(1000.0, 0.0) == 1000
    assert payments.topup_needed(1000.5, 0.0) == 1001
