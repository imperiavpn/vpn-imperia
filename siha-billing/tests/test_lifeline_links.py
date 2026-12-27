"""Тест panel.xray_api.get_lifeline_links / build_lifeline_link — READ-ONLY сборка
ссылки СЛУЖЕБНОГО lifeline-клиента для paused/stopped JSON-подписок.

Боевые регрессы, которые закрывает:
1) lifeline перестал отдаваться paused/stopped: старый путь строил ссылку через
   `get_client_links_grouped` → `_eligible_inbounds`, а тот ПРЯЧЕТ lifeline-инбаунд →
   для самого lifeline-клиента было пусто. Фикс — отдельный read-only путь ТОЛЬКО из
   lifeline-инбаунда.
2) lifeline «показывался, но не работал» (нет пинга/ТГ): lifeline-инбаунд на ноде —
   VLESS+WS+`security=none` за unix-сокетом (TLS терминирует nginx на :443, см.
   node_orchestrator._lifeline_inbound_spec). И панельная подписка `/clients/links`, и
   ручной `_build_links` отдавали ссылку «как в инбаунде» — `security=none` на сокет/
   :10007 → клиент не коннектит. Фикс — `build_lifeline_link` строит СИНТЕТИЧЕСКУЮ
   VLESS+WS+**TLS** ссылку к публичному nginx (:443) строго из lifeline-инбаунда
   (утечки обычного доступа нет — обычные инбаунды не трогаем).
Сеть/панель мокаем.
"""
from __future__ import annotations

import json as _json
from urllib.parse import parse_qs, urlparse

import pytest

from core import config
from panel import xray_api

SRV = {"id": 5, "name": "nl", "host": "1.2.3.4"}


@pytest.fixture(autouse=True)
def no_database_templates(monkeypatch):
    monkeypatch.setattr(config, "SUB_TEMPLATE_CLIENT_STREAM_ENABLED", False)


def _inb_with_email(iid, remark, email, enable=True):
    return {"id": iid, "enable": enable, "remark": remark,
            "settings": _json.dumps({"clients": [{"email": email}]})}


def _ll_inb(iid=8, remark="lifeline", path="/api/lifeline", enable=True):
    """Lifeline-инбаунд как на ноде: VLESS+WS+security=none (nginx терминирует TLS)."""
    return {"id": iid, "enable": enable, "remark": remark,
            "streamSettings": _json.dumps({
                "network": "ws", "security": "none",
                "wsSettings": {"path": path, "headers": {}}})}


# ── _lifeline_email_smeared: детект утечки (email на чужом инбаунде) ──────────────
def test_lifeline_email_smeared_detects_foreign_inbound():
    ll_only = [_inb_with_email(8, "lifeline", "lifeline")]
    assert xray_api._lifeline_email_smeared(ll_only, "lifeline") is False  # только lifeline — ок
    smear = ll_only + [_inb_with_email(1, "🇳🇱 NL WS", "lifeline")]
    assert xray_api._lifeline_email_smeared(smear, "lifeline") is True     # размаз на обычный
    # выключенный обычный инбаунд с email — не сервится → не считаем размазом
    disabled = ll_only + [_inb_with_email(2, "NL", "lifeline", enable=False)]
    assert xray_api._lifeline_email_smeared(disabled, "lifeline") is False
    assert xray_api._lifeline_email_smeared(ll_only, "") is False          # нет email → False


def _wire(monkeypatch, inbounds):
    """Мокаем только сеть/резолв/конфиг — линк-билдер (build_lifeline_link) реальный."""
    async def fake_resolve(f):
        return [SRV]

    async def fake_client():
        return object()

    async def fake_auth(c, s):
        return {"headers": {}}

    async def fake_fetch(c, b, a, n):
        return inbounds

    async def fake_overrides():
        return {}

    monkeypatch.setattr(config, "LIFELINE_UUID", "LLUUID")
    monkeypatch.setattr(config, "LIFELINE_EMAIL", "lifeline")
    monkeypatch.setattr(xray_api, "_resolve_servers", fake_resolve)
    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "_fetch_inbounds", fake_fetch)
    monkeypatch.setattr(xray_api, "get_overrides_map", fake_overrides)


@pytest.mark.asyncio
async def test_lifeline_link_is_ws_tls_public_443(monkeypatch):
    """Ссылка строится как VLESS+WS+TLS к публичному nginx (:443), а НЕ ws+none@сокет —
    иначе клиент показывает подписку, но не коннектит (нет пинга/ТГ, боевой баг)."""
    _wire(monkeypatch, [{"id": 1, "enable": True, "remark": "NL WS"},   # обычный — игнор
                        _ll_inb(8, path="/api/lifeline")])
    server, links = await xray_api.get_lifeline_links(5)
    assert server is SRV
    assert len(links) == 1
    u = links[0]
    assert u.startswith("vless://LLUUID@1.2.3.4:443?")
    assert "security=tls" in u and "type=ws" in u
    assert "security=none" not in u
    q = parse_qs(urlparse(u).query)
    assert q["path"][0] == "/api/lifeline"     # path из wsSettings
    assert q["sni"][0] == "1.2.3.4"            # sni = публичный домен
    assert q["host"][0] == "1.2.3.4"           # ws host-заголовок


