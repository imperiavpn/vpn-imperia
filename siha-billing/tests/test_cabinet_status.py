"""Тесты трёхстатусного бейджа подписки в ЛК (_compute_sub_status).

Регрессия: раньше бейдж был бинарным (active/stopped) и при
balance < daily_cost до полуночного cron показывал зелёный «Активен»,
хотя баланса уже не хватает на все устройства. Теперь три состояния.
Чистая функция — тестируется без БД.
"""
from __future__ import annotations

from api.web import (
    _account_identity,
    _balance_color,
    _compute_sub_status,
    _days_left_color,
    effective_days_left,
)
from core.utils import (
    DAYS_INFINITE,
    effective_daily_cost,
    forecast_days_left,
    forecast_days_left_ex,
    format_subscription_left,
    subscription_card_numbers,
    subscription_days_left,
)


# ═══ effective_daily_cost: месячные приведены к дню (месяц 200₽ → +6.67/день) ═══
def test_effective_daily_cost_daily_only():
    assert effective_daily_cost(9.99, []) == 9.99
    assert effective_daily_cost(9.99, None) == 9.99


def test_effective_daily_cost_adds_monthly_prorated():
    # подневные 3.33 + месяц 200₽/30 = 3.33 + 6.67 = 10.0
    assert effective_daily_cost(3.33, [200.0]) == round(3.33 + 200 / 30, 2)
    # несколько месячных суммируются
    assert effective_daily_cost(0.0, [200.0, 300.0]) == round((200 + 300) / 30, 2)


def test_effective_daily_cost_free_monthly_ignored():
    # бонус/пробное месячное (цена 0/None) НЕ удорожает день (ничего не списывается)
    assert effective_daily_cost(0.0, [0.0, None, 0]) == 0.0


# ═══ subscription_days_left: ∞ при нулевом списании + активном устройстве ═══
def test_days_left_infinite_when_zero_cost_and_active():
    # screenshot-4: пробное (free) месячное, баланс 300, daily=0, активно →
    # «без ограничений» (DAYS_INFINITE), НЕ «0 дней» красным.
    assert subscription_days_left(300.0, 0.0, prepaid_days=0,
                                  has_active=True) == DAYS_INFINITE


def test_days_left_zero_when_no_active_and_no_cost():
    # Нет активных устройств и нечего списывать → 0 (нет подписки).
    assert subscription_days_left(300.0, 0.0, prepaid_days=0, has_active=False) == 0


def test_days_left_runway_plus_prepaid():
    # eff 10₽/день, баланс 100 → 10 дней баланс-ранвея + 25 prepaid месячных = 35.
    assert subscription_days_left(100.0, 10.0, prepaid_days=25, has_active=True) == 35


def test_days_left_not_enough_balance_still_counts_prepaid():
    # Баланса не хватает даже на день (5<10), но месячное оплачено на 20 дней → 20.
    assert subscription_days_left(5.0, 10.0, prepaid_days=20, has_active=True) == 20


def test_format_subscription_left_infinite():
    assert format_subscription_left(DAYS_INFINITE) == "неопределено"
    assert format_subscription_left(0) == "0 дней"
    assert format_subscription_left(5) == "5 дней"


def test_colors_infinite_not_red():
    # ∞ (ничего не списывается) → баланс белый, остаток зелёный (НЕ красный «0 дней»).
    assert _balance_color(DAYS_INFINITE, False) == "text-white"
    assert _days_left_color(DAYS_INFINITE, False) == "text-green-400"
    # но глобальный стоп перебивает ∞ → красный.
    assert "red" in _days_left_color(DAYS_INFINITE, True)
    assert "red" in _balance_color(DAYS_INFINITE, True)


def test_status_infinite_is_active():
    # daily_cost=0 + ∞ → active (не warning): ничего не списывается.
    assert _compute_sub_status(stopped=False, daily_cost=0.0,
                               days_left=DAYS_INFINITE, any_paused=False) == "active"


# ═════════ effective_days_left: месячное-only не показывает «0 дней» ═════════
# Боевой кейс: баланс 200₽, только месячное устройство → daily_cost=0. Раньше
# days_left=0 → карточка тёмно-красная «0 дней». Теперь берём дни до истечения.

def test_days_left_daily_runway():
    # Подневной: 200 / 10 = 20 дней.
    assert effective_days_left(200.0, 10.0) == 20
    # Баланс меньше дневной стоимости → 0.
    assert effective_days_left(5.0, 10.0) == 0


def test_days_left_monthly_only_uses_expiry():
    # daily_cost=0 (только месячное), подписка оплачена на 25 дней вперёд → 25, НЕ 0.
    assert effective_days_left(200.0, 0.0, monthly_days_left=25) == 25


def test_days_left_no_devices_zero():
    # Нет устройств и нет месячного → 0 (гард daily_cost>0 в бейдже даёт active).
    assert effective_days_left(200.0, 0.0, monthly_days_left=None) == 0
    assert effective_days_left(200.0, 0.0, monthly_days_left=0) == 0


