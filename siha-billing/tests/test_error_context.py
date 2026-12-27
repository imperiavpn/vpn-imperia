"""Структурный контекст журнала ошибок (кнопка «Подробнее» в админке).

`_sync_err_context` (xray_api) — что кладём в запись при сбое привязки/flow:
клиент, нода, версия панели, ПОЛНЫЙ ответ панели. `_sanitize_context`
(error_log) — режет значения и выкидывает None, чтобы одна битая запись не
раздула файл журнала. Обе чистые, без БД/сети.
"""
from __future__ import annotations

from core import error_log
def test_sanitize_context_drops_none_and_caps_values():
    raw = {"email": "e", "empty": None, "big": "x" * 5000}
    out = error_log._sanitize_context(raw)
    assert "empty" not in out                     # None-значения выкидываем
    assert out["email"] == "e"
    assert len(out["big"]) == 1000                # значение обрезано до 1000


def test_sanitize_context_none_or_empty_returns_none():
    assert error_log._sanitize_context(None) is None
    assert error_log._sanitize_context({}) is None
    assert error_log._sanitize_context("not a dict") is None
    assert error_log._sanitize_context({"only_none": None}) is None  # всё None → None


def test_sanitize_context_caps_key_count():
    raw = {f"k{i}": i for i in range(50)}
    out = error_log._sanitize_context(raw)
    assert len(out) <= 20                          # не больше 20 ключей
