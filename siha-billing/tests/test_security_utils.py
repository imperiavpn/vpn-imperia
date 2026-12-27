"""Unit-тесты core.security_utils (чистые хелперы безопасности)."""
from __future__ import annotations

from core import security_utils

# ───────── отпечаток секрета для диагностики (дек-2026) ─────────

def test_mask_secret_shows_edges_not_value():
    key = "a" * 36 + "beef"
    out = security_utils.mask_secret(key)
    assert out.startswith("aaaa…beef") and "длина 40" in out
    assert key not in out


def test_mask_secret_hides_short_keys_entirely():
    out = security_utils.mask_secret("abc123def456")      # 12 символов
    assert "abc" not in out and "скрыт" in out


def test_mask_secret_flags_trailing_newline():
    out = security_utils.mask_secret("b" * 40 + "\n")
    assert "ПРОБЕЛ/ПЕРЕВОД СТРОКИ" in out and "длина 41" in out


def test_mask_secret_absent_and_empty():
    assert security_utils.mask_secret(None) == "НЕ ЗАДАН"
    assert security_utils.mask_secret("") == "пусто"
