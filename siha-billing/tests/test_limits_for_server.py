"""Квота трафика БС/обход-тарифа (totalGB hard-stop) ставится ТОЛЬКО на
origin-мост (`is_origin`). На обычных нодах (exit'ы АВТО-резерва, прямые ноды
тарифа) лимит не ставим — иначе прямой трафик съедал бы обход-квоту и вставал
на hard-stop (жалоба пользователя: «на серверах без флага origin не должно быть
ограничения по трафику»).
"""
from __future__ import annotations

from panel.xray_api import _limits_for_server

_LIMITS = {"totalGB": 20 * 1024**3, "limitIp": 0}


def test_origin_gets_limits():
    assert _limits_for_server(_LIMITS, is_origin=True) == _LIMITS


def test_non_origin_gets_none():
    assert _limits_for_server(_LIMITS, is_origin=False) is None


def test_none_limits_stay_none_everywhere():
    # Обычный (не обход) тариф: limits=None → всегда None, паритет.
    assert _limits_for_server(None, is_origin=True) is None
    assert _limits_for_server(None, is_origin=False) is None
