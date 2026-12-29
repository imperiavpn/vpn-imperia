import httpx
import pytest
from unittest.mock import AsyncMock,patch
from core import http_client,service_routes
from stores import payments,proxy_pool


@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["lava","platega","bot"])
@pytest.mark.parametrize("error",[httpx.ConnectTimeout,httpx.ReadTimeout,httpx.ProxyError])
async def test_no_duplicate_posts(kind,error):
    node=service_routes.Endpoint(2,1,"node.test","192.0.2.1","user","private-test")
    with patch.object(service_routes,"select",AsyncMock(return_value=node)),patch.object(proxy_pool,"failed",AsyncMock()), \
         patch.object(httpx.AsyncClient,"request",AsyncMock(side_effect=error("private-test"))) as request:
        if kind=="bot":
            with pytest.raises(httpx.ProxyError) as err:
                await http_client.RoutedClient(kind).post("https://example.invalid")
            assert "private-test" not in str(err.value)
        else:
            result,exc,_=await payments._post_create("https://example.invalid",{},proxy=True,
                headers={"Test":"test"},raw="{}" if kind=="lava" else None)
            assert not result and isinstance(exc,httpx.ProxyError)
            assert "private-test" not in str(exc)
        assert request.await_count==1
