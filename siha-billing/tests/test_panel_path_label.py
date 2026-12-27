"""Диагностика «почему таймауты при получении ссылок» (ноя-2026).

Мастер в РФ ходит к панели ноды на ОТДЕЛЬНЫЙ порт — его режет тот же ТСПУ, что порезал
IP платёжки. В «Проверить серверы» было только «Недоступен», без времени и без пути, и
понять причину было нельзя. Теперь проверка пишет время ответа и каким путём шла, а при
прямом порте подсказывает panel-over-443 (механизм уже есть: кнопка «proxy панели 443» +
`PANEL_PROXY_ENABLED`). Чистая функция — тест=бой.
"""
from __future__ import annotations

import pytest

from panel import xray_api

SRV_443 = {"host": "nl.x", "port": 2096, "panel_proxy_path": "s3cr3tpath"}
SRV_PLAIN = {"host": "nl.x", "port": 2096, "panel_proxy_path": ""}
SRV_NGINX = {"host": "nl.x", "port": 443, "panel_proxy_path": ""}   # панель за nginx ноды


def test_label_says_443_when_enabled_and_marked():
    assert xray_api.panel_path_label(SRV_443, True) == "через 443 (секретный путь)"


@pytest.mark.parametrize("flag", [True, False])
def test_port_443_is_already_the_good_path(flag):
    """Боевая конфигурация: панель изолирована за nginx ноды, карточка несёт 443 →
    panel-over-443 сверху НЕ нужен, и подсказывать его нельзя (ноя-2026)."""
    label = xray_api.panel_path_label(SRV_NGINX, flag)
    assert label == "через 443 (панель за nginx ноды)"
    assert "proxy панели" not in label


def test_label_warns_when_marked_but_flag_off():
    """Нода размечена кнопкой, а флаг забыли включить — самый обидный случай."""
    label = xray_api.panel_path_label(SRV_443, False)
    assert "прямой порт 2096" in label and "PANEL_PROXY_ENABLED выключен" in label


@pytest.mark.parametrize("flag", [True, False])
def test_label_hints_setup_when_not_marked(flag):
    label = xray_api.panel_path_label(SRV_PLAIN, flag)
    assert "прямой порт 2096" in label and "proxy панели 443" in label


def test_label_is_pure_and_does_not_touch_server(monkeypatch):
    before = dict(SRV_443)
    xray_api.panel_path_label(SRV_443, True)
    assert SRV_443 == before


@pytest.mark.asyncio
async def test_test_server_reports_time_and_path(monkeypatch):
    """Успешная проверка показывает мс и путь — владелец видит, какая нода тормозит."""
    class _Resp:
        status_code = 200

        def json(self):
            return {"success": True, "obj": [{"id": 1}, {"id": 2}]}

    class _Client:
        async def get(self, *a, **kw):
            return _Resp()

    async def fake_client():
        return _Client()

    async def fake_auth(client, server):
        return {"headers": {}}

    async def fake_mode(client, base_url, auth, server):
        return "v3.2"

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_detect_mode", fake_mode)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    from core import config
    monkeypatch.setattr(config, "PANEL_PROXY_ENABLED", True, raising=False)

    ok, msg = await xray_api.test_server(dict(SRV_443, scheme="https", base_path=""))
    assert ok is True
    assert "inbound'ов: 2" in msg and "мс" in msg and "через 443" in msg


@pytest.mark.asyncio
async def test_test_server_failure_reports_path(monkeypatch):
    """Таймаут прямого порта → в сообщении видно путь и подсказку (корень проблемы)."""
    import httpx

    class _Client:
        async def get(self, *a, **kw):
            raise httpx.ConnectTimeout("")

    async def fake_client():
        return _Client()

    async def fake_auth(client, server):
        return {"headers": {}}

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    from core import config
    monkeypatch.setattr(config, "PANEL_PROXY_ENABLED", False, raising=False)

    ok, msg = await xray_api.test_server(dict(SRV_PLAIN, scheme="https", base_path=""))
    assert ok is False
    assert "ConnectTimeout" in msg and "с ·" in msg and "proxy панели 443" in msg
