"""Чистые функции флагов серверов (клиентские имена карточек). Тест=бой; БД не нужна."""
from __future__ import annotations

from stores import server_flags as sf


def test_normalize_label():
    assert sf.normalize_label("  🇳🇱   Нидерланды ") == "🇳🇱 Нидерланды"
    assert sf.normalize_label("") == ""
    assert sf.normalize_label(None) == ""
    assert len(sf.normalize_label("x" * 200)) == 128


def test_pick_flag_by_number():
    flags = [{"label": "🇳🇱 Нидерланды"}, {"label": "🇫🇮 Финляндия"}]
    assert sf.pick_flag(flags, "1") == "🇳🇱 Нидерланды"
    assert sf.pick_flag(flags, "2") == "🇫🇮 Финляндия"
    assert sf.pick_flag(flags, 2) == "🇫🇮 Финляндия"      # int тоже
    assert sf.pick_flag(flags, "3") is None               # вне диапазона
    assert sf.pick_flag(flags, "0") is None               # 1-based
    assert sf.pick_flag(flags, "x") is None               # не число
    assert sf.pick_flag(flags, "") is None
    assert sf.pick_flag([], "1") is None


def test_pick_flag_string_list():
    assert sf.pick_flag(["A", "B"], "2") == "B"            # список строк тоже


def test_menu_lines():
    flags = [{"label": "🇳🇱 Нидерланды"}, {"label": "🇫🇮 Финляндия"}]
    assert sf.menu_lines(flags) == ["1) 🇳🇱 Нидерланды", "2) 🇫🇮 Финляндия"]
    assert sf.menu_lines([]) == []


def test_flag_emoji():
    assert sf.flag_emoji("🇳🇱 Нидерланды") == "🇳🇱"
    assert sf.flag_emoji("🇱🇻 Латвия-2") == "🇱🇻"
    assert sf.flag_emoji("📄 СВОБОДА 📄") == "📄"      # не-флаг эмодзи тоже
    assert sf.flag_emoji("Нидерланды") == ""          # нет эмодзи (кириллица)
    assert sf.flag_emoji("US США") == ""              # ASCII 'US' (литералы) — не эмодзи
    assert sf.flag_emoji("") == ""


def test_flag_code():
    assert sf.flag_code("🇳🇱 Нидерланды") == "NL"
    assert sf.flag_code("🇱🇻 Латвия") == "LV"
    assert sf.flag_code("🇺🇸 США") == "US"
    assert sf.flag_code("🇫🇮 Финляндия") == "FI"
    assert sf.flag_code("📄 СВОБОДА 📄") == ""         # не региональные индикаторы
    assert sf.flag_code("Нидерланды") == ""
