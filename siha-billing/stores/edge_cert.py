"""DNS-01 on the master. Certbot runs without privileges in a private tmpfs."""
import asyncio
import json
import os
import re
import hashlib
import sys
import tempfile
from pathlib import Path
from core import service_creds
from stores import edge_dns

def safe_name(name):
    if not re.fullmatch(r'(?=.{1,190}$)(?:[a-z0-9][a-z0-9-]{0,61}\.)+[a-z]{2,63}',name):
        raise ValueError('Проверьте имя домена.')
    return name


def root():
    p=Path(os.environ['IMPERIA_OWNER_DIR'])/'edge'
    p.mkdir(mode=0o700,exist_ok=True)
    return p


def seal(path,data=None):
    ref='svc-'+hashlib.sha256(path.name.encode()).hexdigest()[:32]+'.cred'
    if data is None:
        if not path.is_file():
            raise ValueError('Сначала выпустите сертификат DNS-01.')
        return json.loads(service_creds._run('decrypt',path.read_bytes(),'edge','tls',ref))
    raw=service_creds._run('encrypt',json.dumps(data).encode(),'edge','tls',ref)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(raw)
    os.replace(f.name,path)


async def hook():
    """Certbot gets only the private work directory, never owner or DB credentials."""
    folder = Path(os.environ["EDGE_WORK"])
    op = sys.argv[-1]
    reader, writer = await asyncio.open_unix_connection(str(folder/"dns.sock"))
    try:
        payload = [op, os.environ["CERTBOT_DOMAIN"], os.environ.get("CERTBOT_VALIDATION","")]
        writer.write(json.dumps(payload).encode()+b"\n")
        await writer.drain()
        if await asyncio.wait_for(reader.readline(), 80) != b"ok\n":
            raise ValueError("Ошибка DNS-01 Cloudflare.")
    finally:
        writer.close()
        await writer.wait_closed()
    if op == "auth":
        await asyncio.sleep(55)


def dns_handler(folder, name, cf, zone):
    # Both interactive issuance and timer renewal use the master's active route
    # at each request. The hook can only manage this one tagged challenge.
    endpoint = f"/zones/{zone}/dns_records"
    txt = "_acme-challenge."+name
    tag = "vpn-imperia:acme:"+folder.name

    async def serve(reader, writer):
        try:
            op, domain, validation = json.loads(await asyncio.wait_for(reader.readline(),5))
            if domain != name or op not in ("auth","clean"):
                raise ValueError("Invalid DNS hook")
            if op == "auth":
                if not re.fullmatch(r"[a-zA-Z0-9_-]{43}",validation):
                    raise ValueError("Invalid ACME value")
                await cf.request(endpoint,payload=dict(name=txt,type="TXT",ttl=60,
                                                       content=validation,comment=tag))
                (folder/"auth-ready").touch()
            elif (folder/"auth-ready").exists():
                for record in await cf.records(zone,txt):
                    if record.get("comment")==tag and record["type"]=="TXT" and record["name"]==txt:
                        await cf.request(endpoint+"/"+record["id"],method="DELETE")
            writer.write(b"ok\n")
        except Exception as exc:
            msg = str(exc) if isinstance(exc,ValueError) and str(exc).startswith("Cloudflare") else "Ошибка DNS-01 Cloudflare."
            if not (folder/"error").exists():
                (folder/"error").write_text(msg)
            writer.write(b"error\n")
        finally:
            writer.close()
            await writer.wait_closed()

    return serve


async def issue(name,email,dry=False):
    name=safe_name(name)
    if not email:
        raise ValueError('Укажите email Let’s Encrypt в пресете установки.')
    cf=await edge_dns.provider()
    zone = await cf.zone(name)
    if dry:
        return
    with tempfile.TemporaryDirectory(prefix='edge-',dir='/dev/shm') as tmp:
        folder=Path(tmp)
        account=root()/'acme.account'
        if account.exists():
            for rel,value in seal(account).items():
                dest=folder/rel
                if folder not in dest.resolve().parents:
                    raise ValueError('Недопустимый путь ACME.')
                dest.parent.mkdir(parents=True,exist_ok=True)
                dest.write_text(value)
        cmd=sys.executable+' -B -m stores.edge_cert '
        async with await asyncio.start_unix_server(dns_handler(folder,name,cf,zone),
                                                   str(folder/"dns.sock"),limit=2048):
            proc=await asyncio.create_subprocess_exec('/usr/bin/certbot','certonly','--non-interactive','--agree-tos',
                '--email',email,'--config-dir',tmp,'--work-dir',tmp+'/work','--logs-dir',tmp+'/logs',
                '--manual','--preferred-challenges','dns','--manual-auth-hook',cmd+'auth',
                '--manual-cleanup-hook',cmd+'clean','--cert-name',name,'-d',name,
                env={'PATH':'/usr/bin:/bin','EDGE_WORK':tmp,
                     'PYTHONPATH':str(Path(__file__).resolve().parents[1]),'LC_ALL':'C.UTF-8'},
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(proc.wait(),215)
            except BaseException:
                proc.kill()
                await proc.wait()
                raise
        files={str(f.relative_to(folder)):f.read_text() for f in (folder/'accounts').rglob('*.json')}
        if files:
            seal(account,files)
        if (folder/'error').exists():
            raise ValueError((folder/'error').read_text())
        if proc.returncode and not (folder/'auth-ready').exists():
            raise ValueError('Certbot не выполнил DNS-hook.')
        if proc.returncode:
            raise ValueError('Выпуск DNS-01 не завершён. Проверьте зону, CAA и распространение TXT.')
        live=folder/'live'/name
        seal(root()/(name+'.tls'),dict(cert=(live/'fullchain.pem').read_text(),key=(live/'privkey.pem').read_text()))


if __name__=='__main__':
    try:
        asyncio.run(hook())
    except Exception:
        sys.exit(1)
