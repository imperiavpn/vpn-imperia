"""Тесты роутов экрана выбора приложения — бридж `/app/{app}/{device_id}` и
`/api/applink`. Вызываем async-хендлеры напрямую с фейковым пулом (без БД, как
и весь CI). Крипто берём локальное (incy/выключенный happ) — без сети.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from api import web
from stores import sub_cache

DEV = "17f06500-f5e8-4143-8a70-2a4a62fc83e6"


class _FakeConn:
    def __init__(self, row):
        self._row = row

    async def fetchrow(self, query, *args):
        return self._row


class _FakeAcq:
    def __init__(self, conn):
        self._c = conn

    async def __aenter__(self):
        return self._c

    async def __aexit__(self, *a):
        return False


class _FakePool:
    def __init__(self, row):
        self._row = row

    def acquire(self):
        return _FakeAcq(_FakeConn(self._row))


def _set_db(monkeypatch, row):
    monkeypatch.setattr(sub_cache, "get_cached_applink", AsyncMock(return_value=None))
    monkeypatch.setattr(sub_cache, "set_cached_applink", AsyncMock())
    monkeypatch.setattr(web.app.state, "db", _FakePool(row), raising=False)


# ──────────── _applink_copy_page (чистая) ────────────
def test_applink_copy_page_escapes_and_contains_url():
    html = web._applink_copy_page("http://127.0.0.1:18010/sub/<x>&y")
    assert "Скопировать" in html
    assert "<x>" not in html          # экранировано
    assert "&lt;x&gt;" in html
    assert "&amp;y" in html


# ──────────── бридж /app/{app}/{device_id} ────────────
@pytest.mark.asyncio
async def test_bridge_incy_redirects_to_deeplink(monkeypatch):
    _set_db(monkeypatch, {"id": DEV, "os": "iOS"})
    resp = await web.app_link_bridge(None, "incy", DEV)
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("incy://crypt1/")


@pytest.mark.asyncio
async def test_bridge_device_not_found_404(monkeypatch):
    _set_db(monkeypatch, None)
    resp = await web.app_link_bridge(None, "incy", DEV)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_bridge_happ_fallback_shows_copy_page(monkeypatch):
    # crypt5 выключен → deeplink=None → страница «скопируйте ссылку», не 302.
    monkeypatch.setattr(web.config, "APP_LINK_HAPP_CRYPT5_ENABLED", False)
    _set_db(monkeypatch, {"id": DEV, "os": "iOS"})
    resp = await web.app_link_bridge(None, "happ", DEV)
    assert resp.status_code == 200
    assert "Скопир" in resp.body.decode()


# ──────────── /api/applink ────────────
@pytest.mark.asyncio
async def test_api_applink_returns_expected_shape(monkeypatch):
    async def _uid(request, token=""):
        return 42
    monkeypatch.setattr(web, "_user_id_from_request", _uid)
    _set_db(monkeypatch, {"id": DEV, "os": "iOS"})
    out = await web.api_applink(None, DEV, "incy", "")
    assert out["status"] == "ok"
    assert out["qr_payload"].startswith("incy://crypt1/")
    assert out["add_url"].endswith(f"/app/incy/{DEV}")
    assert out["encrypted"] is True
    assert "store_url" in out
    assert "deeplink" in out


@pytest.mark.asyncio
async def test_api_applink_foreign_device_404(monkeypatch):
    async def _uid(request, token=""):
        return 42
    monkeypatch.setattr(web, "_user_id_from_request", _uid)
    _set_db(monkeypatch, None)  # устройство не принадлежит юзеру → нет строки
    resp = await web.api_applink(None, DEV, "incy", "")
    assert getattr(resp, "status_code", None) == 404


@pytest.mark.asyncio
async def test_api_applink_unauthed_401(monkeypatch):
    async def _uid(request, token=""):
        return None
    monkeypatch.setattr(web, "_user_id_from_request", _uid)
    resp = await web.api_applink(None, DEV, "incy", "")
    assert getattr(resp, "status_code", None) == 401
