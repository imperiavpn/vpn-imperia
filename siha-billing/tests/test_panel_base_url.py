"""Тест чистой `xray_api.panel_base_url` — выбор прямого vs panel-over-443 пути к панели.

panel-over-443 (ноя-2026): прямой путь мастер→панель идёт на отдельный порт ноды (не 443)
по публичному интернету — на дальних нодах (US/FI из РФ) фильтруется → ConnectTimeout.
Если включён `PANEL_PROXY_ENABLED` И у сервера задан `panel_proxy_path` — ходим к панели
через nginx ноды на 443 по секретному пути (надёжный 443, тот же что VPN). Иначе — прямо
(байт-в-байт прежнее поведение, prod не затронут пока нода не размечена + флаг off).
"""
from panel import xray_api


def _srv(**kw):
    base = {"scheme": "https", "host": "1.2.3.4", "port": 2053, "base_path": "secret"}
    base.update(kw)
    return base


def test_direct_when_disabled():
    # Флаг off → прямой путь, даже если panel_proxy_path задан.
    s = _srv(panel_proxy_path="ppx123")
    assert xray_api.panel_base_url(s, False) == "https://1.2.3.4:2053/secret"


def test_direct_byte_for_byte_original():
    # Без proxy_path — ровно прежняя формула {scheme}://{host}:{port}/{base_path}.
    s = _srv(scheme="http", host="node.example", port=8080, base_path="xyz")
    assert xray_api.panel_base_url(s, True) == "http://node.example:8080/xyz"


def test_proxy_when_enabled_and_path_set():
    s = _srv(panel_proxy_path="ppx123")
    # 443 (PANEL_PROXY_PORT деф.), https всегда, secret-path + base_path.
    assert xray_api.panel_base_url(s, True) == "https://1.2.3.4:443/ppx123/secret"


def test_proxy_ignored_without_path():
    # Флаг on, но нода не размечена → прямой путь.
    s = _srv(panel_proxy_path=None)
    assert xray_api.panel_base_url(s, True) == "https://1.2.3.4:2053/secret"
    s2 = _srv(panel_proxy_path="")
    assert xray_api.panel_base_url(s2, True) == "https://1.2.3.4:2053/secret"


def test_strips_surrounding_slashes():
    s = _srv(panel_proxy_path="/ppx123/", base_path="/secret/")
    assert xray_api.panel_base_url(s, True) == "https://1.2.3.4:443/ppx123/secret"


def test_proxy_empty_base_path():
    # Пустой base_path (редко, но возможно) — трейлинг-слэш как в прямом варианте.
    s = _srv(panel_proxy_path="ppx", base_path="")
    assert xray_api.panel_base_url(s, True) == "https://1.2.3.4:443/ppx/"


def test_direct_empty_base_path_preserves_quirk():
    # Прямой путь с пустым base_path — трейлинг-слэш (как исходная формула).
    s = _srv(base_path="")
    assert xray_api.panel_base_url(s, False) == "https://1.2.3.4:2053/"


def test_custom_proxy_port(monkeypatch):
    from core import config
    monkeypatch.setattr(config, "PANEL_PROXY_PORT", 8443, raising=False)
    s = _srv(panel_proxy_path="ppx")
    assert xray_api.panel_base_url(s, True) == "https://1.2.3.4:8443/ppx/secret"
