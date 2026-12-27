from __future__ import annotations

import json

import api.web as w
from core import app_registry
from stores import landing_store


def _apps_json(monkeypatch, tmp_path, apps: dict):
    p = tmp_path / "apps.json"
    p.write_text(json.dumps({
        "apps": apps,
        "os_layout": {"iOS": [{"app": a, "badge": ""} for a in apps]},
    }), encoding="utf-8")
    monkeypatch.setattr(app_registry, "_APPS_JSON", str(p))


def test_landing_defaults_load():
    cfg = landing_store.load()
    assert isinstance(cfg, dict)
    assert "hero" in cfg and cfg["hero"].get("title_line1")
    assert cfg["faq"]["items"], "FAQ должен иметь вопросы по умолчанию"


def test_section_visible_default_true_and_hidden():
    assert landing_store.section_visible({"x": {}}, "x") is True
    assert landing_store.section_visible({"x": {"visible": False}}, "x") is False
    assert landing_store.section_visible({}, "missing") is False


def test_sections_html_respects_visibility():
    cfg = landing_store.load()
    html = w._landing_sections_html(cfg, [], [], "https://t.me/bot")
    assert "Три шага" in html                 # steps title present
    assert 'id="faq"' in html                 # faq section present
    # locations по умолчанию visible=false → секции нет
    assert 'id="locations"' not in html
    # включаем локации → появляется
    cfg2 = dict(cfg)
    cfg2["locations"] = {**cfg["locations"], "visible": True}
    html2 = w._landing_sections_html(cfg2, [], [], "https://t.me/bot")
    assert 'id="locations"' in html2


def test_apps_items_render_with_logo_and_links():
    cfg = landing_store.load()
    cfg = dict(cfg)
    cfg["apps"] = {"visible": True, "title": "Приложения", "items": [
        {"title": "HAPP", "image": "/media/landing/x.png",
         "link_ios": "https://apps.apple.com/happ", "link_android": "",
         "link_win": ""}]}
    html = w._landing_sections_html(cfg, [], [], "https://t.me/bot")
    assert "/media/landing/x.png" in html          # логотип карточки
    assert "https://apps.apple.com/happ" in html    # ссылка App Store
    assert "App Store" in html


def test_apps_item_app_id_uses_registry_links(monkeypatch, tmp_path):
    """Карточка лендинга с app_id → ссылки из apps.json (единый источник),
    ручные link_* игнорируются; задана и dmg → вложенный вариант."""
    _apps_json(monkeypatch, tmp_path, {
        "happ": {"title": "HAPP", "encoder": "happ", "store": {
            "iOS": "https://apps.apple.com/happ",
            "Mac": "https://dl.example/happ.dmg",
        }},
    })
    cfg = dict(landing_store.load())
    cfg["apps"] = {"visible": True, "title": "Приложения", "items": [
        {"title": "HAPP", "app_id": "happ",
         "link_ios": "https://IGNORED.example/manual"}]}
    html = w._landing_sections_html(cfg, [], w._landing_app_cards(), "https://t.me/bot")
    assert "https://apps.apple.com/happ" in html       # из apps.json
    assert "https://dl.example/happ.dmg" in html        # вложенный вариант dmg
    assert "dmg" in html
    assert "IGNORED" not in html                         # ручная ссылка не используется


def test_apps_item_title_automatch_uses_registry(monkeypatch, tmp_path):
    """Карточка БЕЗ app_id, но с названием, совпадающим с apps.json → ссылки из
    apps.json (единый источник без правки landing.json), ручные игнорируются."""
    _apps_json(monkeypatch, tmp_path, {
        "incy": {"title": "INCY", "encoder": "incy", "store": {
            "iOS": "https://apps.apple.com/incy-reg"}},
    })
    cfg = dict(landing_store.load())
    cfg["apps"] = {"visible": True, "title": "Приложения", "items": [
        {"title": "INCY", "link_ios": "https://MANUAL.example/incy"}]}
    html = w._landing_sections_html(cfg, [], w._landing_app_cards(), "https://t.me/bot")
    assert "https://apps.apple.com/incy-reg" in html      # из apps.json по названию
    assert "MANUAL" not in html


