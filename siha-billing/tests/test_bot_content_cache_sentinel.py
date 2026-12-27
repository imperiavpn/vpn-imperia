"""Регресс: кэш bot_content грузится ПОСЛЕ РЕБУТА системы (не только сервиса).

Боевой баг ноя-2026: sentinel «ещё не грузили» был 0.0, а `time.monotonic()` на
Linux = секунды с ЗАГРУЗКИ СИСТЕМЫ. Первый час после ребута monotonic()<3600=TTL,
поэтому `(now - 0.0) <= TTL` → кэш считался «свежим» и НЕ грузился из БД весь час →
бот отдавал DEFAULT_BUTTONS/дефолт-тексты, игнорируя админские enabled/правки
(меню с выключенными кнопками, welcome без inline-кнопок). После `systemctl restart
sihabot` (uptime>1ч) бага не было — отсюда «сломалось после рестарта СЕРВЕРА».

Фикс: sentinel = float("-inf") → (now - (-inf)) = +inf > TTL ВСЕГДА. Тест=бой.
"""
from __future__ import annotations

from bot import bot_content as bc


def test_sentinel_is_negative_infinity():
    """Начальные значения обоих кэш-таймстемпов — -inf, не 0.0."""
    assert bc._CACHE_LOADED_AT == float("-inf")
    assert bc._BUTTONS_CACHE_LOADED_AT == float("-inf")
    assert bc._NEVER_LOADED == float("-inf")


def test_gate_triggers_load_right_after_boot():
    """Ключевой инвариант: при МАЛЕНЬКОМ monotonic() (первый час после ребута)
    gate `(now - sentinel) > TTL` должен быть True (грузим), а со старым 0.0 —
    был бы False (не грузим → дефолты)."""
    ttl = bc._CACHE_TTL_SEC
    for now in (1.0, 60.0, ttl - 1):            # monotonic сразу после ребута < TTL
        # фикс: -inf → всегда грузим
        assert (now - bc._NEVER_LOADED) > ttl, f"не грузит при now={now}"
        # старый баг: 0.0 → в первый час НЕ грузило
        assert not ((now - 0.0) > ttl), f"старый 0.0 не воспроизвёл баг при now={now}"


def test_invalidate_forces_reload_even_post_boot():
    """invalidate_* ставит sentinel так, чтобы перегрузка сработала ДАЖЕ в первый
    час после ребута (иначе админский save не долетал бы до следующего TTL)."""
    bc._CACHE_LOADED_AT = 123.0            # как будто уже грузили
    bc.invalidate_messages_cache()
    assert bc._CACHE_LOADED_AT == float("-inf")
    # при маленьком now перегрузка всё равно сработает
    assert (60.0 - bc._CACHE_LOADED_AT) > bc._CACHE_TTL_SEC
