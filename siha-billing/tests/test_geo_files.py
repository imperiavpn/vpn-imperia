"""Source priority, TLS pinning, immutable cache and both public distribution modes."""
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from api import web
from core import proxy_transport,service_routes
from stores import geo_files as g

pytestmark=pytest.mark.asyncio
DATA=b"Q"*2048
HASH=hashlib.sha256(DATA).hexdigest()
ITEM=dict(id=7,name="geoip.dat",url="https://geo.example.org/release/{file}",sha256=HASH)


@pytest.fixture()
def cached(tmp_path,monkeypatch):
    path=g.artifact(tmp_path,ITEM["name"],HASH)
    g.install(path,DATA,HASH)
    meta=dict(geo_mode="server",sha256=HASH,size_bytes=len(DATA),url=ITEM["url"],expected=HASH)
    monkeypatch.setattr(web,"_GEO_DIR",tmp_path)
    monkeypatch.setattr(g,"metadata",AsyncMock(return_value=meta))
    req=SimpleNamespace(headers={},app=SimpleNamespace(state=SimpleNamespace(db=None)))
    return path,req,meta


async def test_geo_file_rejects_unknown_name(cached):
    for name in ("evil.sh","geoip.dat.sha512","../.env","business_settings.json"):
        assert (await web.geo_file(name,cached[1])).status_code==404


async def test_geo_file_serves_local_file(cached):
    path,req,_=cached
    resp=await web.geo_file("geoip.dat",req)
    assert isinstance(resp,web.FileResponse) and resp.status_code==200 and resp.path==str(path)


async def test_only_direct_mode_redirects(cached):
    _,req,meta=cached
    meta["sha256"]=None
    assert (await web.geo_file("geoip.dat",req)).status_code==404
    meta["geo_mode"]="direct"
    reply=await web.geo_file("geoip.dat",req)
    assert reply.status_code==307 and reply.headers["location"]=="https://geo.example.org/release/geoip.dat"


async def test_geo_sha256_endpoint_serves_hex(cached):
    path,req,_=cached
    reply=await web.geo_file("geoip.dat.sha256",req)
    assert reply.status_code==200 and reply.media_type=="text/plain"
    assert reply.body.decode().strip()==hashlib.sha256(path.read_bytes()).hexdigest()


async def test_geo_sha256_404_when_file_missing(cached):
    _,req,meta=cached
    meta["sha256"]=None
    assert (await web.geo_file("geoip.dat.sha256",req)).status_code==404


async def test_geo_etag_gives_304(cached):
    _,req,_=cached
    full=await web.geo_file("geoip.dat",req)
    assert full.headers["etag"]=='"'+HASH+'"'
    req.headers["if-none-match"]=full.headers["etag"]
    reply=await web.geo_file("geoip.dat",req)
    assert reply.status_code==304 and not reply.body
    req.headers["if-none-match"]='"different"'
    assert isinstance(await web.geo_file("geoip.dat",req),web.FileResponse)


@pytest.fixture()
def provider(monkeypatch):
    request=AsyncMock(return_value=(200,{"etag":'"v1"'},DATA))
    monkeypatch.setattr(g,"pinned",AsyncMock(return_value="93.184.216.34"))
    monkeypatch.setattr(g.RoutedClient,"pinned_get",request)
    return request


async def test_ensure_geo_file_downloads_and_writes(provider,tmp_path):
    size,tag=await g.download(ITEM,root=tmp_path)
    assert size==len(DATA) and tag=='"v1"'
    assert g.artifact(tmp_path,"geoip.dat",HASH).read_bytes()==DATA
    provider.assert_awaited_once_with("https://geo.example.org/release/geoip.dat","93.184.216.34",{},g.MAX_BYTES)


async def test_ensure_geo_file_writes_sha256_alongside(provider,tmp_path):
    await g.download(ITEM,root=tmp_path)
    assert (tmp_path/HASH/"geoip.dat.sha256").read_text().strip()==HASH


async def test_geo_sha256_computed_once_and_cached(provider,cached,tmp_path):
    path,_,_=cached
    old=dict(source_id=7,etag='"abc"',size_bytes=len(DATA),sha256=HASH)
    provider.return_value=(304,{},b"")
    stat=path.stat()
    assert await g.download(ITEM,old,tmp_path)==(len(DATA),'"abc"')
    assert provider.call_args.args[2]=={"If-None-Match":'"abc"'}
    assert path.stat().st_ino==stat.st_ino
    path.write_bytes(b"X"*2048)
    with pytest.raises(ValueError):
        await g.download(ITEM,old,tmp_path)
    assert provider.call_args.args[2]=={}


async def test_ensure_geo_file_forwards_proxy(monkeypatch,tmp_path):
    node=object()
    select=AsyncMock(return_value=node)
    connect=AsyncMock(side_effect=httpx.ProxyError("offline"))
    monkeypatch.setattr(service_routes,"select",select)
    monkeypatch.setattr(proxy_transport,"connect",connect)
    monkeypatch.setattr(g,"pinned",AsyncMock(return_value="93.184.216.34"))
    with pytest.raises(httpx.ProxyError):
        await g.download(ITEM,root=tmp_path)
    select.assert_awaited_once_with("geo","master_proxy",connection=None)
    connect.assert_awaited_once_with(node,"93.184.216.34",443)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("data",[b"nope",b"D"*2048])
async def test_ensure_geo_file_rejects_tiny_payload_or_bad_sha(provider,cached,tmp_path,data):
    provider.return_value=(200,{},data)
    with pytest.raises(ValueError,match="integrity"):
        await g.download(ITEM,root=tmp_path)
    assert cached[0].read_bytes()==DATA


async def test_ensure_geo_file_fail_soft_on_network_error(provider,cached,tmp_path):
    provider.side_effect=httpx.ConnectError("boom")
    with pytest.raises(httpx.ConnectError):
        await g.download(ITEM,root=tmp_path)
    assert cached[0].read_bytes()==DATA


@pytest.mark.parametrize("url",["http://example.org/a","https://u:p@example.org/a","https://127.0.0.1/x",
     "https://[::1]/x","https://example.org:8080/a","https://example.org@bad.invalid/x"])
async def test_bad_redirect(provider,tmp_path,url):
    provider.return_value=(302,{"location":url},b"")
    with pytest.raises(ValueError):
        await g.download(ITEM,root=tmp_path)
    assert provider.await_count==1


@pytest.mark.parametrize("ip",["10.1.1.1","169.254.169.254","127.0.0.1","fd00::1","100.64.1.1","::ffff:127.0.0.1"])
async def test_mixed_private_dns(ip,monkeypatch):
    import asyncio
    monkeypatch.setattr(asyncio.get_running_loop(),"getaddrinfo",AsyncMock(return_value=[
        (0,0,0,0,("93.184.216.34",443)),(0,0,0,0,(ip,443))]))
    with pytest.raises(ValueError):
        await g.pinned("https://geo.example.org/file")


async def test_size_cap(monkeypatch,tmp_path):
    monkeypatch.setattr(g,"MAX_BYTES",1024)
    with pytest.raises(ValueError):
        g.install(tmp_path/"file",DATA,HASH)
    assert not (tmp_path/"file").exists()
