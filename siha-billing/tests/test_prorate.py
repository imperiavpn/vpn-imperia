"""Тесты pro-rata (посуточное списание за остаток дня) — чистые функции
stores/prorate.py, без БД. Значения сверены с примерами пользователя."""
from __future__ import annotations

from datetime import datetime

import pytest

from stores import prorate


# ─────────── full_hours_until_midnight (только ПОЛНЫЕ часы) ───────────


@pytest.mark.parametrize("h,m,expected", [
    (0, 0, 24),     # ровно полночь → весь день впереди
    (12, 0, 12),    # ровно 12:00 → 12 полных часов
    (12, 1, 11),    # 12:01 → 11 полных (не 12) — правило юзера
    (23, 30, 0),    # < часа до полуночи → 0
    (23, 59, 0),
    (1, 0, 23),
    (18, 45, 5),    # 5ч15м → 5 полных
])
def test_full_hours_until_midnight(h, m, expected):
    assert prorate.full_hours_until_midnight(datetime(2026, 9, 2, h, m)) == expected


# ─────────── floor_to_step — округление ВНИЗ до 0.10 (примеры юзера) ───────────


@pytest.mark.parametrize("amount,expected", [
    (2.19, 2.10),
    (2.29, 2.20),
    (2.09, 2.00),
    (2.20, 2.20),   # ровно на шаге — не срезаем ниже
    (3.00, 3.00),
    (0.05, 0.00),
    (0.0, 0.0),
    (-1.0, 0.0),
])
def test_floor_to_step(amount, expected):
    assert prorate.floor_to_step(amount, 0.10) == pytest.approx(expected)


# ─────────── prorate_amount ───────────


def test_prorate_amount_examples():
    # 6₽/день в 12:00 (12 ч) → 3.00
    assert prorate.prorate_amount(6.0, datetime(2026, 9, 2, 12, 0)) == pytest.approx(3.0)
    # 6₽/день в 12:01 (11 ч) → 6×11/24 = 2.75 → вниз до 2.70
    assert prorate.prorate_amount(6.0, datetime(2026, 9, 2, 12, 1)) == pytest.approx(2.70)
    # апгрейд-разница 4→6 (=2) в 12:00 → 2×12/24 = 1.00
    assert prorate.prorate_amount(2.0, datetime(2026, 9, 2, 12, 0)) == pytest.approx(1.0)
    # апгрейд-разница 2 за 11 ч → 2×11/24 = 0.9166 → вниз до 0.90 («1₽ или 0.9₽»)
    assert prorate.prorate_amount(2.0, datetime(2026, 9, 2, 12, 1)) == pytest.approx(0.90)
    # у полуночи (0 ч) → 0
    assert prorate.prorate_amount(6.0, datetime(2026, 9, 2, 23, 30)) == pytest.approx(0.0)


# ─────────── is_downgrade (тариф только на старший) ───────────


@pytest.mark.parametrize("old,new,expected", [
    (4.0, 6.0, False),   # апгрейд (дороже) — разрешён
    (6.0, 4.0, True),    # даунгрейд (дешевле) — запрещён
    (5.0, 5.0, False),   # равная цена — НЕ даунгрейд
    (3.33, 3.34, False),
    (3.34, 3.33, True),
])
def test_is_downgrade(old, new, expected):
    assert prorate.is_downgrade(old, new) is expected


# ─────────── add_quote (превью списания в модалке подтверждения) ───────────
# Зеркалит ветку `required` в device_service.add_device: месячный — цена по сетке,
# подневный — pro-rata за остаток суток. Тест=бой (тот же prorate/bypass, что и списание).
from stores import device_service  # noqa: E402


def test_add_quote_daily_prorate():
    plan = {"name": "Стандарт", "billing_period": "day", "price_per_day": 6.0}
    q = device_service.add_quote(plan, None, datetime(2026, 9, 2, 12, 0),
                                 prorate_enabled=True, prorate_step=0.10)
    assert q["period"] == "day" and q["plan_name"] == "Стандарт"
    assert q["daily_cost"] == pytest.approx(6.0)
    assert q["charge_now"] == pytest.approx(3.0)   # 6×12/24
    assert q["user_count"] == 1


def test_add_quote_daily_prorate_off_full_day():
    plan = {"name": "Лайт", "billing_period": "day", "price_per_day": 2.0}
    q = device_service.add_quote(plan, None, datetime(2026, 9, 2, 12, 0),
                                 prorate_enabled=False, prorate_step=0.10)
    assert q["charge_now"] == pytest.approx(2.0)    # полный день, без pro-rata


def test_add_quote_daily_near_midnight_zero():
    plan = {"name": "Лайт", "billing_period": "day", "price_per_day": 6.0}
    q = device_service.add_quote(plan, None, datetime(2026, 9, 2, 23, 30),
                                 prorate_enabled=True, prorate_step=0.10)
    assert q["charge_now"] == pytest.approx(0.0)    # < часа до полуночи


def test_add_quote_monthly_tier_price():
    plan = {"name": "СВОБОДА", "billing_period": "month", "price_per_day": 0.0}
    grid = {1: 200, 2: 350, 3: 500}
    q = device_service.add_quote(plan, 2, datetime(2026, 9, 2, 12, 0),
                                 prorate_enabled=True, prorate_step=0.10, grid=grid)
    assert q["period"] == "month" and q["daily_cost"] is None
    assert q["user_count"] == 2
    assert q["charge_now"] == pytest.approx(350.0)   # сетка[2], НЕ pro-rata


def test_add_quote_monthly_tier_missing_none():
    plan = {"name": "СВОБОДА", "billing_period": "month"}
    q = device_service.add_quote(plan, 9, datetime(2026, 9, 2, 12, 0),
                                 prorate_enabled=True, prorate_step=0.10, grid={1: 200})
    assert q["charge_now"] is None                   # тир 9 нет в сетке → недоступно
