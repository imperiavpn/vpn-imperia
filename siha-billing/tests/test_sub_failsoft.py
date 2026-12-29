"""/sub на боевом НИКОГДА не должен отдавать 500 — любая необработанная ошибка
основного пути проваливается в fail-soft (последняя известная конфигурация:
Redis-кэш → БД key_string → stub). Тесты фиксируют контракт обёртки.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import Response

from api import web


@pytest.mark.asyncio
async def test_sub_wrapper_never_propagates_500(monkeypatch):
    # основной обработчик упал → обёртка НЕ пробрасывает, зовёт fail-soft.
    monkeypatch.setattr(web, "_get_subscription_impl",
                        AsyncMock(side_effect=RuntimeError("db blew up")))
    sentinel = Response(content="FALLBACK", media_type="text/plain")
    fs = AsyncMock(return_value=sentinel)
    monkeypatch.setattr(web, "_sub_failsoft_response", fs)

    from types import SimpleNamespace
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=object())))
    access = AsyncMock(return_value=None)
    monkeypatch.setattr(web.sub_cache, "term_access", access)
    resp = await web.get_subscription(request=request, device_id="dev-1")
    access.assert_awaited_once_with(request.app.state.db, "dev-1")

    assert resp is sentinel
    fs.assert_awaited_once()


@pytest.mark.asyncio
async def test_sub_wrapper_passthrough_when_ok(monkeypatch):
    # нормальный путь отработал → отдаём его ответ, fail-soft не трогаем.
    ok = Response(content="OK")
    monkeypatch.setattr(web, "_get_subscription_impl", AsyncMock(return_value=ok))
    fs = AsyncMock()
    monkeypatch.setattr(web, "_sub_failsoft_response", fs)

    from types import SimpleNamespace
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=object())))
    access = AsyncMock(return_value=None)
    monkeypatch.setattr(web.sub_cache, "term_access", access)
    resp = await web.get_subscription(request=request, device_id="d")
    access.assert_awaited_once_with(request.app.state.db, "d")

    assert resp is ok
    fs.assert_not_called()


@pytest.mark.asyncio
async def test_failsoft_serves_redis_cache_first(monkeypatch):
    # есть Redis-кэш → отдаём его (БД не трогаем).
    monkeypatch.setattr(web.sub_cache, "get_cached_response",
                        AsyncMock(return_value={"body": "CACHED_B64", "fmt": "plain",
                                                "announce": None, "happ_routing": None}))
    captured = {}

    async def _build(**kw):
        captured.update(kw)
        return Response(content=kw["content"])

    monkeypatch.setattr(web, "_build_sub_response", _build)

    resp = await web._sub_failsoft_response(object(), "dev-1")

    assert resp.status_code == 200
    assert captured["content"] == "CACHED_B64"
    assert captured["stopped"] is False


@pytest.mark.asyncio
async def test_failsoft_stub_when_nothing_available(monkeypatch):
    # ни кэша, ни key_string → stub, но это 200 (не 500).
    monkeypatch.setattr(web.sub_cache, "get_cached_response", AsyncMock(return_value=None))

    class _Conn:
        async def fetchval(self, *a, **k):
            return None

    class _Acq:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(web.app.state, "db",
                        type("DB", (), {"acquire": lambda self: _Acq()})(), raising=False)
    captured = {}

    async def _build(**kw):
        captured.update(kw)
        return Response(content=kw["content"])

    monkeypatch.setattr(web, "_build_sub_response", _build)

    resp = await web._sub_failsoft_response(object(), "dev-1")

    assert resp.status_code == 200
    assert captured["content"]  # непустой stub-body
