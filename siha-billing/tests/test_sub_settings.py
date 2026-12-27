"""Тесты нормализации значений sub_settings (без обращения к БД/Redis).

Проверяем главное: `_normalize_value` защищает БД от кривого ввода в
админке — особенно для per_app_* полей, которые уходят в HTTP-заголовки
подписки (плохой символ в header value уронит весь ответ /sub)."""
from __future__ import annotations

import pytest

from stores import sub_settings


# ═════════ enable ═════════

@pytest.mark.parametrize("raw,expected", [
    ("1", "1"), ("0", "0"),
    ("true", "1"), ("True", "1"), ("YES", "1"), ("on", "1"),
    ("false", "0"), ("no", "0"), ("off", "0"),
    ("", ""), ("  ", ""),          # пусто = не трогать пользователя
    ("garbage", ""), ("2", ""),    # любой мусор = пусто (безопасный дефолт)
])
def test_enable_normalization(raw, expected):
    assert sub_settings._normalize_value("per_app_enable", raw) == expected


# ═════════ mode ═════════

@pytest.mark.parametrize("raw,expected", [
    ("bypass", "bypass"), ("BYPASS", "bypass"), ("Bypass", "bypass"),
    ("proxy", "proxy"), ("PROXY", "proxy"),
    ("", "bypass"), ("garbage", "bypass"),   # кривой ввод → безопасный дефолт
])
def test_mode_normalization(raw, expected):
    assert sub_settings._normalize_value("per_app_mode", raw) == expected


# ═════════ list ═════════

def test_list_csv_passes_through():
    v = sub_settings._normalize_value(
        "per_app_list",
        "ru.sberbankmobile,com.idamob.tinkoff.android",
    )
    assert v == "ru.sberbankmobile,com.idamob.tinkoff.android"


def test_list_accepts_newlines_and_spaces():
    # реальный ввод из textarea — с переносами, пробелами, tab'ами
    v = sub_settings._normalize_value(
        "per_app_list",
        "ru.sberbankmobile\ncom.idamob.tinkoff.android\n\t ru.mos.polis  ",
    )
    assert v == "ru.sberbankmobile,com.idamob.tinkoff.android,ru.mos.polis"


def test_list_drops_duplicates_keeps_order():
    v = sub_settings._normalize_value(
        "per_app_list",
        "ru.a.b, ru.c.d, ru.a.b, ru.e.f, ru.c.d",
    )
    assert v == "ru.a.b,ru.c.d,ru.e.f"


def test_list_drops_invalid_package_names():
    # плохие токены (URL, случайные символы, junk) — молча выкидываются,
    # хорошие остаются. Иначе один кривой токен из админки уронил бы
    # ответ /sub целиком (HTTP header value не терпит \r\n / non-ASCII).
    # Токены со спецсимволами внутри (не split-boundary) — целиком отбрасываются.
    v = sub_settings._normalize_value(
        "per_app_list",
        "ru.ok.one, https://example.com, !!!, 1st.bad, ru.ok.two, "
        "com.bad@char, com.no-dashes, ru.ok.three",
    )
    assert v == "ru.ok.one,ru.ok.two,ru.ok.three"


def test_list_rejects_cyrillic():
    # header value должен быть latin-1; кириллицу в package name
    # выкидываем (иначе uvicorn отвергнет весь response)
    v = sub_settings._normalize_value(
        "per_app_list",
        "ru.ок.нет, ru.ok.yes",
    )
    assert v == "ru.ok.yes"


def test_list_empty_stays_empty():
    assert sub_settings._normalize_value("per_app_list", "") == ""
    assert sub_settings._normalize_value("per_app_list", "   ,,, \n") == ""


def test_list_strips_quotes():
    # copy-paste из JSON/списка иногда приносит кавычки
    v = sub_settings._normalize_value(
        "per_app_list",
        '"ru.sber", \'com.tinkoff\'',
    )
    assert v == "ru.sber,com.tinkoff"


def test_list_result_is_ascii_and_header_safe():
    # результат нормализации ВСЕГДА должен быть safe для HTTP header
    # value: только ASCII, без \r\n, без пробелов внутри package
    for raw in [
        "ru.a.b\r\ncom.bad.header, ru.c.d",
        "ru.a.b\x00\x01, ru.c.d",
        "com.tab\t.tab, ru.ok.name",
        "Русский.package, ru.ok.name",
    ]:
        v = sub_settings._normalize_value("per_app_list", raw)
        assert "\r" not in v and "\n" not in v and "\t" not in v
        assert v.isascii()
        v.encode("ascii")                # смоделировать header encode


# ═════════ пассивный проход для остальных ключей ═════════

def test_other_keys_only_trim():
    assert sub_settings._normalize_value("profile_title", "  Siha ") == "Siha"
    assert sub_settings._normalize_value("support_url", "  https://t.me/x ") == "https://t.me/x"


# ═════════ DEFAULTS и list_all метаданные ═════════

def test_defaults_have_new_per_app_keys():
    assert "per_app_enable" in sub_settings.DEFAULTS
    assert "per_app_mode" in sub_settings.DEFAULTS
    assert "per_app_list" in sub_settings.DEFAULTS
    # список — textarea (длинный), остальные два — обычный input
    assert sub_settings.DEFAULTS["per_app_list"].get("kind") == "textarea"
    assert sub_settings.DEFAULTS["per_app_enable"].get("kind", "text") == "text"
    assert sub_settings.DEFAULTS["per_app_mode"].get("kind", "text") == "text"
