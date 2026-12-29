"""Sprint 1.A.8: singleton httpx.AsyncClient для xray-операций.

Прежде каждый xray-вызов открывал новый AsyncClient (async with ...):
  • TCP handshake на каждый запрос (~50-100ms)
  • TLS handshake (~100-200ms если без сессии)
  • Нет переиспользования connection pool

С singleton:
  • Один AsyncClient на жизнь процесса
  • Keep-alive connections, переиспользуемые между запросами
  • Реальный выигрыш: ~150-300ms → ~10-30ms на типичный запрос
  • На update_device_key (~7 запросов к нескольким панелям) экономия
    1-2 секунды в типичном случае.

Lifecycle:
  • Создаётся лениво при первом get()
  • Никогда явно не закрывается — процесс умирает, OS освобождает.
  • Workers/uvicorn-multi-worker: каждый процесс имеет свой client.

Connection pool:
  • max_connections=100, max_keepalive=20.
  • Достаточно для 3-5 серверов × ~10 одновременных запросов.
  • keepalive_expiry поднят до XRAY_KEEPALIVE_EXPIRY_SEC (деф. 30с) вместо
    httpx-дефолта 5с: idle-соединение к дальней панели иначе умирало за 5с и
    каждый /sub платил свежий TCP+TLS handshake (→ ConnectTimeout на RU→US/FI).

verify=False остался как был — все xray-панели у нас на self-signed.
Если когда-нибудь поднимем нормальные TLS (Sprint 1.B + Let's Encrypt
на каждой панели) — поменяем здесь.
"""

import logging

import httpx



log = logging.getLogger("http_client")

_xray_client: httpx.AsyncClient | None = None


async def get_xray_client() -> httpx.AsyncClient:
    """Singleton AsyncClient для xray-панелей. Lazy-init.

    Внимание: НЕ оборачивай вызов в `async with`! Client живёт всю
    жизнь процесса; async with закроет connection pool, и следующее
    обращение упадёт с «client is closed».

    Использовать так:
        client = await get_xray_client()
        resp = await client.get(url, **auth_kwargs)
    """
    global _xray_client
    if _xray_client is None or _xray_client.is_closed:
        # keepalive_expiry: httpx-дефолт 5с (idle-соединение к панели живёт 5с).
        # /sub одного устройства приходит раз в минуты → при дефолте каждый запрос
        # заново делает TCP+TLS к дальней ноде (на лоссовом RU→US/FI пути → ConnectTimeout).
        # Поднимаем (config, деф. 30с) — переживает паузу внутри одного веера и
        # провижн-пачки, не превышает nginx keepalive_timeout ноды. См. config.py.
        from core import config
        _ka = float(getattr(config, "XRAY_KEEPALIVE_EXPIRY_SEC", 30) or 30)
        _xray_client = httpx.AsyncClient(
            verify=False,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20,
                                keepalive_expiry=_ka),
            # Per-request timeout всегда override'ится в xray_api через
            # timeout=HTTP_TIMEOUT, но дефолт ставим разумный на случай
            # если кто-то забудет.
            timeout=10.0,
        )
        log.info("xray HTTP client initialised (singleton)")
    return _xray_client


async def close_xray_client() -> None:
    """Закрыть singleton (для тестов / graceful shutdown). В проде не
    обязательно — процесс просто умирает и OS освобождает соединения."""
    global _xray_client
    if _xray_client is not None and not _xray_client.is_closed:
        await _xray_client.aclose()
        log.info("xray HTTP client closed")
    _xray_client = None


