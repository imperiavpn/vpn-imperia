"""Тест чистого хелпера статуса устройства для бота (`_device_status_label`).

Партия #6: в списке и карточке бота показываем, приостановлено ли устройство,
и почему (partial billing из-за баланса vs автопродление выключено юзером) —
раньше пауза визуально никак не отличалась от активного устройства.

`_device_status_label` живёт в `bot.bot` (тянет aiogram+qrcode — prod-депы из
requirements.txt; на CI установлены, локально без venv могут отсутствовать),
поэтому импорт гвардим `find_spec` и пропускаем без зависимостей."""
from __future__ import annotations

import importlib.util

import pytest

_HAS_BOT_DEPS = (
    importlib.util.find_spec("qrcode") is not None
    and importlib.util.find_spec("aiogram") is not None
)
_needs_bot = pytest.mark.skipif(
    not _HAS_BOT_DEPS, reason="qrcode/aiogram not installed locally",
)

if _HAS_BOT_DEPS:  # импорт только когда зависимости на месте (иначе collection упадёт)
    from bot.bot import _device_status_label


@_needs_bot
def test_active_device_regardless_of_autorenew():
    assert _device_status_label(False, True) == "🟢 Активно"
    assert _device_status_label(False, False) == "🟢 Активно"


@_needs_bot
def test_paused_with_autorenew_on_is_balance_reason():
    # пауза при включённом автопродлении → биллинг остановил из-за баланса
    s = _device_status_label(True, True)
    assert s.startswith("🔴")
    assert "баланс" in s.lower()


@_needs_bot
def test_paused_with_autorenew_off_is_user_reason():
    # пауза при выключенном автопродлении → юзер сам отключил устройство
    s = _device_status_label(True, False)
    assert s.startswith("🔴")
    assert "автопродл" in s.lower()
