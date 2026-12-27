"""Unit-тесты core.app_registry — реестр приложений экрана выбора.

Чистая логика (без БД): раскладка по ОС, бейджи, fail-soft на дефолты,
store-URL пофайлово. Реальный код (бот/кабинет) вызывает те же функции.
"""
from __future__ import annotations

import json

from core import app_registry


def _no_file(monkeypatch, tmp_path):
    """Указываем реестр на несуществующий apps.json → встроенные дефолты."""
    monkeypatch.setattr(app_registry, "_APPS_JSON", str(tmp_path / "nope.json"))


def test_default_layout_ios_three_apps_with_badges(monkeypatch, tmp_path):
    _no_file(monkeypatch, tmp_path)
    layout = app_registry.os_layout("iOS")
    assert [a["app_id"] for a in layout] == ["incy", "happ", "v2raytun"]
    badges = {a["app_id"]: a["badge"] for a in layout}
    assert badges["incy"] == "рекомендуемый"
    assert badges["happ"] == "топ"
    assert badges["v2raytun"] == ""


def test_default_layout_windows_two_apps_no_incy(monkeypatch, tmp_path):
    _no_file(monkeypatch, tmp_path)
    ids = [a["app_id"] for a in app_registry.os_layout("Windows")]
    assert ids == ["happ", "v2raytun"]
    assert "incy" not in ids
    # По умолчанию для Windows рекомендуемый — HAPP.
    assert app_registry.os_layout("Windows")[0]["badge"] == "рекомендуемый"


def test_normalize_os_variants_and_unknown_fallback(monkeypatch, tmp_path):
    _no_file(monkeypatch, tmp_path)
    # 'iOS / Mac' и подобное → iOS-набор.
    assert app_registry.os_layout("iOS / Mac")[0]["app_id"] == "incy"
    # Неизвестная ОС → фолбэк на iOS (самый полный набор, 3 приложения).
    assert len(app_registry.os_layout("PlayStation")) == 3


def test_broken_json_falls_back_to_defaults(monkeypatch, tmp_path):
    p = tmp_path / "apps.json"
    p.write_text("{ this is broken json", encoding="utf-8")
    monkeypatch.setattr(app_registry, "_APPS_JSON", str(p))
    # Не бросает, отдаёт дефолты.
    assert [a["app_id"] for a in app_registry.os_layout("iOS")] == [
        "incy", "happ", "v2raytun",
    ]


def test_store_url_empty_by_default(monkeypatch, tmp_path):
    _no_file(monkeypatch, tmp_path)
    # store не задан → '' → кнопка «Скачать» скрывается.
    assert app_registry.store_url("incy", "iOS") == ""
    assert app_registry.os_layout("iOS")[0]["store_url"] == ""


def test_custom_apps_json_applied(monkeypatch, tmp_path):
    p = tmp_path / "apps.json"
    p.write_text(json.dumps({
        "apps": {"incy": {"title": "INCY", "encoder": "incy",
                          "store": {"iOS": "https://apps.apple.com/incy"}}},
        "os_layout": {"iOS": [{"app": "incy", "badge": "супер"}]},
    }), encoding="utf-8")
    monkeypatch.setattr(app_registry, "_APPS_JSON", str(p))
    layout = app_registry.os_layout("iOS")
    assert len(layout) == 1
    assert layout[0]["badge"] == "супер"
    assert layout[0]["store_url"] == "https://apps.apple.com/incy"
    assert app_registry.store_url("incy", "iOS") == "https://apps.apple.com/incy"


def test_unknown_app_in_layout_skipped(monkeypatch, tmp_path):
    p = tmp_path / "apps.json"
    p.write_text(json.dumps({
        "apps": {"incy": {"title": "INCY", "encoder": "incy", "store": {}}},
        "os_layout": {"iOS": [{"app": "ghost", "badge": ""},
                              {"app": "incy", "badge": ""}]},
    }), encoding="utf-8")
    monkeypatch.setattr(app_registry, "_APPS_JSON", str(p))
    # ghost нет в apps → пропущен, не падаем.
    assert [a["app_id"] for a in app_registry.os_layout("iOS")] == ["incy"]


def test_app_meta_and_is_known(monkeypatch, tmp_path):
    _no_file(monkeypatch, tmp_path)
    assert app_registry.is_known_app("happ") is True
    assert app_registry.is_known_app("nope") is False
    assert app_registry.app_meta("v2raytun")["title"] == "v2RayTun"
    assert app_registry.app_meta("ghost") is None


def test_all_apps_layout_dedup_union(monkeypatch, tmp_path):
    """OS-агностичный пикер: объединение по всем ОС, дедуп по app_id, store скрыт."""
    _no_file(monkeypatch, tmp_path)
    all_apps = app_registry.all_apps_layout()
    ids = [a["app_id"] for a in all_apps]
    assert ids == ["incy", "happ", "v2raytun"]       # дедуп (iOS/Android/Windows объединены)
    assert all(a["store_url"] == "" for a in all_apps)  # ОС неизвестна → «Скачать» скрыта
    # первое вхождение держит бейдж
    assert {a["app_id"]: a["badge"] for a in all_apps}["incy"] == "рекомендуемый"


def _apps_json(monkeypatch, tmp_path, store: dict):
    p = tmp_path / "apps.json"
    p.write_text(json.dumps({
        "apps": {"incy": {"title": "INCY", "encoder": "incy", "store": store}},
        "os_layout": {"iOS": [{"app": "incy", "badge": ""}]},
    }), encoding="utf-8")
    monkeypatch.setattr(app_registry, "_APPS_JSON", str(p))


