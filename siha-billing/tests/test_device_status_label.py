"""Статус подписки не зависит от настроек прежнего кошелька."""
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
def test_paused_with_autorenew_on_no_wallet_prompt():
    s = _device_status_label(True, True)
    assert s.startswith("🔴")
    assert "баланс" not in s.lower() and "пополни" not in s.lower()


@_needs_bot
def test_paused_does_not_depend_on_legacy_renewal():
    assert _device_status_label(True, False) == _device_status_label(True, True)
    assert "автопродл" not in _device_status_label(True, False).lower()
