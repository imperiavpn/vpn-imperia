"""Only the private worker fetches data. Public requests read a committed artifact."""
import asyncio
import hashlib
import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
import tempfile
from urllib.parse import urljoin,urlsplit

import httpx
from core import config
from core.http_client import RoutedClient
from stores.subscription_policy import domain

NAMES=("geoip.dat","geosite.dat")
MAX_BYTES=64*1024*1024
log=logging.getLogger(__name__)


def source_url(value, name):
    """Allow an HTTPS file URL, a release directory or a repository URL with {file}."""
    if name not in NAMES:
        raise ValueError("geo_filename")
    raw=value.strip().replace("{file}",name)
    if raw.endswith("/"):
        raw+=name
    return validate(raw)


def validate(raw, redirect=False):
    if (len(raw)>8192 or not raw.isascii() or any(ord(c)<33 or ord(c)==127 for c in raw)
            or "\\" in raw or "#" in raw or not raw.startswith("https://")):
        raise ValueError("geo_url")
    u=urlsplit(raw)
    if u.username is not None or not u.hostname or u.port not in (443,None) or not u.path:
        raise ValueError("geo_authority")
    host=domain(u.hostname)
    if u.netloc.lower() not in (host,host+":443") or (u.query and not redirect):
        raise ValueError("geo_credentials")
    return raw


async def pinned(url):
    host=urlsplit(url).hostname
    async with asyncio.timeout(5):
        items=await asyncio.get_running_loop().getaddrinfo(host,443,type=socket.SOCK_STREAM)
    ips=[ipaddress.ip_address(x[4][0]) for x in items]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved
                      or (ip.version==6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo)) for ip in ips):
        raise ValueError("geo_private")
    # The existing CONNECT helper accepts only IPv4 literals on port 443.
    ip=next((x for x in ips if x.version==4),None)
    if ip is None:
        raise ValueError("geo_no_ipv4")
    return str(ip)


def artifact(root, name, digest):
    if name not in NAMES or not re.fullmatch("[a-f0-9]{64}",digest):
        raise ValueError("geo_artifact")
    return Path(root)/digest/name


def valid_file(path, digest):
    if path.is_symlink() or not path.is_file() or not 1024<=path.stat().st_size<=MAX_BYTES:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()==digest


def install(path, data, digest):
    if not 1024<=len(data)<=MAX_BYTES or hashlib.sha256(data).hexdigest()!=digest:
        raise ValueError("geo_integrity")
    path.parent.mkdir(parents=True,exist_ok=True)
    for target,body in ((path,data),(path.with_name(path.name+".sha256"),(digest+"\n").encode())):
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as tmp:
            try:
                tmp.write(body)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name,target)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    fd=os.open(path.parent,os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def download(source, old=None, root=None):
    url=source_url(source["url"],source["name"])
    sha=source["sha256"]
    path=artifact(root or config.GEO_FILES_DIR,source["name"],sha)
    headers={}
    if (old and old["source_id"]==source["id"] and old["sha256"]==sha and old["etag"]
            and await asyncio.to_thread(valid_file,path,sha)):
        headers={"If-None-Match":old["etag"]}
    async with asyncio.timeout(65),RoutedClient("geo",override="master_proxy",timeout=30) as client:
        for i in range(5):
            ip=await pinned(url)
            status,meta,body=await client.pinned_get(url,ip,headers,MAX_BYTES)
            if status in (301,302,303,307,308):
                url=validate(urljoin(url,meta["location"]),redirect=True)
                continue
            if status==304 and headers:
                return old["size_bytes"],old["etag"]
            if status!=200:
                raise ValueError("geo_http_"+str(status))
            await asyncio.to_thread(install,path,body,sha)
            return len(body),meta.get("etag","")[:255]
    raise ValueError("geo_redirects")


async def sync(pool,name):
    sources=await pool.fetch("""SELECT g.*,b.policy_revision FROM geo_sources g
        JOIN billing_settings b ON b.id=1 WHERE name=$1 AND enabled AND b.geo_mode='server'
        ORDER BY priority,id""",name)
    old=await pool.fetchrow("SELECT * FROM geo_artifacts WHERE name=$1",name)
    for item in sources:
        try:
            size,etag=await download(item,old)
            async with pool.acquire() as c,c.transaction():
                if not await c.fetchval("""SELECT 1 FROM billing_settings WHERE id=1
                   AND policy_revision=$1 AND geo_mode='server' FOR SHARE""",item["policy_revision"]):
                    return False
                await c.execute("""INSERT INTO geo_artifacts(name,source_id,sha256,size_bytes,etag,updated_at,checked_at)
                    VALUES($1,$2,$3,$4,$5,now(),now()) ON CONFLICT(name) DO UPDATE SET
                    source_id=excluded.source_id,sha256=excluded.sha256,size_bytes=excluded.size_bytes,
                    etag=excluded.etag,checked_at=now(),updated_at=CASE WHEN geo_artifacts.sha256=excluded.sha256
                    THEN geo_artifacts.updated_at ELSE now() END""",name,item["id"],item["sha256"],size,etag)
                await c.execute("UPDATE geo_sources SET error=NULL,checked_at=now() WHERE id=$1",item["id"])
            return True
        except Exception as exc:
            code=str(exc) if isinstance(exc,ValueError) and re.fullmatch("geo_[a-z0-9_]+",str(exc)) else type(exc).__name__
            log.error("Geo file=%s source=%s cause=%s",name,item["id"],code)
            await pool.execute("UPDATE geo_sources SET error=$2,checked_at=now() WHERE id=$1",item["id"],code)
    return not sources


async def metadata(pool, name):
    async with asyncio.timeout(3):
        return await pool.fetchrow("""SELECT b.geo_mode,a.sha256,a.size_bytes,
            (SELECT url FROM geo_sources WHERE name=$1 AND enabled ORDER BY priority,id LIMIT 1) url,
            (SELECT sha256 FROM geo_sources WHERE name=$1 AND enabled ORDER BY priority,id LIMIT 1) expected
            FROM billing_settings b LEFT JOIN geo_artifacts a ON a.name=$1 WHERE b.id=1""",name)


def routing(profile,mode,releases,base):
    data=dict(profile or {})
    for name,key in zip(NAMES,("Geoipurl","Geositeurl")):
        data.pop(key,None)
        item=releases.get(name)
        if item:
            if mode=="direct" and item[0]:
                data[key]=source_url(item[0],name)
            elif mode=="server" and item[1] and base:
                data[key]=base.rstrip("/")+"/geo/"+name
    stamps=[v[2] for v in releases.values() if v[2]]
    if stamps:
        data["LastUpdated"]=str(int(max(stamps)))
    return data