def test_store_groups_nesting_ios_mac_and_android(monkeypatch, tmp_path):
    _apps_json(monkeypatch, tmp_path, {
        "iOS": "https://apps.apple.com/incy",
        "Mac": "https://dl.example/incy.dmg",
        "Android": "https://play.google.com/incy",
        "APK": "https://dl.example/incy.apk",
        "Windows": "https://dl.example/incy.exe",
    })
    groups = app_registry.store_groups("incy")
    by = {g["group"]: g for g in groups}
    # Три группы, iOS/Mac и Android — с подменю (2 опции), Windows — одна.
    assert set(by) == {"ios_mac", "android", "windows"}
    assert [o["label"] for o in by["ios_mac"]["options"]] == ["App Store", "dmg"]
    assert [o["url"] for o in by["ios_mac"]["options"]] == [
        "https://apps.apple.com/incy", "https://dl.example/incy.dmg"]
    assert [o["label"] for o in by["android"]["options"]] == ["Google Play", "APK"]
    assert len(by["windows"]["options"]) == 1
    assert by["ios_mac"]["label"] == "iOS / Mac"


def test_store_groups_single_option_no_submenu(monkeypatch, tmp_path):
    _apps_json(monkeypatch, tmp_path, {"iOS": "https://apps.apple.com/incy"})
    groups = app_registry.store_groups("incy")
    assert len(groups) == 1
    assert groups[0]["group"] == "ios_mac"
    assert len(groups[0]["options"]) == 1       # только App Store → прямая ссылка
    assert groups[0]["options"][0]["label"] == "App Store"


def test_store_groups_case_insensitive_aliases(monkeypatch, tmp_path):
    # 'MacOS' и 'apk' в другом регистре должны попасть в dmg/APK-опции.
    _apps_json(monkeypatch, tmp_path, {
        "ios": "https://apps.apple.com/x",
        "MacOS": "https://dl/x.dmg",
        "android": "https://play/x",
        "apk": "https://dl/x.apk",
    })
    by = {g["group"]: g for g in app_registry.store_groups("incy")}
    assert by["ios_mac"]["options"][1]["label"] == "dmg"
    assert by["ios_mac"]["options"][1]["url"] == "https://dl/x.dmg"
    assert by["android"]["options"][1]["label"] == "APK"


def test_store_groups_empty_and_blank_skipped(monkeypatch, tmp_path):
    _apps_json(monkeypatch, tmp_path, {"iOS": "", "Android": "   ", "Windows": ""})
    assert app_registry.store_groups("incy") == []          # все пустые → ничего
    # неизвестного приложения тоже []
    assert app_registry.store_groups("ghost") == []


def test_store_groups_human_keys_nest(monkeypatch, tmp_path):
    """Реальные человекочитаемые ключи ('MacOS dmg', 'Android apk', 'App Store')
    классифицируются в нужный ВАРИАНТ и нестятся (а не плодят лишние кнопки)."""
    _apps_json(monkeypatch, tmp_path, {
        "iOS": "https://apps.apple.com/incy",
        "MacOS dmg": "https://dl/incy.dmg",
        "Android apk": "https://dl/incy.apk",
        "Windows": "https://dl/incy.exe",
    })
    by = {g["group"]: g for g in app_registry.store_groups("incy")}
    assert set(by) == {"ios_mac", "android", "windows"}          # ровно 3 группы, без мусора
    assert [o["label"] for o in by["ios_mac"]["options"]] == ["App Store", "dmg"]
    assert by["ios_mac"]["options"][1]["url"] == "https://dl/incy.dmg"
    # 'Android apk' → именно APK (не Google Play), один вариант
    assert [o["label"] for o in by["android"]["options"]] == ["APK"]
    assert by["android"]["options"][0]["url"] == "https://dl/incy.apk"


def test_store_groups_android_plain_is_googleplay(monkeypatch, tmp_path):
    # 'Android' без apk → Google Play; с 'Android apk' в придачу → оба варианта.
    _apps_json(monkeypatch, tmp_path, {
        "Android": "https://play/incy", "Android apk": "https://dl/incy.apk"})
    by = {g["group"]: g for g in app_registry.store_groups("incy")}
    assert [o["label"] for o in by["android"]["options"]] == ["Google Play", "APK"]


def test_store_groups_custom_key_own_group(monkeypatch, tmp_path):
    _apps_json(monkeypatch, tmp_path, {
        "iOS": "https://apps.apple.com/x", "Linux": "https://dl/x.AppImage"})
    groups = app_registry.store_groups("incy")
    by = {g["group"]: g for g in groups}
    assert "ios_mac" in by
    # кастомный ключ Linux → отдельная группа с одной опцией (не потерян)
    assert "linux" in by
    assert by["linux"]["options"][0]["url"] == "https://dl/x.AppImage"
    assert by["linux"]["label"] == "Linux"


def test_os_layout_sentinel_any_returns_all(monkeypatch, tmp_path):
    _no_file(monkeypatch, tmp_path)
    for sentinel in ("any", "all", "*", "ЛЮБАЯ", None):
        got = [a["app_id"] for a in app_registry.os_layout(sentinel)] if sentinel is not None \
            else None
        if sentinel is not None:
            assert got == ["incy", "happ", "v2raytun"], sentinel
    # None остаётся прежним фолбэком (iOS), НЕ «все» (обратная совместимость)
    assert [a["app_id"] for a in app_registry.os_layout(None)] == ["incy", "happ", "v2raytun"]