@pytest.mark.asyncio
async def test_lifeline_link_only_from_lifeline_inbound(monkeypatch):
    """Обычные инбаунды в lifeline-ссылку не попадают (нет утечки полного доступа)."""
    normal = {"id": 1, "enable": True, "remark": "NL WS",
              "streamSettings": _json.dumps({"network": "ws", "security": "none",
                                             "wsSettings": {"path": "/normal", "headers": {}}})}
    _wire(monkeypatch, [_ll_inb(8, path="/api/lifeline"), normal])
    server, links = await xray_api.get_lifeline_links(5)
    assert len(links) == 1
    assert "%2Fapi%2Flifeline" in links[0] or "/api/lifeline" in links[0]
    assert "normal" not in links[0]


@pytest.mark.asyncio
async def test_none_when_no_lifeline_inbound(monkeypatch):
    """На сервере нет lifeline-инбаунда → (None, []) (вызывающий отдаст обычный stub)."""
    _wire(monkeypatch, [{"id": 1, "enable": True, "remark": "🇳🇱 NL WS"}])
    server, links = await xray_api.get_lifeline_links(5)
    assert server is None and links == []


@pytest.mark.asyncio
async def test_disabled_lifeline_inbound_skipped(monkeypatch):
    """Выключенный lifeline-инбаунд не отдаём (enable=False) → (None, [])."""
    _wire(monkeypatch, [_ll_inb(8, enable=False)])
    server, links = await xray_api.get_lifeline_links(5)
    assert server is None and links == []


@pytest.mark.asyncio
async def test_none_when_uuid_unset(monkeypatch):
    """LIFELINE_UUID пуст → (None, []) без похода на панель."""
    _wire(monkeypatch, [_ll_inb(8)])
    monkeypatch.setattr(config, "LIFELINE_UUID", "")
    server, links = await xray_api.get_lifeline_links(5)
    assert server is None and links == []


# ═════════ build_lifeline_link — чистый билдер (тест=бой) ═════════


def test_build_lifeline_link_pure_tls():
    u = xray_api.build_lifeline_link("U", "lifeline", SRV, _ll_inb(8, path="/ll"), {})
    assert u and u.startswith("vless://U@1.2.3.4:443?")
    assert "security=tls" in u and "type=ws" in u


def test_build_lifeline_link_non_ws_returns_none():
    inb = {"id": 8, "remark": "lifeline",
           "streamSettings": _json.dumps({"network": "tcp", "security": "reality"})}
    assert xray_api.build_lifeline_link("U", "lifeline", SRV, inb, {}) is None


def test_build_lifeline_link_respects_override_host_port():
    ov = {(5, 8): {"host": "ll.example.com", "port": 8443, "url_params": {"fp": "safari"}}}
    u = xray_api.build_lifeline_link("U", "lifeline", SRV, _ll_inb(8, path="/ll"), ov)
    assert "@ll.example.com:8443?" in u
    assert "fp=safari" in u


# ═════════ _lifeline_diag_reason — почему paused/stopped падает на stub ═════════
# Чистая: по уже собранным фактам говорит, какой шаг lifeline не прошёл (для
# админ-превью подписки). Порядок шагов = как в _lifeline_sub.


def _reason(**kw):
    from api.web import _lifeline_diag_reason
    base = dict(enabled=True, has_uuid=True, sub_format="json", has_pool=True,
                has_conns=True, has_chosen=True, uris_count=1)
    base.update(kw)
    return _lifeline_diag_reason(**base)


def test_diag_reason_ok_when_all_present():
    assert _reason() == ""                     # все шаги прошли → lifeline строится


def test_diag_reason_flag_off():
    assert "SUB_LIFELINE_ENABLED" in _reason(enabled=False)


def test_diag_reason_no_uuid():
    assert "LIFELINE_UUID" in _reason(has_uuid=False)


def test_diag_reason_not_json():
    r = _reason(sub_format="plain")
    assert "json" in r.lower()


def test_diag_reason_no_pool():
    assert "lifeline-пул" in _reason(has_pool=False, has_conns=False, has_chosen=False)


def test_diag_reason_no_connections():
    assert "подключен" in _reason(has_conns=False, has_chosen=False).lower()


def test_diag_reason_no_links_names_server_and_marker():
    r = _reason(uris_count=0, sid=5, marker="lifeline")
    assert "id=5" in r and "маркер" in r.lower()
