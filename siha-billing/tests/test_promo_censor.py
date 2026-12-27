"""Цензура промокодов: блок известных бранных слов + зарезервированных
RAMADAN / MARSHO. Чистые функции promo_store — без БД.

Список заведомо неполон (обойти можно транслитом) — задача закрыть ИЗВЕСТНЫЕ
слова. Матч — регистро-независимая подстрока по нормализованному (UPPER) коду.
Гейт стоит в validate_manual → покрывает все ручные пути (админ-код,
партнёрский vanity, подарочный).
"""
from __future__ import annotations

import pytest

from stores import promo_store


# ═════════ Зарезервированные (просьба владельца) ═════════


def test_reserved_ramadan_blocked():
    assert promo_store.blocked_code_reason("RAMADAN") is not None


def test_reserved_marsho_blocked():
    assert promo_store.blocked_code_reason("MARSHO") is not None


def test_reserved_case_insensitive():
    assert promo_store.blocked_code_reason("ramadan") is not None
    assert promo_store.blocked_code_reason("Marsho") is not None


def test_reserved_as_substring_blocked():
    # содержит зарезервированное слово как подстроку → тоже блок
    assert promo_store.blocked_code_reason("RAMADAN2026") is not None
    assert promo_store.blocked_code_reason("MYMARSHO") is not None


# ═════════ Известная брань ═════════


def test_known_profanity_blocked():
    for bad in ("FUCK", "SHIT", "NIGGER", "HUY", "EBAT", "PIZDA", "SUKA"):
        assert promo_store.blocked_code_reason(bad) is not None, bad


def test_profanity_as_substring_blocked():
    assert promo_store.blocked_code_reason("MYFUCK1") is not None
    assert promo_store.blocked_code_reason("00SUKA00") is not None


# ═════════ Чистые коды проходят ═════════


def test_clean_code_allowed():
    for ok in ("SIHA2026", "SALAM", "FREE30", "AMIR", "PROMO10", "PODAROK"):
        assert promo_store.blocked_code_reason(ok) is None, ok


def test_reason_text_hides_word():
    # текст ошибки короткий и НЕ раскрывает пойманное слово/список
    reason = promo_store.blocked_code_reason("FUCK")
    assert reason and "FUCK" not in reason.upper()


# ═════════ Гейт в validate_manual (боевой путь) ═════════


def test_validate_manual_rejects_reserved():
    with pytest.raises(ValueError):
        promo_store.validate_manual("RAMADAN")
    with pytest.raises(ValueError):
        promo_store.validate_manual("marsho")


def test_validate_manual_rejects_profanity():
    with pytest.raises(ValueError):
        promo_store.validate_manual("FUCK123")


def test_validate_manual_allows_clean_and_normalizes():
    assert promo_store.validate_manual(" siha2026 ") == "SIHA2026"


# ═════════ Автогенерация никогда не триггерит цензуру ═════════


def test_generate_code_never_blocked():
    for _ in range(300):
        assert promo_store.blocked_code_reason(promo_store.generate_code()) is None
