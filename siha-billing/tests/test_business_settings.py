"""Unit-тесты core.business_settings — типо-безопасные геттеры + reload."""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def bs(tmp_path, monkeypatch):
    """Свежий модуль business_settings с временным JSON-путём."""
    from core import business_settings

    monkeypatch.setattr(business_settings, "PATH", tmp_path / "business_settings.json")
    business_settings._settings = {}
    business_settings._loaded = False
    business_settings._load()
    return business_settings


def _write(bs, data: dict) -> None:
    bs.PATH.write_text(json.dumps(data), encoding="utf-8")
    bs.reload()


# ─────────────── get_int ───────────────

def test_get_int_fallback_when_no_file(bs):
    assert bs.get_int("NEW_KEY", 42) == 42


def test_get_int_from_json(bs):
    _write(bs, {"SUPPORT_ARCHIVE_TTL_DAYS": 100})
    assert bs.get_int("SUPPORT_ARCHIVE_TTL_DAYS", 25) == 100


def test_get_int_string_value_is_parsed(bs):
    _write(bs, {"SUPPORT_ARCHIVE_TTL_DAYS": "77"})
    assert bs.get_int("SUPPORT_ARCHIVE_TTL_DAYS", 25) == 77


def test_get_int_bad_type_falls_back(bs):
    _write(bs, {"SUPPORT_ARCHIVE_TTL_DAYS": "not-a-number"})
    assert bs.get_int("SUPPORT_ARCHIVE_TTL_DAYS", 25) == 25


def test_get_int_empty_string_falls_back(bs):
    _write(bs, {"SUPPORT_ARCHIVE_TTL_DAYS": ""})
    assert bs.get_int("SUPPORT_ARCHIVE_TTL_DAYS", 25) == 25


def test_get_int_null_falls_back(bs):
    _write(bs, {"SUPPORT_ARCHIVE_TTL_DAYS": None})
    assert bs.get_int("SUPPORT_ARCHIVE_TTL_DAYS", 25) == 25


# ─────────────── get_float ───────────────

def test_get_float_from_json(bs):
    _write(bs, {"EMAIL_CODE_RATE_LIMIT": 4.99})
    assert bs.get_float("EMAIL_CODE_RATE_LIMIT", 3.33) == pytest.approx(4.99)


def test_get_float_int_coerced(bs):
    _write(bs, {"EMAIL_CODE_RATE_LIMIT": 5})
    assert bs.get_float("EMAIL_CODE_RATE_LIMIT", 3.33) == pytest.approx(5.0)


def test_get_float_russian_comma_decimal(bs):
    """Русская запятая («0,5») НЕ должна тихо падать в default (боевой баг: комиссия
    вывода 0,5 читалась как дефолт 1.0). Нормализуем «,»→«.»."""
    _write(bs, {"EMAIL_CODE_RATE_LIMIT": "0,5"})
    assert bs.get_float("EMAIL_CODE_RATE_LIMIT", 1.0) == pytest.approx(0.5)


def test_get_float_still_falls_back_on_garbage(bs):
    _write(bs, {"EMAIL_CODE_RATE_LIMIT": "не число"})
    assert bs.get_float("EMAIL_CODE_RATE_LIMIT", 3.33) == pytest.approx(3.33)


# ─────────────── get_bool ───────────────

@pytest.mark.parametrize("raw,expected", [
    (True, True),
    (False, False),
    ("true", True),
    ("false", False),
    ("yes", True),
    ("no", False),
    ("1", True),
    ("0", False),
    (1, True),
    (0, False),
])
def test_get_bool_variants(bs, raw, expected):
    _write(bs, {"EMAIL_CODE_RATE_LIMIT": raw})
    assert bs.get_bool("EMAIL_CODE_RATE_LIMIT", not expected) is expected


def test_get_bool_default_on_bad_type(bs):
    _write(bs, {"EMAIL_CODE_RATE_LIMIT": {"nested": "object"}})
    assert bs.get_bool("EMAIL_CODE_RATE_LIMIT", False) is False


