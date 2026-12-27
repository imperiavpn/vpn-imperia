"""Тесты раздачи гео-файлов (/geo/{name}) и серверного fetch с зеркала.

Хендлеры вызываем напрямую (без поднятия app/lifespan). Сеть мокаем через
подмену httpx.AsyncClient — реальных запросов нет.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from api import web


class _Req:
    """Минимальный stub Request: роуту /geo нужны только заголовки."""

    def __init__(self, headers: dict | None = None):
        self.headers = headers or {}


class _FakeResp:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self):  # noqa: D401 — заглушка httpx.Response
        return None


def _fake_client_factory(content: bytes | None = None, exc: Exception | None = None):
    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            if exc is not None:
                raise exc
            return _FakeResp(content if content is not None else b"")

    return _FakeClient


@pytest.mark.asyncio
async def test_geo_file_rejects_unknown_name():
    for name in ("evil.sh", "geoip.dat.sha512", "../.env", "business_settings.json"):
        resp = await web.geo_file(name, _Req())
        assert resp.status_code == 404, name


@pytest.mark.asyncio
async def test_geo_file_serves_local_file(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    (tmp_path / "geoip.dat").write_bytes(b"X" * 4096)
    resp = await web.geo_file("geoip.dat", _Req())
    # FileResponse — статус 200 и путь на наш файл
    assert isinstance(resp, web.FileResponse)
    assert resp.status_code == 200
    assert str(tmp_path / "geoip.dat") == resp.path


@pytest.mark.asyncio
async def test_geo_file_redirects_when_fetch_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)  # пусто
    monkeypatch.setattr(web, "_ensure_geo_file", AsyncMock(return_value=False))
    monkeypatch.setattr(web.config, "GEO_MIRROR_BASE", "https://mirror.example/base")
    resp = await web.geo_file("geosite.dat", _Req())
    assert resp.status_code == 307
    assert resp.headers["location"] == "https://mirror.example/base/geosite.dat"


@pytest.mark.asyncio
async def test_ensure_geo_file_downloads_and_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(content=b"D" * 2048))
    path = tmp_path / "geoip.dat"
    ok = await web._ensure_geo_file("geoip.dat", path)
    assert ok is True
    assert path.exists() and path.read_bytes() == b"D" * 2048


@pytest.mark.asyncio
async def test_ensure_geo_file_rejects_tiny_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(content=b"nope"))
    path = tmp_path / "geoip.dat"
    ok = await web._ensure_geo_file("geoip.dat", path)
    assert ok is False and not path.exists()


@pytest.mark.asyncio
async def test_ensure_geo_file_forwards_proxy(tmp_path, monkeypatch):
    """GEO_FETCH_PROXY (наш заграничный узел) прокидывается в httpx —
    критично, когда мастер в РФ и напрямую github/зеркало не достаёт."""
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    monkeypatch.setattr(web.config, "GEO_FETCH_PROXY", "http://u:p@node:8080")
    captured: dict = {}

    class _SpyClient:
        def __init__(self, *a, **k):
            captured.update(k)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return _FakeResp(b"Z" * 2048)

    monkeypatch.setattr(httpx, "AsyncClient", _SpyClient)
    ok = await web._ensure_geo_file("geoip.dat", tmp_path / "geoip.dat")
    assert ok is True
    assert captured.get("proxy") == "http://u:p@node:8080"


@pytest.mark.asyncio
async def test_ensure_geo_file_fail_soft_on_network_error(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    monkeypatch.setattr(
        httpx, "AsyncClient",
        _fake_client_factory(exc=httpx.ConnectError("boom")),
    )
    path = tmp_path / "geosite.dat"
    ok = await web._ensure_geo_file("geosite.dat", path)
    assert ok is False and not path.exists()


# ─── .sha256 + ETag: клиент не качает неизменившиеся базы, мастер не отдаёт ───
# INCY сначала тянет `<file>.sha256` (несколько байт) и при совпадении полный
# файл НЕ качает (docs/apps/incy/routing.md); у кого есть ETag — получает 304
# без тела. Раньше `.sha256` был вне белого списка (404), ETag не ставился, и
# каждое обновление баз означало 12-16 МБ на клиента и с нашего канала.
@pytest.mark.asyncio
async def test_geo_sha256_computed_once_and_cached(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    body = b"X" * 4096
    (tmp_path / "geoip.dat").write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    assert await web._geo_sha256(tmp_path / "geoip.dat") == digest
    # посчитали ОДИН раз и положили рядом — дальше читаем готовый файл
    assert (tmp_path / "geoip.dat.sha256").read_text().strip() == digest
    assert await web._geo_sha256(tmp_path / "geoip.dat") == digest


@pytest.mark.asyncio
async def test_geo_sha256_endpoint_serves_hex(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    body = b"Y" * 4096
    (tmp_path / "geosite.dat").write_bytes(body)
    resp = await web.geo_file("geosite.dat.sha256", _Req())
    assert resp.status_code == 200
    assert resp.body.decode().strip() == hashlib.sha256(body).hexdigest()
    assert resp.media_type == "text/plain"


@pytest.mark.asyncio
async def test_geo_etag_gives_304(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    body = b"Z" * 4096
    (tmp_path / "geoip.dat").write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    full = await web.geo_file("geoip.dat", _Req())
    assert full.headers["ETag"] == f'"{digest}"'
    again = await web.geo_file("geoip.dat", _Req({"if-none-match": f'"{digest}"'}))
    assert again.status_code == 304 and not again.body
    other = await web.geo_file("geoip.dat", _Req({"if-none-match": '"deadbeef"'}))
    assert isinstance(other, web.FileResponse)


@pytest.mark.asyncio
async def test_geo_sha256_404_when_file_missing(tmp_path, monkeypatch):
    """Базы ещё не скачаны: у зеркала .sha256 нет, поэтому 404, а не редирект —
    клиент молча откатится на сравнение LastUpdated."""
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    monkeypatch.setattr(web, "_ensure_geo_file", AsyncMock(return_value=False))
    resp = await web.geo_file("geoip.dat.sha256", _Req())
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_ensure_geo_file_writes_sha256_alongside(tmp_path, monkeypatch):
    """Авто-докачка с зеркала тоже кладёт .sha256 — иначе первый клиент
    получил бы файл без сигнала «вот его хеш»."""
    import hashlib
    monkeypatch.setattr(web, "_GEO_DIR", tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(content=b"Q" * 2048))
    ok = await web._ensure_geo_file("geoip.dat", tmp_path / "geoip.dat")
    assert ok is True
    assert (tmp_path / "geoip.dat.sha256").read_text().strip() == \
        hashlib.sha256(b"Q" * 2048).hexdigest()
