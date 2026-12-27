"""Ленивая активация подписки — чистые решения (без БД).

Тестируемый путь = боевой: `activation_amount` должна совпадать с превью
`device_service.add_quote` (charge_now), иначе юзер увидит одну сумму, а спишется
другая. Плюс гейты is_pending / can_activate и текст истории.
"""
from datetime import datetime

from stores import activation
from stores import device_service


_NOW = datetime(2026, 10, 11, 12, 0, 0)   # 12:00 → ровно 12 полных часов до полуночи


# ─────────── is_pending ───────────
def test_is_pending():
    assert activation.is_pending({"activated_at": None}) is True
    assert activation.is_pending({"activated_at": _NOW}) is False
    assert activation.is_pending({}) is True            # нет ключа → pending


# ─────────── can_activate ───────────
def test_can_activate():
    assert activation.can_activate(10.0, 0.0) is True   # free/бонус — всегда
    assert activation.can_activate(0.0, 0.0) is True
    assert activation.can_activate(5.0, 5.0) is True    # ровно хватает
    assert activation.can_activate(4.99, 5.0) is False
    assert activation.can_activate(5.0, 5.005) is True  # копеечный eps-допуск


# ─────────── is_free_activation (платный месячный ≠ free!) ───────────
def test_is_free_activation():
    # Бонус/подарок/триал — всегда бесплатно.
    assert activation.is_free_activation(
        is_bonus=True, has_expiry=True, is_monthly=True) is True
    assert activation.is_free_activation(
        is_bonus=True, has_expiry=False, is_monthly=False) is True
    # Подневный с expires (free-клок от создания) — бесплатно.
    assert activation.is_free_activation(
        is_bonus=False, has_expiry=True, is_monthly=False) is True
    # ⚠️ ПЛАТНЫЙ МЕСЯЧНЫЙ с expires (в т.ч. Часть-3-сброс в pending) — НЕ бесплатно.
    assert activation.is_free_activation(
        is_bonus=False, has_expiry=True, is_monthly=True) is False
    # Платный подневной без expires — не бесплатно.
    assert activation.is_free_activation(
        is_bonus=False, has_expiry=False, is_monthly=False) is False


# ─────────── sub_wake_action (пробуждение подписки по /sub) ───────────
def test_sub_wake_action_pending_activates():
    # pending (activated_at IS NULL) → всегда 'activate', прочие флаги не важны.
    for ip in (True, False):
        for st in (True, False):
            for ar in (True, False):
                assert activation.sub_wake_action(
                    activated_at=None, is_paused=ip, stopped=st,
                    auto_renew=ar) == "activate"


def test_sub_wake_action_active_is_none():
    # Активирована, не на паузе и не остановлена → обычный путь /sub ('none').
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=False, stopped=False,
        auto_renew=True) == "none"
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=False, stopped=False,
        auto_renew=False) == "none"


def test_sub_wake_action_paused_with_autorenew_resumes():
    # Пауза/стоп + ✓автопродление → возобновляем по /sub ('resume').
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=True, stopped=False,
        auto_renew=True) == "resume"
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=False, stopped=True,
        auto_renew=True) == "resume"
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=True, stopped=True,
        auto_renew=True) == "resume"


def test_sub_wake_action_paused_without_autorenew_is_none():
    # ✗автопродление: юзер выключил сам → возврат только кнопкой, НЕ по /sub ('none').
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=True, stopped=False,
        auto_renew=False) == "none"
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=False, stopped=True,
        auto_renew=False) == "none"


def test_sub_wake_action_reactivated_must_set_activated_at():
    """Регресс double-charge (окт-2026). Ручное «Включение подписки»/«Возобновить»
    (`device_service._reactivate_paused_device_prorata`/`_monthly`) СПИСЫВАЕТ pro-rata/
    месяц и снимает паузу. Инвариант: оно ОБЯЗАНО проставить `activated_at`, иначе /sub
    увидит подписку как pending и спишет ВТОРОЙ раз.

    Ловушка: pending (activated_at IS NULL) → 'activate' ВСЕГДА, даже со снятой паузой —
    т.е. если реактивация оставит activated_at=NULL, следующий /sub активирует повторно.
    После фикса реактивация ставит activated_at → /sub видит 'none' (не списывает)."""
    # БАГ до фикса: списали и сняли паузу, но activated_at остался NULL → /sub спишет снова
    assert activation.sub_wake_action(
        activated_at=None, is_paused=False, stopped=False, auto_renew=True) == "activate"
    # ПОСЛЕ фикса: activated_at проставлен → обычный путь, повторного списания нет
    assert activation.sub_wake_action(
        activated_at=_NOW, is_paused=False, stopped=False, auto_renew=True) == "none"