def test_apps_item_title_automatch_falls_back_to_manual_when_registry_empty(monkeypatch, tmp_path):
    """Название совпало, но в apps.json у приложения нет ссылок → ручные ссылки."""
    _apps_json(monkeypatch, tmp_path, {
        "incy": {"title": "INCY", "encoder": "incy", "store": {}},   # пусто
    })
    cfg = dict(landing_store.load())
    cfg["apps"] = {"visible": True, "title": "Приложения", "items": [
        {"title": "INCY", "link_ios": "https://MANUAL.example/incy"}]}
    html = w._landing_sections_html(cfg, [], w._landing_app_cards(), "https://t.me/bot")
    assert "https://MANUAL.example/incy" in html          # ручная ссылка сохранена


def test_apps_fallback_from_registry_groups(monkeypatch, tmp_path):
    """Без ручных items секция приложений строится из apps.json (группы)."""
    _apps_json(monkeypatch, tmp_path, {
        "incy": {"title": "INCY", "encoder": "incy", "store": {
            "Android": "https://play.google.com/incy",
            "APK": "https://dl.example/incy.apk",
        }},
    })
    cfg = dict(landing_store.load())
    cfg["apps"] = {"visible": True, "title": "Приложения"}   # без items
    html = w._landing_sections_html(cfg, [], w._landing_app_cards(), "https://t.me/bot")
    assert "INCY" in html
    assert "https://play.google.com/incy" in html
    assert "https://dl.example/incy.apk" in html
    assert "APK" in html


def test_pricing_item_uses_selected_plan_price():
    cfg = dict(landing_store.load())
    cfg["pricing"] = {"visible": True, "title": "Цены", "items": [
        {"plan_id": 7, "badge": "ХИТ", "title": "Мой тариф",
         "description": "круто", "features": ["A", "B"], "highlight": True}]}
    from core.subscriptions import Tier
    plans = [{"id": 7, "name": "Standard", "duration_days": 30,
              "tiers": [Tier(2, 30000), Tier(5, 60050)], "description": "d"}]
    html = w._landing_sections_html(cfg, plans, [], "https://t.me/bot")
    assert "30 дн. · 2 устр. — 300 ₽ / 5 устр. — 600,50 ₽" in html      # цена из выбранного тарифа
    assert "Мой тариф" in html
    assert "ХИТ" in html
    # несуществующий тариф → карточка пропускается (не падаем)
    cfg["pricing"]["items"] = [{"plan_id": 999}]
    html2 = w._landing_sections_html(cfg, plans, [], "https://t.me/bot")
    assert "Тарифы скоро появятся" in html2


def test_landing_shell_formats():
    cfg = landing_store.load()
    sections = w._landing_sections_html(cfg, [], w._landing_app_cards(), "https://t.me/bot")
    page = w._LANDING_SHELL.format(
        title_tag="t", favicon_links="", logo_css="", landing_css="",
        seo_head="", logo_html="<span>L</span>", logo_footer_html="<span>F</span>",
        bot_link="https://t.me/bot",
        sections=sections, auth_block="<div>auth {x}</div>",
        support_url="https://t.me/s", support_email="s@e.com",
        support_js="", ads_script="", landing_js="",
        # Ф2 виджет: значение со скобками в JS не должно ломать .format().
        support_widget="<div id='siha-sup-fab'>{js:1}</div>",
    )
    assert "<!DOCTYPE html>" in page
    assert "VPN Imperia" in page
    assert "auth {x}" in page  # auth_block вставлен как значение, скобки не парсятся
    assert "siha-sup-fab" in page and "{js:1}" in page  # виджет вставлен как значение
