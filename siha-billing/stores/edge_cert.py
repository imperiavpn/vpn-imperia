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
    folder=Path(os.environ['EDGE_WORK'])
    name=safe_name(os.environ['CERTBOT_DOMAIN'])
    txt='_acme-challenge.'+name
    cf=await edge_dns.provider()
    zid=await cf.zone(name)
    endpoint=f'/zones/{zid}/dns_records'
    tag='vpn-imperia:acme:'+folder.name
    if sys.argv[-1]=='clean':
        for r in await cf.records(zid,txt):
            if r.get('comment')==tag and r['type']=='TXT':
                await cf.request(endpoint+'/'+r['id'],method='DELETE')
        return
    await cf.request(endpoint,payload=dict(name=txt,type='TXT',ttl=60,
        content=os.environ['CERTBOT_VALIDATION'],comment=tag))
    (folder/'auth-ready').touch()
    await asyncio.sleep(55)


async def issue(name,email,dry=False):
    name=safe_name(name)
    if not email:
        raise ValueError('Укажите email Let’s Encrypt в пресете установки.')
    cf=await edge_dns.provider()
    await cf.zone(name)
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
        proc=await asyncio.create_subprocess_exec('/usr/bin/certbot','certonly','--non-interactive','--agree-tos',
            '--email',email,'--config-dir',tmp,'--work-dir',tmp+'/work','--logs-dir',tmp+'/logs',
            '--manual','--preferred-challenges','dns','--manual-auth-hook',cmd+'auth',
            '--manual-cleanup-hook',cmd+'clean','--cert-name',name,'-d',name,
            env={'PATH':'/usr/bin:/bin','EDGE_WORK':tmp,'IMPERIA_OWNER_DIR':os.environ['IMPERIA_OWNER_DIR'],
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
    except Exception as exc:
        msg=str(exc) if isinstance(exc,ValueError) and str(exc).startswith('Cloudflare') else 'Ошибка DNS-01 Cloudflare.'
        (Path(os.environ['EDGE_WORK'])/'error').write_text(msg)
        sys.exit(1)