# ─────────── activation_amount == add_quote.charge_now ───────────
def test_activation_amount_daily_matches_add_quote():
    plan = {"name": "Лайт", "price_per_day": 2.0, "billing_period": "day"}
    q = device_service.add_quote(plan, 1, _NOW, prorate_enabled=True,
                                 prorate_step=0.10)
    amt = activation.activation_amount(
        is_monthly=False, price_per_day=2.0, user_count=1, now=_NOW,
        prorate_enabled=True, prorate_step=0.10, grid=None)
    assert amt == q["charge_now"]
    assert amt == 1.0                                   # 2₽/день × 12ч/24


def test_activation_amount_daily_no_prorate_is_full_day():
    amt = activation.activation_amount(
        is_monthly=False, price_per_day=2.0, user_count=1, now=_NOW,
        prorate_enabled=False, prorate_step=0.10, grid=None)
    assert amt == 2.0


def test_activation_amount_monthly_matches_add_quote():
    grid = {1: 200, 2: 350}
    plan = {"name": "БС", "billing_period": "month", "price_tiers": grid}
    q = device_service.add_quote(plan, 2, _NOW, prorate_enabled=True,
                                 prorate_step=0.10, grid=grid)
    amt = activation.activation_amount(
        is_monthly=True, price_per_day=0.0, user_count=2, now=_NOW,
        prorate_enabled=True, prorate_step=0.10, grid=grid)
    assert amt == q["charge_now"] == 350.0


# ─────────── activation_tx (история) ───────────
def test_activation_tx_daily():
    title, desc = activation.activation_tx(
        "A1B2", "Телефон", "Лайт", 1.8, is_monthly=False, hours=21, is_free=False)
    assert title == "Активирована подписка A1B2"
    assert "1.80₽" in desc and "остаток дня 21 ч" in desc and "Лайт" in desc


def test_activation_tx_free():
    title, desc = activation.activation_tx(
        "A1B2", "Телефон", "Промо", 0.0, is_monthly=False, hours=None, is_free=True)
    assert "бесплатно" in desc


def test_activation_tx_monthly():
    _, desc = activation.activation_tx(
        "A1B2", "ТВ", "СВОБОДА", 350.0, is_monthly=True, hours=None, is_free=False)
    assert "350.00₽/мес" in desc


# ── БАЗОВЫЙ тир сетки (дек-2026): сетка ПРЕМИУМ начинается с 2 мест ─────────
# Превью (add_quote) и фактическое списание (activation_amount) обязаны брать
# БАЗОВЫЙ тир, когда тир не задан/ниже базы — иначе «Тариф недоступен».
_GRID_BASE2 = {"2": 200, "3": 290, "4": 370, "5": 440, "6": 500}


def test_add_quote_monthly_lifts_to_base_tier():
    plan = {"name": "ПРЕМИУМ", "billing_period": "month"}
    q = device_service.add_quote(plan, None, _NOW, prorate_enabled=True,
                                 prorate_step=0.10, grid=_GRID_BASE2)
    assert q["user_count"] == 2 and q["charge_now"] == 200.0


def test_activation_amount_monthly_matches_add_quote_on_base2():
    plan = {"name": "ПРЕМИУМ", "billing_period": "month"}
    q = device_service.add_quote(plan, 1, _NOW, prorate_enabled=True,
                                 prorate_step=0.10, grid=_GRID_BASE2)
    amt = activation.activation_amount(
        is_monthly=True, price_per_day=0, user_count=1, now=_NOW,
        prorate_enabled=True, prorate_step=0.10, grid=_GRID_BASE2)
    assert q["charge_now"] == amt == 200.0


def test_add_quote_monthly_above_max_tier_still_unavailable():
    plan = {"name": "ПРЕМИУМ", "billing_period": "month"}
    q = device_service.add_quote(plan, 9, _NOW, prorate_enabled=True,
                                 prorate_step=0.10, grid=_GRID_BASE2)
    assert q["charge_now"] is None          # 9 мест не продаётся — честная ошибка