def test_days_left_daily_wins_over_monthly():
    # Если есть подневные (daily_cost>0) — считаем подневный runway, месячное
    # устройство показывает свою дату на карточке устройства отдельно.
    assert effective_days_left(100.0, 10.0, monthly_days_left=30) == 10


# ═════════ forecast_days_left: остаток НАБОРА = последняя отключённая ═════════
def test_forecast_daily_only_matches_floor():
    # Дневные-only: как floor(balance/daily). 100/10 = 10 полных дней.
    assert forecast_days_left(100.0, 10.0, []) == 10
    assert forecast_days_left(5.0, 10.0, []) == 0        # не хватает даже на 1 день
    assert forecast_days_left(0.0, 0.0, []) == 0         # вообще нет подписок


def test_forecast_monthly_only_prepaid_survives_zero_balance():
    # Предоплаченная месячная (29 дней) живёт до истечения ДАЖЕ при нуле на балансе
    # и нехватке на продление → остаток 29 (НЕ 0). Это требуемый инвариант.
    assert forecast_days_left(0.0, 0.0, [(29, 200.0)]) == 29
    # Хватает на продление → симуляция идёт дальше: 29 предоплаты + 31 (оценка месяца,
    # НЕ 30) = 60, потом отвал (денег на 2-е продление нет).
    assert forecast_days_left(200.0, 0.0, [(29, 200.0)]) == 60


def test_forecast_monthly_only_max_of_two():
    # Две месячные (10 и 25 дней), денег на продление нет → остаток = дальняя (25).
    assert forecast_days_left(0.0, 0.0, [(10, 200.0), (25, 450.0)]) == 25


def test_forecast_mixed_last_disable_wins():
    # Смешанный: дневная 3₽/д + месячная (предоплата 29д, 200₽), баланс 0.
    # Дневная умирает в 1-й день (нет денег), но месячная доживает предоплату → 29.
    assert forecast_days_left(0.0, 3.0, [(29, 200.0)]) == 29
    # Баланс покрывает дневную дольше, чем длится месячная → побеждает дневной runway.
    # 90₽ / 3 = 30 дневных дней; месячная предоплачена 10 дней, продлить (200) нечем →
    # умирает на 10-й, но дневная тянет до 30 → остаток 30.
    assert forecast_days_left(90.0, 3.0, [(10, 200.0)]) == 30


def test_forecast_cap_bounds_runaway():
    # Огромный баланс при копеечной ставке → упираемся в cap (UI покажет «∞»).
    assert forecast_days_left(10_000_000.0, 1.0, [], cap=400) == 400


def test_forecast_ignores_free_and_bad_monthly():
    # price<=0 (бесплатная/бонусная) и мусор игнорируются.
    assert forecast_days_left(0.0, 0.0, [(29, 0.0), (10, None), ("x", "y")]) == 0


# ═══ forecast_days_left_ex: approx-флаг (было ли продление месячной) ═══
def test_forecast_ex_daily_only_exact():
    # Дневной-only — точный прогноз (approx=False).
    assert forecast_days_left_ex(100.0, 10.0, []) == (10, False)


def test_forecast_ex_prepaid_only_exact():
    # Месячная в пределах предоплаты, продления не было → точный (approx=False).
    assert forecast_days_left_ex(0.0, 0.0, [(29, 200.0)]) == (29, False)


def test_forecast_ex_renewal_is_approx():
    # Было продление (+31, НЕ календарное) → оценочный прогноз (approx=True).
    assert forecast_days_left_ex(200.0, 0.0, [(29, 200.0)]) == (60, True)


def test_forecast_ex_daily_beyond_monthly_not_approx():
    # Дневной ранвей тянет дольше месячной, НО продления месячной не было
    # (денег на него не хватило) → прогноз остаётся точным (approx=False).
    assert forecast_days_left_ex(90.0, 3.0, [(10, 200.0)]) == (30, False)


# ═══ format_subscription_left: approx-префикс «≈» в дневном диапазоне ═══
def test_format_approx_prefixes_days():
    assert format_subscription_left(41, approx=True) == "≈ 41 день"
    assert format_subscription_left(41, approx=False) == "41 день"
    # ∞ и 0 — без «≈» даже при approx.
    assert format_subscription_left(DAYS_INFINITE, approx=True) == "неопределено"
    assert format_subscription_left(0, approx=True) == "0 дней"


# ═══ subscription_card_numbers: склейка дисплей-цены + прогноза + ∞-правил ═══
def _fr(daily_all=0.0, daily_active=0.0, monthly_prices=None, monthly_pairs=None,
        has_paid=False):
    return {
        "daily_all": daily_all, "daily_active": daily_active,
        "monthly_prices": monthly_prices or [], "monthly_pairs": monthly_pairs or [],
        "has_paid": has_paid,
    }


