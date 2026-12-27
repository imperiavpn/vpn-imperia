"""Тесты парсинга/маппинга панельного lastOnline (POST /clients/lastOnline).

Чистая логика traffic_collector: конвертация unix-ms → datetime и построение
списка апдейтов devices.last_online_at. Убирает ложные «устройство давно не
подключалось» (панель фиксирует факт подключения, даже без трафика/‎/sub).
"""
from __future__ import annotations

from datetime import datetime, UTC

from workers.traffic_collector import last_online_ms_to_dt, last_online_updates


# ─────────── last_online_ms_to_dt ───────────
def test_ms_matches_panel_tooltip():
    # Прод-значение 6727982_1E7D — панель показывала «12.09.2026 10:53:18 МСК».
    dt = last_online_ms_to_dt(1789199598049)
    assert dt is not None
    assert dt.tzinfo is not None
    assert dt.strftime("%Y-%m-%d %H:%M:%S") == "2026-09-12 07:53:18"  # UTC


def test_seconds_heuristic():
    # 10-значное значение (секунды) — терпим на случай иной версии панели.
    dt = last_online_ms_to_dt(1700000000)
    assert dt == datetime.fromtimestamp(1700000000, tz=UTC)


def test_zero_and_negative_is_none():
    assert last_online_ms_to_dt(0) is None
    assert last_online_ms_to_dt(-5) is None


def test_garbage_is_none():
    assert last_online_ms_to_dt(None) is None
    assert last_online_ms_to_dt("abc") is None
    assert last_online_ms_to_dt("") is None


def test_numeric_string_ok():
    assert last_online_ms_to_dt("1789199598049") is not None


# ─────────── last_online_updates ───────────
_E2D = {
    "U_A": ("dev-a", 1),
    "U_B": ("dev-b", 1),
    "U_C": ("dev-c", 2),
}


def test_updates_maps_and_filters():
    last_online = {
        "U_A": 1789199598049,   # ок
        "U_B": 0,               # ни разу не онлайн → пропуск
        "U_C": 1789244235020,   # ок
        "UNKNOWN": 1789244235020,  # не наш email → пропуск
    }
    out = dict(last_online_updates(last_online, _E2D))
    assert set(out) == {"dev-a", "dev-c"}
    assert out["dev-a"].strftime("%Y-%m-%d %H:%M:%S") == "2026-09-12 07:53:18"


def test_updates_empty_inputs():
    assert last_online_updates({}, _E2D) == []
    assert last_online_updates(None, _E2D) == []
    assert last_online_updates({"U_A": 123456789}, {}) == []
