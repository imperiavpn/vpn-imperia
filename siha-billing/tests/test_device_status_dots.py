"""Тесты индикаторов статуса устройств бота (device_service, чистая логика).

Регрессии (сен-2026):
  • глобальный стоп (users.subscription_stopped) не красил устройства в списке
    бота — они НЕ is_paused, показывались зелёными (device_display_status);
  • ручная пауза (auto_renew=FALSE) зажигала 🟡 в главном меню — осознанное
    действие юзера, тревогой быть не должно (menu_status_dot).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from stores.device_service import (
    device_display_status,
    device_list_button_style,
    device_price_label,
    device_status_dot,
    menu_status_dot,
    monthly_sub_left_label,
    show_resume_button,
)


# ═════════ show_resume_button: кнопка «Возобновить» УБРАНА (окт-2026) ═════════
# При ленивой активации возобновление — по /sub (resume_device_on_sub) или тумблером
# автопродления; отдельная кнопка «Возобновить» убрана (была лишней + double-charge-
# вектор). Единый гейт для бота и ЛК → всегда False.

def test_resume_btn_always_hidden():
    for ip in (True, False):
        for ar in (True, False):
            for bp in ("day", "month", None):
                assert show_resume_button(ip, ar, bp) is False


# ─────────── device_display_status ───────────
def test_active():
    assert device_display_status(False, False, True) == "active"


def test_global_stop_wins_over_everything():
    # subscription_stopped=TRUE → 'stopped', даже если устройство не is_paused.
    assert device_display_status(True, False, True) == "stopped"
    assert device_display_status(True, True, False) == "stopped"


def test_partial_billing_pause_is_funds():
    # is_paused при auto_renew=TRUE → нехватка средств (тревога).
    assert device_display_status(False, True, True) == "paused_funds"


def test_manual_pause_is_manual():
    # is_paused при auto_renew=FALSE → осознанная ручная пауза.
    assert device_display_status(False, True, False) == "paused_manual"


# ─────────── device_status_dot (префикс в списке) ───────────
def test_dots_mapping():
    assert device_status_dot("active") == "🟢"
    assert device_status_dot("paused_funds") == "🔴"
    assert device_status_dot("stopped") == "🔴"
    assert device_status_dot("paused_manual") == "⏸"


def test_global_stop_device_not_green():
    # Ключевая регрессия C: при глобальном стопе точка НЕ зелёная.
    st = device_display_status(True, False, True)
    assert device_status_dot(st) == "🔴"


# ─────────── device_list_button_style (цвет кнопки вместо кружочка) ───────────
def test_button_style_mapping():
    assert device_list_button_style("active") == "success"       # зелёная
    assert device_list_button_style("paused_funds") == "danger"  # красная (не активно)
    assert device_list_button_style("stopped") == "danger"       # красная (глоб. стоп)
    assert device_list_button_style("paused_manual") is None     # нейтрально (+⏸ в тексте)
    assert device_list_button_style("unknown") is None


def test_button_style_global_stop_red():
    st = device_display_status(True, False, True)
    assert device_list_button_style(st) == "danger"


# ─────────── device_price_label (цена подписки в кнопке списка бота) ───────────
def test_price_label_daily():
    assert device_price_label({"billing_period": "day", "plan_price": 3.33}) == "3.33₽/сутки"
    assert device_price_label({"billing_period": "day", "plan_price": 2.0}) == "2.00₽/сутки"


def test_price_label_monthly_tier():
    d = {"billing_period": "month", "user_count": 1, "price_tiers": {1: 200, 2: 350}}
    assert device_price_label(d) == "200₽/мес"
    d["user_count"] = 2
    assert device_price_label(d) == "350₽/мес"


def test_price_label_monthly_no_plan_grid():
    # Окт-2026: цена ТОЛЬКО из сетки тарифа. Нет своей сетки → глобальная (2-й арг)
    # игнорируется → «месячный» (а не цена из дефолта).
    d = {"billing_period": "month", "user_count": 1, "price_tiers": None}
    assert device_price_label(d, {1: 250}) == "месячный"


def test_price_label_monthly_tier_missing():
    d = {"billing_period": "month", "user_count": 9, "price_tiers": {1: 200}}
    assert device_price_label(d) == "месячный"


def test_price_label_bonus_is_free():
    d = {"billing_period": "day", "plan_price": 3.33, "is_bonus": True}
    assert device_price_label(d) == "🎁 бонус"


def test_price_label_bypass_flag_is_monthly():
    d = {"is_bypass": True, "user_count": 1, "price_tiers": {1: 200}}
    assert device_price_label(d) == "200₽/мес"


# ─────────── menu_status_dot (общий индикатор главного меню) ───────────
def test_menu_all_active_green():
    assert menu_status_dot(False, ["active", "active"]) == "🟢"


def test_menu_no_devices_green():
    assert menu_status_dot(False, []) == "🟢"


def test_menu_global_stop_red():
    # Глобальный стоп → 🔴 независимо от статусов устройств.
    assert menu_status_dot(True, ["active"]) == "🔴"
    assert menu_status_dot(True, []) == "🔴"


def test_menu_manual_pause_not_yellow():
    # Регрессия B: только ручные паузы → НЕ 🟡, всё «спокойно» (🟢).
    # (paused_manual в список статусов для меню вообще не попадает — но даже
    # если попадёт, funds=0 → зелёный.)
    assert menu_status_dot(False, ["active", "paused_manual"]) == "🟢"
    assert menu_status_dot(False, ["paused_manual"]) == "🟢"


def test_menu_partial_pause_yellow():
    # Часть на паузе от нехватки + часть активна → 🟡.
    assert menu_status_dot(False, ["active", "paused_funds"]) == "🟡"


def test_menu_all_funds_paused_red():
    # Ничего активного, всё на паузе от нехватки → 🔴.
    assert menu_status_dot(False, ["paused_funds", "paused_funds"]) == "🔴"


# ═══ monthly_sub_left_label: остаток ПЕР-ПОДПИСКИ месячной (дни до истечения) ═══
_MSL_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _msl_dev(billing_period="month", is_paused=False, is_bonus=False,
             expires_days=10, naive=False):
    exp = None
    if expires_days is not None:
        exp = _MSL_NOW + timedelta(days=expires_days)
        if naive:
            exp = exp.replace(tzinfo=None)
    return {"billing_period": billing_period, "is_paused": is_paused,
            "is_bonus": is_bonus, "expires_at": exp}


def test_monthly_left_active():
    assert monthly_sub_left_label(_msl_dev(expires_days=10), _MSL_NOW) == "10 дней"


def test_monthly_left_naive_expiry_ok():
    # Наивная expires_at нормализуется в UTC (не падает на сравнении tz).
    assert monthly_sub_left_label(_msl_dev(expires_days=5, naive=True), _MSL_NOW) == "5 дней"


def test_monthly_left_daily_is_none():
    assert monthly_sub_left_label(_msl_dev(billing_period="day"), _MSL_NOW) is None


def test_monthly_left_bonus_paused_noexpiry_none():
    assert monthly_sub_left_label(_msl_dev(is_bonus=True), _MSL_NOW) is None
    assert monthly_sub_left_label(_msl_dev(is_paused=True), _MSL_NOW) is None
    assert monthly_sub_left_label(_msl_dev(expires_days=None), _MSL_NOW) is None


def test_monthly_left_expired_is_zero():
    # expires_at в прошлом → «0 дней» (не отрицательное).
    assert monthly_sub_left_label(_msl_dev(expires_days=-3), _MSL_NOW) == "0 дней"