# Resolve at request time, including on long-lived broadcast clients.
class RoutedClient:
    def __init__(self, kind, *, override=None, direct_address=None, connection=None, **options):
        self.connection = connection
        self.direct_address = direct_address
        self.kind, self.override, self.options = kind, override, options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def request(self, method, url, **kwargs):
        from core import service_routes
        from stores import proxy_pool
        kind = "cloudflare" if httpx.URL(url).host=="api.cloudflare.com" else self.kind
        previous = None
        for attempt in range(2):
            node = await service_routes.select(kind,self.override,connection=self.connection)
            if attempt and (node is None or node == previous):
                raise httpx.ProxyError("Нет альтернативного прокси мастера.")
            try:
                options = self.options.copy()
                if node is not None:
                    # An explicit transport can bypass proxy mounts. Never mix them.
                    options.pop("transport", None)
                    options["proxy"] = node.proxy()
                elif self.direct_address and not options.get("transport"):
                    options["transport"] = httpx.AsyncHTTPTransport(
                        local_address=self.direct_address, trust_env=False)
                async with httpx.AsyncClient(trust_env=False, **options) as client:
                    return await client.request(method,url,**kwargs)
            except (httpx.NetworkError,httpx.ProxyError,httpx.TimeoutException,httpx.RemoteProtocolError):
                if node is None:
                    raise
                await proxy_pool.failed(node, connection=self.connection)
                if attempt or method not in ("GET","HEAD"):
                    raise httpx.ProxyError("Ошибка запроса через прокси мастера.") from None
                previous = node

    async def pinned_get(self, url, address, headers, limit):
        """Geo only. CONNECT uses the verified IP, TLS and Host use the original DNS name.

        HTTPX's HTTPS proxy transport uses the CONNECT target for SNI. Use the
        existing TLS CONNECT channel to keep identity separate from resolution.
        """
        from core import proxy_transport, service_routes
        import asyncio
        import ipaddress
        import ssl
        import h11
        if self.kind!="geo" or self.override!="master_proxy":
            raise ValueError("geo_proxy_required")
        u=httpx.URL(url)
        ip=ipaddress.IPv4Address(address)
        if not ip.is_global or ip.is_multicast or u.scheme!="https" or u.port or u.userinfo:
            raise ValueError("geo_destination")
        async with asyncio.timeout(self.options.get("timeout",30)):
            node=await service_routes.select(self.kind,self.override,connection=self.connection)
            if not node:
                raise httpx.ProxyError("geo_proxy_unavailable")
            reader,writer=await proxy_transport.connect(node,str(ip),443)
            try:
                context=await asyncio.to_thread(ssl.create_default_context)
                await writer.start_tls(context,server_hostname=u.host,ssl_handshake_timeout=8)
                wire=h11.Connection(h11.CLIENT,max_incomplete_event_size=32768)
                req=h11.Request(method="GET",target=u.raw_path,headers=list({
                    "Host":u.raw_host,"Connection":"close","Accept-Encoding":"identity",
                    "User-Agent":"GeoSync/1",**headers}.items()))
                writer.write(wire.send(req)+wire.send(h11.EndOfMessage()))
                await writer.drain()
                data=bytearray()
                while True:
                    event=wire.next_event()
                    if event is h11.NEED_DATA:
                        wire.receive_data(await reader.read(65536))
                    elif isinstance(event,h11.Response):
                        status=event.status_code
                        meta=httpx.Headers(event.headers)
                        if status!=200:
                            return status,meta,b""
                        if meta.get("content-encoding","identity")!="identity":
                            raise ValueError("geo_encoding")
                        if int(meta.get("content-length",0))>limit:
                            raise ValueError("geo_too_large")
                    elif isinstance(event,h11.Data):
                        if len(data)+len(event.data)>limit:
                            raise ValueError("geo_too_large")
                        data.extend(event.data)
                    elif isinstance(event,h11.EndOfMessage):
                        return status,meta,bytes(data)
                    elif not isinstance(event,h11.InformationalResponse):
                        raise ValueError("geo_invalid_response")
            finally:
                writer.close()

    async def get(self,url,**kwargs):
        return await self.request("GET",url,**kwargs)

    async def post(self,url,**kwargs):
        return await self.request("POST",url,**kwargs)

    async def patch(self,url,**kwargs):
        return await self.request("PATCH",url,**kwargs)

    async def delete(self,url,**kwargs):
        return await self.request("DELETE",url,**kwargs)


async def get_external_client(kind="cloudflare"):
    return RoutedClient(kind, timeout=20.0)


async def close_external_client():
    pass


async def close_via_proxy_clients():
    pass
