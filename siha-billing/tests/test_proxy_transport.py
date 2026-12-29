"""Exercise the actual aiogram adapter against a loopback TLS CONNECT proxy."""
import asyncio
import datetime as dt
import ipaddress
import os
import ssl
import pytest
import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec

def context(proxy):
    key=ec.generate_private_key(ec.SECP256R1())
    name=x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME,"localhost" if proxy else "127.0.0.1")])
    san=x509.DNSName('localhost') if proxy else x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    now=dt.datetime.now(dt.timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now-dt.timedelta(minutes=1)).not_valid_after(now+dt.timedelta(minutes=10))
          .add_extension(x509.SubjectAlternativeName([san]),False).sign(key,hashes.SHA256()))
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    crt=cert.public_bytes(serialization.Encoding.PEM)
    fd=os.memfd_create('tls-test')
    try:
        os.write(fd,crt+key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        ctx.load_cert_chain('/proc/self/fd/'+str(fd))
    finally: os.close(fd)
    return ctx,crt.decode()
async def origin(r,w):
    try:
        data=await r.readuntil(b'\r\n\r\n')
        assert b'proxy-authorization' not in data.lower()
        body=b'{"ok":true,"result":{"id":100,"is_bot":true,"first_name":"Mock"}}' if data.startswith(b'POST') else b'bytes'
        w.write(b'HTTP/1.1 200 OK\r\nContent-Length: '+str(len(body)).encode()+b'\r\nConnection: close\r\n\r\n'+body)
        await w.drain()
    finally: w.close()
async def pump(r,w):
    try:
        while d:=await r.read(4096):
            w.write(d)
            await w.drain()
    except Exception:pass
    finally:w.close()
@pytest.mark.skipif(not hasattr(os,"memfd_create"),reason="Linux test")
@pytest.mark.asyncio
async def test_native_https_proxy():
    pctx,ca=context(True)
    tctx,cb=context(False)
    client=ssl.create_default_context(cadata=ca+cb)
    assert client.check_hostname
    count=[]
    target=await asyncio.start_server(origin,'127.0.0.1',0,ssl=tctx)
    tp=target.sockets[0].getsockname()[1]
    async def proxy(r,w):
        data=await r.readuntil(b'\r\n\r\n')
        assert data.startswith(f'CONNECT 127.0.0.1:{tp} '.encode()) and b'proxy-authorization: basic ' in data.lower()
        count.append(True)
        rr,ww=await asyncio.open_connection('127.0.0.1',tp)
        w.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
        await asyncio.gather(pump(r,ww),pump(rr,w))
    px=await asyncio.start_server(proxy,'127.0.0.1',0,ssl=pctx)
    pp=px.sockets[0].getsockname()[1]
    target_url=f'https://127.0.0.1:{tp}/'
    from unittest.mock import patch,AsyncMock
    from types import SimpleNamespace
    from bot.tg_session import RoutedSession
    from aiogram.client.telegram import TelegramAPIServer
    from aiogram.methods import GetMe
    from aiogram import Bot
    session=RoutedSession("support",api=TelegramAPIServer.from_base(target_url.rstrip('/')))
    bot=Bot("123456:mock",session=session)
    import aiohttp.connector
    import aiohttp.client_reqrep
    first=SimpleNamespace(generation=1,user="test",password="mock",url=f"https://localhost:{pp}")
    second=SimpleNamespace(**dict(vars(first),generation=2))
    with patch.object(aiohttp.connector,"_SSL_CONTEXT_VERIFIED",client),patch("core.service_routes.select",AsyncMock(side_effect=[first,second])):
        try:
            assert (await bot(GetMe())).first_name=="Mock"
            old=session._session
            assert b''.join([d async for d in session.stream_content(target_url,chunk_size=2)])==b'bytes'
            assert old.closed and session._session is not old and len(count)==2
            print("native adapter: Bot.getMe + stream_content through authenticated HTTPS CONNECT; rotation passed")
        finally:await session.close()
    px.close();target.close()
    await asyncio.sleep(.1)

@pytest.mark.asyncio
async def test_git_transport():
    from unittest.mock import patch, AsyncMock
    from core import proxy_transport as pt
    from types import SimpleNamespace
    import socket

    async def echo(r,w):
        w.write(await r.readexactly(4))
        await w.drain()
        w.close()

    async with await asyncio.start_server(echo,"127.0.0.1",0) as listener:
        async def mock_connect(node,host,port):
            assert host=="github.com" and port in (22,443)
            return await asyncio.open_connection("127.0.0.1",listener.sockets[0].getsockname()[1])

        for ssh in (True,False):
            def run(port):
                with socket.create_connection(("127.0.0.1",port),timeout=4) as local:
                    if not ssh:
                        local.sendall(b"CONNECT github.com:443 HTTP/1.1\r\n\r\n")
                        assert local.recv(256).startswith(b"HTTP/1.1 200")
                    local.sendall(b"ping")
                    assert local.recv(4)==b"ping"
            with patch("core.db.connect",AsyncMock(return_value=SimpleNamespace(close=AsyncMock()))), \
                 patch("stores.master_proxies.active",AsyncMock(return_value={"id":1})), \
                 patch("core.service_routes.endpoint",return_value=object()),patch.object(pt,"connect",mock_connect):
                await pt.git(run,ssh)


@pytest.mark.asyncio
@pytest.mark.parametrize("port",[465,587])
async def test_smtp_tls(port):
    from unittest.mock import patch
    from email.message import EmailMessage
    from core import proxy_transport as pt
    tls,cert=context(True)
    client=ssl.create_default_context(cadata=cert)
    delivered=[]

    async def mail(r,w):
        w.write(b"220 loopback\r\n")
        while line:=await r.readline():
            verb=line.split()[0].lower()
            if verb in (b"ehlo",b"helo"):
                w.write(b"250-mock\r\n250 STARTTLS\r\n")
            elif verb==b"starttls":
                w.write(b"220 start\r\n")
                await w.start_tls(tls)
            elif verb==b"data":
                assert w.get_extra_info("ssl_object")
                w.write(b"354 go\r\n")
                delivered.append(await r.readuntil(b"\r\n.\r\n"))
                w.write(b"250 OK\r\n")
            elif verb==b"quit":
                w.write(b"221 bye\r\n")
                break
            else:
                w.write(b"250 OK\r\n")
        w.close()

    async with await asyncio.start_server(mail,"127.0.0.1",0,ssl=tls if port==465 else None) as listener:
        async def connect(node,host,number):
            assert number==port and host=="localhost"
            return await asyncio.open_connection("127.0.0.1",listener.sockets[0].getsockname()[1])
        message=EmailMessage()
        message["From"]="from@example.invalid"
        message["To"]="to@example.invalid"
        message.set_content("local test")
        with patch.object(pt,"connect",connect),patch.object(ssl,"create_default_context",return_value=client):
            await pt.smtp(object(),message,dict(hostname="localhost",port=port,timeout=4))
        assert len(delivered)==1