# ─────────────── get_str ───────────────

def test_get_str_default(bs):
    assert bs.get_str("MISSING", "default") == "default"


def test_get_str_stripped(bs):
    _write(bs, {"EMAIL_CODE_RATE_LIMIT": "  cpa  "})
    assert bs.get_str("EMAIL_CODE_RATE_LIMIT") == "cpa"


# ─────────────── error handling ───────────────

def test_broken_json_falls_back_to_defaults(bs):
    bs.PATH.write_text("not { valid json", encoding="utf-8")
    bs.reload()
    assert bs.get_int("ANY", 42) == 42


def test_non_object_json_falls_back(bs):
    bs.PATH.write_text("[1, 2, 3]", encoding="utf-8")
    bs.reload()
    assert bs.get_int("ANY", 42) == 42


def test_reload_picks_up_changes(bs):
    _write(bs, {"SESSION_TTL_DAYS": 1})
    assert bs.get_int("SESSION_TTL_DAYS", 999) == 1
    _write(bs, {"SESSION_TTL_DAYS": 2})
    assert bs.get_int("SESSION_TTL_DAYS", 999) == 2


# ─────────────── integration: config.__getattr__ hot-reload ───────────────

def test_config_getattr_hot_reload(bs):
    from core import config
    _write(bs, {"SUPPORT_ARCHIVE_TTL_DAYS": 100})
    assert config.SUPPORT_ARCHIVE_TTL_DAYS == pytest.approx(100.0)
    _write(bs, {"SUPPORT_ARCHIVE_TTL_DAYS": 200})
    assert config.SUPPORT_ARCHIVE_TTL_DAYS == pytest.approx(200.0)


def test_config_getattr_missing_key_raises(bs):
    from core import config
    with pytest.raises(AttributeError):
        _ = config.DOES_NOT_EXIST_AT_ALL


def test_config_rejects_external_ip_exemptions(bs):
    from core import config
    _write(bs, {"SUB_EXEMPT_IPS": "1.1.1.1, 2.2.2.2,  3.3.3.3"})
    assert config.SUB_EXEMPT_IPS == set()


def test_config_referral_stays_on_local_cabinet(bs):
    from core import config
    _write(bs, {"CABINET_BASE_URL": "https://new-domain.example"})
    assert config.CABINET_BASE_URL == "http://127.0.0.1:18010"
    assert not hasattr(config, "REFERRAL_URL_TEMPLATE")


def test_no_hot_key_shadowed_by_static_attr():
    """Регресс (ноя-2026): ключ, заданный И статическим `NAME = _env*()` на уровне модуля,
    И в `_HOT_KEYS`, НЕ hot-reload'ится — PEP 562 `__getattr__` зовётся лишь когда обычный
    lookup НЕ нашёл имя, поэтому статический атрибут затеняет hot-ключ, и значение из
    business_settings.json молча игнорируется (боевой баг: EGRESS_VIA_EXIT_ENABLED:true в
    файле, а код видел False). Любой hot-ключ НЕ должен иметь статического двойника."""
    import pathlib
    import re

    src = pathlib.Path(__file__).resolve().parent.parent.joinpath("core/config.py").read_text()
    static = set(re.findall(r"^([A-Z][A-Z0-9_]+)\s*=", src, re.M))
    m = re.search(r"_HOT_KEYS\s*=\s*\{(.*?)\n\}", src, re.S)
    assert m, "не нашёл блок _HOT_KEYS в config.py"
    hot = set(re.findall(r'"([A-Z][A-Z0-9_]+)"\s*:', m.group(1)))
    shadowed = sorted(static & hot)
    assert not shadowed, (
        "эти hot-ключи затенены статическим module-level атрибутом → business_settings "
        f"игнорируется: {shadowed}. Убери статический `NAME = _env*()` (оставь только в _HOT_KEYS)."
    )
