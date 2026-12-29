import asyncio
from unittest.mock import AsyncMock, patch
import aiohttp
import httpx
import pytest
from core import http_client, service_routes as routes
from bot.tg_session import RoutedSession
from stores import proxy_pool

def test_defaults():
    for key in ("bot","support","install-log","alerts","captcha","geo"):
        assert routes.default(key)=="master_proxy"
    assert routes.route("cloudflare")=="direct"
    for value in (False, None, "true", 1):
        with pytest.raises(ValueError,match="403"):
            routes.confirm("cloudflare","master_proxy",value)
    routes.confirm("cloudflare","master_proxy",True)
    assert routes.default("git")=="direct"


@pytest.mark.asyncio
async def test_generation_drain():
    nodes = [routes.Endpoint(2,i,"node.test","192.0.2.1","example","private-test") for i in (1,2)]
    session = RoutedSession("support")
    with patch.object(routes,"select",AsyncMock(side_effect=nodes)):
        async with session.lease() as first:
            assert isinstance(first._default_proxy_auth,aiohttp.BasicAuth)
            assert "private-test" not in repr(nodes[0])
            assert str(first._default_proxy)=="https://node.test:8888"
            async with session.lease() as new:
                assert not first.closed and first!=new
        assert first.closed and not new.closed
    await session.close()
    assert new.closed


@pytest.mark.asyncio
async def test_no_direct_fallback():
    with patch.object(routes,"select",AsyncMock(side_effect=httpx.ProxyError("empty"))), \
         patch.object(httpx,"AsyncClient") as cl:
        with pytest.raises(httpx.ProxyError):
            await http_client.RoutedClient("support").get("https://example.invalid")
        assert not cl.called
        session=RoutedSession("support")
        with pytest.raises(aiohttp.ClientConnectionError):
            async for chunk in session.stream_content("https://example.invalid"):
                assert not chunk
        assert session._session is None


@pytest.mark.asyncio
async def test_failed_get_only():
    nodes = [routes.Endpoint(i,i,"node.test","192.0.2.1","u","secret") for i in (1,2)]
    with patch.object(routes,"select",AsyncMock(side_effect=nodes)),patch.object(proxy_pool,"failed",AsyncMock()) as failed, \
         patch.object(httpx.AsyncClient,"request",AsyncMock(side_effect=[httpx.ConnectError(""),"ok"])) as request:
        assert await http_client.RoutedClient("support").get("https://example.invalid")=="ok"
        assert request.await_count==2 and failed.await_count==1
