"""Тест inline-клавиатуры «пополнить» в TG-уведомлениях о низком балансе
(_topup_inline_kb). Чистая функция, без БД.

Контракт с ботом: callback_data кнопок обязан совпадать с тем, что слушает
bot.cb_balance_topup_set (F.data.startswith('bal:topupset:')) — иначе клик
по кнопке в уведомлении ничего не сделает. Быстрая сумма берётся из
config.NOTIFY_QUICK_TOPUP_AMOUNT (не хардкод в тексте).
"""
from __future__ import annotations

import math

import pytest

from core import config
from stores.notifications import _quick_topup_amount, _topup_inline_kb


@pytest.fixture(autouse=True)
def _pay_legacy(monkeypatch):
    """PAY_SITE_ONLY_ENABLED деф. True (оплата только на сайте). Легаси-тесты
    раскладки пресетов проверяют СТАРОЕ поведение → по умолчанию гасим флаг
    (site-only ветку проверяет test_kb_site_only_* явным патчем True)."""
    monkeypatch.setattr(config, "PAY_SITE_ONLY_ENABLED", False)


def test_kb_shape_three_buttons():
    kb = _topup_inline_kb()
    assert "inline_keyboard" in kb
    rows = kb["inline_keyboard"]
    # Три кнопки, каждая в своём ряду: пополнить-N, другая сумма, главное меню.
    assert len(rows) == 3
    assert all(len(row) == 1 for row in rows)


def test_main_menu_button_callback():
    # «🏠 Главное меню» → cmd:main_menu (ловит глобальный cmd:-диспетчер бота).
    menu = _topup_inline_kb()["inline_keyboard"][2][0]
    assert menu["callback_data"] == "cmd:main_menu"
    assert "меню" in menu["text"].lower()


def test_quick_button_callback_matches_bot_handler():
    # 'bal:topupset:N' — тот же префикс, что слушает cb_balance_topup_set.
    amt = int(config.NOTIFY_QUICK_TOPUP_AMOUNT)
    quick = _topup_inline_kb()["inline_keyboard"][0][0]
    assert quick["callback_data"] == f"bal:topupset:{amt}"
    # Сумма из конфига попадает и в подпись кнопки.
    assert str(amt) in quick["text"]


def test_custom_button_callback_is_custom():
    custom = _topup_inline_kb()["inline_keyboard"][1][0]
    assert custom["callback_data"] == "bal:topupset:custom"


def test_callback_data_within_telegram_limit():
    # Telegram ограничивает callback_data 64 байтами — гард от роста суммы.
    for row in _topup_inline_kb()["inline_keyboard"]:
        for btn in row:
            assert len(btn["callback_data"].encode("utf-8")) <= 64


# ─── _quick_topup_amount: сумма кнопки под конкретную нехватку (paused-пуш) ───
FLOOR = int(config.NOTIFY_QUICK_TOPUP_AMOUNT)  # дефолт 100 = «минимум 100₽»


def test_quick_amount_uses_need_when_above_floor():
    # need=200 (устройство 200₽/мес, баланс 0) → кнопка на 200, а не жёсткие 100.
    assert _quick_topup_amount(FLOOR + 200) == FLOOR + 200


def test_quick_amount_floored_to_minimum():
    # need меньше минимума → кнопка = минимум (платёж меньше не примут).
    assert _quick_topup_amount(FLOOR - 40) == FLOOR
    assert _quick_topup_amount(0) == FLOOR
    assert _quick_topup_amount(-5) == FLOOR      # защита от отрицательного need


def test_quick_amount_rounds_up_to_ruble():
    # Дробная нехватка округляется ВВЕРХ (иначе после пополнения всё ещё не хватит).
    need = FLOOR + 0.3
    assert _quick_topup_amount(need) == math.ceil(need) == FLOOR + 1


