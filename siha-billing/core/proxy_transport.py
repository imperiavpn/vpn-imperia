"""Short-lived, fixed-destination TLS CONNECT channels for Git and SMTP."""
import asyncio
import base64
import contextlib
import re
import smtplib
import socket
import ssl
import httpx
from core import service_routes


async def connect(node, host, port):
    if not re.fullmatch(r"[a-zA-Z0-9.-]+",host) or port not in (22,443,465,587):
        raise ValueError("Недопустимая цель прокси.")
    creds = base64.b64encode(f"{node.user}:{node.password}".encode())
    target = f"{host}:{port}".encode()
    writer = None
    try:
        async with asyncio.timeout(10):
            reader, writer = await asyncio.open_connection(node.domain,8888,ssl=ssl.create_default_context())
            writer.write(b"CONNECT "+target+b" HTTP/1.1\r\nHost: "+target+
                         b"\r\nProxy-Authorization: Basic "+creds+b"\r\n\r\n")
            await writer.drain()
            status = await reader.readuntil(b"\r\n\r\n")
            if status.split(b" ",2)[1]!=b'200':
                raise OSError()
            return reader,writer
    except Exception:
        if writer:
            writer.close()
        from stores import proxy_pool
        await proxy_pool.failed(node)
        raise httpx.ProxyError("Нет соединения через прокси мастера.") from None


async def pump(reader,writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


async def relay(local,remote):
    tasks = [asyncio.create_task(pump(local[0],remote[1])),asyncio.create_task(pump(remote[0],local[1]))]
    try:
        await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        local[1].close()
        remote[1].close()
        await asyncio.gather(*tasks,return_exceptions=True)


async def smtp(node, msg, options):
    host,port = options["hostname"],options["port"]
    remote = await connect(node,host,port)
    left,right = socket.socketpair()
    local = await asyncio.open_connection(sock=right)

    def send():
        class Channel(smtplib.SMTP):
            def _get_socket(self, *args):
                left.settimeout(options["timeout"])
                if port==465:
                    return ssl.create_default_context().wrap_socket(left,server_hostname=host)
                return left

        with Channel(host,port,timeout=options["timeout"]) as client:
            if port==587:
                client.starttls(context=ssl.create_default_context())
            if options.get("username"):
                client.login(options["username"],options["password"])
            client.send_message(msg)

    pipe = asyncio.create_task(relay(local,remote))
    try:
        await asyncio.to_thread(send)
    finally:
        left.close()
        pipe.cancel()
        await asyncio.gather(pipe,return_exceptions=True)


async def git(run, ssh):
    # git_account.execute runs in a worker thread or its own process. This loop
    # must not borrow a connection pool attached to the admin ASGI loop.
    from core import db
    from stores import master_proxies as registry
    c = await db.connect()
    try:
        row = await registry.active(c)
    finally:
        await c.close()
    if not row:
        raise ValueError("Нет активного прокси мастера.")
    node = service_routes.endpoint(row)
    tasks = set()

    async def accept(r,w):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            if not ssh:
                request = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"),5)
                if not request.startswith(b"CONNECT github.com:443 HTTP/1."):
                    return
            remote = await connect(node,"github.com",22 if ssh else 443)
            if not ssh:
                w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await relay((r,w),remote)
        except (OSError,ValueError,asyncio.IncompleteReadError,httpx.HTTPError):
            pass
        finally:
            w.close()
            tasks.discard(task)

    async with await asyncio.start_server(accept,"127.0.0.1",0) as listener:
        try:
            return await asyncio.to_thread(run,listener.sockets[0].getsockname()[1])
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
