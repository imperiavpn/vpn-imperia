"""Тест подтверждения/решения удаления подписки (device_service).

Отложенное удаление (окт-2026): у АКТИВНОЙ оплаченной подписки «Удалить» НЕ удаляет
сразу (клиент теряет оплаченный период), а помечает на удаление в конце периода.
Пауза/pending (не активирована) → удаляем сразу (терять нечего). Текст для месячной —
«до конца месяца», для подневной — «до конца суток».
"""
from __future__ import annotations

from stores.device_service import delete_confirm_prompt, delete_decision


# ─────────── delete_decision: immediate vs deferred ───────────
def test_decision_paused_immediate():
    assert delete_decision(is_paused=True, activated=True) == "immediate"


def test_decision_pending_immediate():
    # Не активирована (pending, оплата не прошла) → удаляем сразу.
    assert delete_decision(is_paused=False, activated=False) == "immediate"


def test_decision_active_paid_deferred():
    assert delete_decision(is_paused=False, activated=True) == "deferred"


# ─────────── delete_confirm_prompt: текст + offer + deferred ───────────
def test_paused_is_short_question():
    # На паузе деньги не списываются — короткий вопрос, удаление немедленное.
    text, offer, deferred = delete_confirm_prompt(is_paused=True, auto_renew=True)
    assert text == "Вы действительно хотите удалить эту подписку?"
    assert offer is False and deferred is False


def test_pending_not_activated_is_short_question():
    # Не активирована → удаляем сразу, без «оплачено».
    text, offer, deferred = delete_confirm_prompt(
        is_paused=False, auto_renew=True, activated=False)
    assert text == "Вы действительно хотите удалить эту подписку?"
    assert offer is False and deferred is False


def test_active_daily_autorenew_on_offers_disable_deferred():
    text, offer, deferred = delete_confirm_prompt(
        is_paused=False, auto_renew=True, billing_period="day", activated=True)
    assert "до конца суток" in text
    assert "будет удалена автоматически" in text
    assert "автопродление" in text.lower()
    assert offer is True and deferred is True


def test_active_monthly_says_month():
    # Месячная → «до конца месяца» (не суток) — требование правки #1.
    text, offer, deferred = delete_confirm_prompt(
        is_paused=False, auto_renew=True, billing_period="month", activated=True)
    assert "до конца месяца" in text
    assert "до конца суток" not in text
    assert offer is True and deferred is True


def test_active_autorenew_off_no_offer_still_deferred():
    text, offer, deferred = delete_confirm_prompt(
        is_paused=False, auto_renew=False, billing_period="day", activated=True)
    assert "до конца суток" in text
    assert "будет удалена автоматически" in text
    assert offer is False       # автопродление уже выключено — вторую кнопку не даём
    assert deferred is True     # но удаление всё равно отложенное
