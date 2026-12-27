"""Unit-тесты stores.config_files — белый список + защита path-traversal."""
from __future__ import annotations

import copy


import pytest


@pytest.fixture()
def cf(tmp_path, monkeypatch):
    """Форкает config_files с временным REPO_ROOT."""
    from stores import config_files

    # Копируем EDITABLE, чтобы не портить общий словарь. ⚠️ Раньше комментарий
    # врал: словарь патчился только по REPO_ROOT, а test_save_creates_backup
    # ПЕРЕЗАПИСЫВАЛ EDITABLE["routing.json"]["path"] на весь прогон — следующие
    # тесты видели испорченный путь (поймано дек-2026 на fallback-тестах).
    monkeypatch.setattr(config_files, "EDITABLE", copy.deepcopy(config_files.EDITABLE))
    monkeypatch.setattr(config_files, "REPO_ROOT", str(tmp_path))
    # Создать целевые пути в песочнице
    (tmp_path / "core").mkdir(exist_ok=True)
    return config_files, tmp_path


# ─────────────── whitelist ───────────────

def test_editable_only_business_and_json(cf):
    config_files, _ = cf
    assert set(config_files.EDITABLE.keys()) == {
        "business_settings.json", "routing.json", "routing_bypass.json",
        "ru_direct.json", "email_rules.json",
        "apps.json", "landing.json", "cdn_templates.json", "container.json",
        "payment_methods.json", "howto.json",
    }
    # .env НЕ в списке — веб не может его писать/читать
    assert ".env" not in config_files.EDITABLE


def test_unknown_file_rejected(cf):
    config_files, _ = cf
    with pytest.raises(ValueError):
        config_files.read_file("passwd")


def test_unknown_file_save_rejected(cf):
    config_files, _ = cf
    with pytest.raises(ValueError):
        config_files.save_file("evil.py", "malicious")


# ─────────────── path traversal ───────────────

def test_no_path_traversal_via_dotdot(cf):
    """Даже если имя в whitelist, попытка выйти за REPO_ROOT должна фейлить.
    Здесь проверяем что _safe_path не даст записать вне REPO_ROOT.
    Прямой ..-обход через ключ невозможен (ключ проверяется по EDITABLE),
    но защита commonpath — вторая линия обороны."""
    config_files, tmp = cf
    # Симулируем компрометацию EDITABLE (кто-то добавил файл с относительным
    # .. в path). Нашa защита должна отсечь.
    config_files.EDITABLE["evil.txt"] = {
        "path": "../../../../etc/passwd",
        "label": "evil",
        "kind": "env",
        "restart": True,
        "hint": "",
    }
    try:
        with pytest.raises(ValueError):
            config_files._safe_path("evil.txt")
    finally:
        del config_files.EDITABLE["evil.txt"]


# ─────────────── save cycle ───────────────

def test_save_and_read_business_settings(cf):
    config_files, tmp = cf
    payload = '{"SUPPORT_ARCHIVE_TTL_DAYS": 42}'
    res = config_files.save_file("business_settings.json", payload)
    assert res["saved"] is True
    assert res["restart"] is False  # hot-reload
    # Файл записан
    assert (tmp / "business_settings.json").read_text() == payload
    # Читается обратно
    assert config_files.read_file("business_settings.json") == payload


def test_save_json_invalid_rejected(cf):
    config_files, tmp = cf
    with pytest.raises(ValueError):
        config_files.save_file("business_settings.json", "not { valid")
    # Файл не должен появиться
    assert not (tmp / "business_settings.json").exists()


def test_save_creates_backup(cf):
    config_files, tmp = cf
    p = tmp / "business_settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    config_files.EDITABLE["business_settings.json"]["path"] = "business_settings.json"
    # Первая версия
    config_files.save_file("business_settings.json", '{"SESSION_TTL_DAYS": 1}')
    # Вторая — должна создать .bak
    config_files.save_file("business_settings.json", '{"SESSION_TTL_DAYS": 2}')
    assert p.with_suffix(".json.bak").exists()
    assert p.read_text() == '{"SESSION_TTL_DAYS": 2}'


def test_read_missing_falls_back_to_example(cf):
    # Файла ещё нет, но есть <файл>.example → редактор открывается с примером.
    config_files, tmp = cf
    (tmp / "core" / "apps.json.example").write_text(
        '{"apps": {}, "os_layout": {}}', encoding="utf-8",
    )
    assert config_files.read_file("apps.json") == '{"apps": {}, "os_layout": {}}'


def test_read_missing_no_example_returns_empty(cf):
    # Ни файла, ни .example — как раньше, пустая строка.
    config_files, tmp = cf
    assert config_files.read_file("apps.json") == ""


def test_list_files_reports_existence(cf):
    config_files, tmp = cf
    (tmp / "business_settings.json").write_text('{}')
    files = config_files.list_files()
    by_name = {f["name"]: f for f in files}
    assert by_name["business_settings.json"]["exists"] is True
    assert by_name["email_rules.json"]["exists"] is False  # не создан в песочнице


# ─────────────── fallback-источник редактора (дек-2026) ───────────────
# `routing_bypass.json` в репе не лежит даже как .example: редактор должен
# открыться КОПИЕЙ боевого routing.json, чтобы владелец правил дельту своих
# правил (убрать googleplay из DirectSites), а не писал набор с нуля.

def test_routing_bypass_opens_from_live_routing(cf):
    config_files, tmp_path = cf
    (tmp_path / "core" / "routing.json").write_text(
        '{"DirectSites": ["geosite:category-googleplay"]}', encoding="utf-8")
    assert config_files.read_file("routing_bypass.json") == \
        '{"DirectSites": ["geosite:category-googleplay"]}'


def test_routing_bypass_prefers_own_file(cf):
    config_files, tmp_path = cf
    (tmp_path / "core" / "routing.json").write_text('{"a": 1}', encoding="utf-8")
    (tmp_path / "core" / "routing_bypass.json").write_text('{"b": 2}', encoding="utf-8")
    assert config_files.read_file("routing_bypass.json") == '{"b": 2}'


def test_fallback_absent_gives_empty(cf):
    """Нет ни файла, ни .example, ни fallback-источника → пусто (не падаем)."""
    config_files, _ = cf
    assert config_files.read_file("routing_bypass.json") == ""
