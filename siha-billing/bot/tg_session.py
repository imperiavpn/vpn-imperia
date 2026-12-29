"""Native Telegram HTTPS proxy session. A generation change drains the old connector."""
import asyncio
from contextlib import asynccontextmanager
import aiohttp
import httpx
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from core import service_routes
from stores import proxy_pool


class RoutedSession(AiohttpSession):
    def __init__(self, kind, **kwargs):
        super().__init__(**kwargs)
        self.kind = kind
        self._active = None
        self._users = {}
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def lease(self):
        async with self._lock:
            try:
                node = await service_routes.select(self.kind)
            except Exception:
                old = self._session
                self._session = self._active = None
                if old and not self._users.get(old):
                    await old.close()
                raise
            if self._session is None or self._session.closed or node != self._active:
                old = self._session
                options = {}
                if node:
                    options.update(proxy=node.url, proxy_auth=aiohttp.BasicAuth(node.user,node.password))
                self._session = aiohttp.ClientSession(trust_env=False, **options)
                self._active = node
                if old and not self._users.get(old):
                    await old.close()
            session = self._session
            self._users[session] = self._users.get(session,0)+1
        try:
            yield session
        except (aiohttp.ClientConnectionError, aiohttp.ClientHttpProxyError, TimeoutError):
            await proxy_pool.failed(node)
            raise
        finally:
            self._users[session] -= 1
            if not self._users[session]:
                self._users.pop(session)
                if session is not self._session:
                    await session.close()

    async def close(self):
        async with self._lock:
            sessions = set(self._users)
            if self._session:
                sessions.add(self._session)
            self._session = self._active = None
            await asyncio.gather(*(s.close() for s in sessions))

    async def make_request(self, bot, method, timeout=None):
        url = self.api.api_url(token=bot.token,method=method.__api_method__)
        try:
            async with self.lease() as session:
                async with session.post(url,data=self.build_form_data(bot=bot,method=method),
                                        timeout=self.timeout if timeout is None else timeout,
                                        allow_redirects=False) as response:
                    body = await response.text()
        except (aiohttp.ClientError, httpx.HTTPError, TimeoutError, OSError):
            raise TelegramNetworkError(method=method,message="Telegram connection unavailable") from None
        return self.check_response(bot=bot,method=method,status_code=response.status,content=body).result

    async def stream_content(self,url,headers=None,timeout=30,chunk_size=65536,raise_for_status=True):
        try:
            async with self.lease() as session:
                async with session.get(url,headers=headers,timeout=timeout,allow_redirects=False,
                                       raise_for_status=raise_for_status) as response:
                    async for chunk in response.content.iter_chunked(chunk_size):
                        yield chunk
        except (aiohttp.ClientError,httpx.HTTPError,TimeoutError,OSError):
            raise aiohttp.ClientConnectionError("Telegram download unavailable") from None


async def make_bot(token: str, *, kind="bot"):
    from aiogram import Bot
    return Bot(token=token, session=RoutedSession(kind))
