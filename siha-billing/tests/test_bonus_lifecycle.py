"""Тесты чистой логики жизненного цикла бонус-устройства (stores/bonus_lifecycle.py).

Фокус — `bonus_convert_note`: тексты истории при конверсии истёкшего бонуса в
тариф-приёмник. Требование прода: «переход тарифа» и пауза видны в ЛК ДАЖЕ без
денежного списания (`workers/bonus_lifecycle._apply_conversion`,
`stores/billing.convert_expired_bonus_devices` пишут ровно эти тексты).
"""
from __future__ import annotations

from decimal import Decimal

from stores import bonus_lifecycle


# ═════════ bonus_convert_note: переход тарифа виден и без денег ═════════

def test_convert_note_pause_underfunded_mentions_transition_and_topup():
    # Не хватило денег (auto_renew=True) → переход + пауза + призыв пополнить.
    title, desc = bonus_lifecycle.bonus_convert_note(
        "pause", "0534", "СВОБОДА", auto_renew=True)
    assert title == "Окончание бонуса — подписка приостановлена"
    assert "0534" in desc
    assert "переход на тариф СВОБОДА" in desc
    assert "Недостаточно средств" in desc
    assert "Пополните счёт" in desc


def test_convert_note_pause_autorenew_off_no_topup_call():
    # Автопродление снято юзером → пауза по его воле, без «пополните».
    title, desc = bonus_lifecycle.bonus_convert_note(
        "pause", "0534", "СВОБОДА", auto_renew=False)
    assert title == "Окончание бонуса — подписка приостановлена"
    assert "Автопродление выключено" in desc
    assert "Пополните" not in desc


def test_convert_note_renew_free_is_neutral_transition():
    # renew без списания (бесплатный приёмник) → нейтральный «переход», без паузы.
    title, desc = bonus_lifecycle.bonus_convert_note("renew", "0534", "Базовый")
    assert title == "Окончание бонуса"
    assert desc == "0534 — переход на тариф Базовый."
    assert "приостановлено" not in desc


def test_convert_note_backstop_convert_same_as_renew():
    # backstop-конверсия (00:00) использует action='convert' → тот же нейтральный текст.
    assert (bonus_lifecycle.bonus_convert_note("convert", "12", "Базовый")
            == bonus_lifecycle.bonus_convert_note("renew", "12", "Базовый"))


def test_convert_note_missing_fields_have_safe_defaults():
    title, desc = bonus_lifecycle.bonus_convert_note("renew", None, None)
    assert title == "Окончание бонуса"
    assert "—" in desc and "тариф" in desc


# ═════════ Существующая чистая логика (закрепляем контракт) ═════════

def test_lifecycle_charge_renew_when_funded():
    assert bonus_lifecycle.bonus_lifecycle_charge(
        Decimal("200"), Decimal("200"), True) == ("renew", Decimal("200"))


def test_lifecycle_charge_pause_when_underfunded():
    assert bonus_lifecycle.bonus_lifecycle_charge(
        Decimal("200"), Decimal("199"), True) == ("pause", Decimal("0"))


def test_lifecycle_charge_pause_when_autorenew_off():
    assert bonus_lifecycle.bonus_lifecycle_charge(
        Decimal("200"), Decimal("9999"), False) == ("pause", Decimal("0"))