def test_kb_with_explicit_amount_uses_it():
    # Явная сумма → и в подписи, и в callback (bal:topupset:N, тот же обработчик).
    kb = _topup_inline_kb(FLOOR + 200)
    quick = kb["inline_keyboard"][0][0]
    assert quick["callback_data"] == f"bal:topupset:{FLOOR + 200}"
    assert str(FLOOR + 200) in quick["text"]


def test_kb_default_amount_unchanged():
    # Без аргумента — прежнее поведение (общие low-balance пуши не задеты).
    quick = _topup_inline_kb()["inline_keyboard"][0][0]
    assert quick["callback_data"] == f"bal:topupset:{FLOOR}"


# ─── PAY_SITE_ONLY_ENABLED: оплата только на сайте (бот не создаёт платёж) ───
def test_kb_site_only_single_button(monkeypatch):
    # Флаг ON → одна кнопка на ЛК на сайте (callback bal:topup → cb_balance_topup
    # строит magic-ссылку), БЕЗ пресетов и bal:topupset (внутри-бот платёж убран).
    monkeypatch.setattr(config, "PAY_SITE_ONLY_ENABLED", True)
    rows = _topup_inline_kb(500)["inline_keyboard"]
    assert len(rows) == 2 and all(len(r) == 1 for r in rows)
    assert rows[0][0]["callback_data"] == "bal:topup"
    assert "сайт" in rows[0][0]["text"].lower()
    assert rows[1][0]["callback_data"] == "cmd:main_menu"
    # Нигде не создаётся платёж внутри бота (нет bal:topupset).
    assert all("topupset" not in b["callback_data"] for r in rows for b in r)


# ─── sub_card_keyboard: «Открыть подписку» под уведомлениями о подключении ───
def test_sub_card_keyboard_opens_device_view():
    from stores.notifications import sub_card_keyboard
    kb = sub_card_keyboard("dev-uuid-123")
    assert "inline_keyboard" in kb
    rows = kb["inline_keyboard"]
    assert len(rows) == 1 and len(rows[0]) == 1
    btn = rows[0][0]
    # callback_data = dev:view:<id> — тот же префикс, что ловит карточку подписки в боте.
    assert btn["callback_data"] == "dev:view:dev-uuid-123"
    assert "подписк" in btn["text"].lower()
    assert len(btn["callback_data"].encode("utf-8")) <= 64


# ─── Простой подписки: месячная vs подневная (should_notify_unused/kind/kb) ───
from stores.notifications import (  # noqa: E402
    should_notify_unused,
    unused_month_keyboard,
    unused_notification_kind,
)


def test_should_notify_monthly_autorenew_off_skipped():
    # Месячная с ВЫКЛ автопродлением — не шлём (и так не продлится).
    assert should_notify_unused("month", auto_renew=False) is False


def test_should_notify_monthly_autorenew_on():
    assert should_notify_unused("month", auto_renew=True) is True


def test_should_notify_daily_always():
    # Подневную шлём независимо от автопродления (прежнее поведение).
    assert should_notify_unused("day", auto_renew=False) is True
    assert should_notify_unused("day", auto_renew=True) is True
    assert should_notify_unused(None, auto_renew=False) is True


def test_unused_kind_month_vs_day():
    assert unused_notification_kind("month") == "month"
    assert unused_notification_kind("day") == "day"
    assert unused_notification_kind(None) == "day"


def test_unused_month_keyboard_disables_autorenew():
    kb = unused_month_keyboard("dev-xyz")
    rows = kb["inline_keyboard"]
    assert len(rows) == 1 and len(rows[0]) == 1
    btn = rows[0][0]
    # callback = dev:arenoff:<id> — тот же префикс, что ловит cb_dev_arenoff в боте.
    assert btn["callback_data"] == "dev:arenoff:dev-xyz"
    assert "автопродлени" in btn["text"].lower()
    assert len(btn["callback_data"].encode("utf-8")) <= 64