def test_card_no_paid_but_active_is_infinite():
    # Только бесплатное активное устройство → ∞ (неопределено), не 0.
    eff, days, approx = subscription_card_numbers(
        _fr(has_paid=False), 300.0, has_active=True)
    assert eff == 0.0 and days == DAYS_INFINITE and approx is False


def test_card_no_paid_no_active_is_zero():
    _, days, approx = subscription_card_numbers(
        _fr(has_paid=False), 300.0, has_active=False)
    assert days == 0 and approx is False


def test_card_daily_only_exact():
    # 100₽ / 10₽ подневных = 10 дней, точно (approx=False).
    eff, days, approx = subscription_card_numbers(
        _fr(daily_all=10.0, daily_active=10.0, has_paid=True), 100.0, has_active=True)
    assert eff == 10.0 and days == 10 and approx is False


def test_card_monthly_renewal_is_approx():
    # Месячная 200₽, предоплата 29д, баланса на 1 продление → 60д, approx=True.
    # eff = 200/30 = 6.67 (дисплей «Ежедневная стоимость», месяц приведён к дню).
    eff, days, approx = subscription_card_numbers(
        _fr(monthly_prices=[200.0], monthly_pairs=[(29, 200.0)], has_paid=True),
        200.0, has_active=True)
    assert eff == round(200 / 30, 2) and days == 60 and approx is True


def test_card_cap_is_infinite_not_approx():
    # Богатый дневной набор упёрся в потолок → ∞ (не «≈ 10 лет»), approx=False.
    _, days, approx = subscription_card_numbers(
        _fr(daily_all=1.0, daily_active=1.0, has_paid=True), 10_000_000.0,
        has_active=True)
    assert days == DAYS_INFINITE and approx is False


def _status(stopped=False, daily_cost=9.99, days_left=5, any_paused=False,
            has_active_monthly=False):
    return _compute_sub_status(
        stopped=stopped, daily_cost=daily_cost,
        days_left=days_left, any_paused=any_paused,
        has_active_monthly=has_active_monthly,
    )


# ═════════ stopped (красный) ═════════


def test_stopped_flag_wins():
    # subscription_stopped=TRUE → всегда stopped, независимо от баланса.
    assert _status(stopped=True, days_left=100) == "stopped"


# ═════════ Phase 5: живое месячное устройство при stopped ═════════


def test_stopped_but_active_monthly_is_warning():
    # Подневной биллинг остановил подписку, но месячное (обход) устройство
    # активно → кабинет НЕ красный «Остановлен», а жёлтый «Пополните баланс».
    assert _status(stopped=True, has_active_monthly=True) == "warning"


def test_stopped_without_monthly_stays_stopped():
    assert _status(stopped=True, has_active_monthly=False) == "stopped"


# ═════════ warning (жёлтый) ═════════


def test_warning_when_balance_tight_days_left_1():
    # 3 устр. по 3.33 (daily 9.99), баланс 10 → days_left=1 → warning.
    assert _status(daily_cost=9.99, days_left=1) == "warning"


def test_warning_when_balance_tight_days_left_0():
    # 4 устр. по 3.33 (daily 13.32), баланс 10 → days_left=0 → warning.
    assert _status(daily_cost=13.32, days_left=0) == "warning"


def test_warning_when_any_device_paused():
    # partial billing: часть устройств на паузе — warning даже если
    # оставшихся баланс покрывает надолго.
    assert _status(daily_cost=9.99, days_left=30, any_paused=True) == "warning"


# ═════════ active (зелёный) ═════════


def test_active_when_comfortable_balance():
    # Запас на неделю — зелёный.
    assert _status(daily_cost=9.99, days_left=10) == "active"


def test_active_days_left_2_not_warning():
    # days_left=2 (не <=1) и ничего не на паузе → active.
    assert _status(daily_cost=9.99, days_left=2) == "active"


# ═════════ Гард: юзер без устройств ═════════


def test_no_devices_is_active_not_warning():
    # daily_cost=0 (нет устройств) → days_left=0, но НЕ warning: гард
    # daily_cost>0. Иначе новичок без устройств видел бы жёлтый бейдж.
    assert _status(daily_cost=0.0, days_left=0) == "active"


def test_no_devices_but_stopped_is_stopped():
    # Флаг stopped перебивает гард (хотя на практике не бывает без устройств).
    assert _status(stopped=True, daily_cost=0.0, days_left=0) == "stopped"


# ═════════ Идентификатор аккаунта в ЛК (_account_identity) ═════════


def test_identity_prefers_tg_id():
    # есть и TG, и почта → показываем TG ID.
    assert _account_identity(123456, "a@b.com") == ("Telegram ID", "123456")


def test_identity_email_when_no_tg():
    assert _account_identity(None, "a@b.com") == ("Почта", "a@b.com")


def test_identity_none_when_neither():
    assert _account_identity(None, None) is None
    assert _account_identity(None, "") is None
    assert _account_identity(0, "") is None
