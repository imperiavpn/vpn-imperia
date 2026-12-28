"""OS inventory for access domains. Policy flags are independent of observed routes."""
import asyncio
import ipaddress
import json
import re
from core import audit_log, config
from stores import edge_domains as ed

SCHEMA = """
ALTER TABLE master_ips ADD COLUMN IF NOT EXISTS external boolean NOT NULL DEFAULT true;
ALTER TABLE master_ips ADD COLUMN IF NOT EXISTS present boolean NOT NULL DEFAULT false;
ALTER TABLE master_ips ADD COLUMN IF NOT EXISTS iface text NOT NULL DEFAULT '';
ALTER TABLE master_ips ADD COLUMN IF NOT EXISTS routed boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS edge_sync (
 id int primary key check(id=1), auto_new boolean not null default false,
 auto_dns boolean not null default false, revision bigint not null default 0,
 warning text not null default '', checked timestamptz);
INSERT INTO edge_sync(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS edge_review (
 server_id int primary key references servers(id) on delete cascade,
 reason text not null, changed timestamptz not null default now());
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS dns_pending boolean NOT NULL DEFAULT false;
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS edge_live boolean NOT NULL DEFAULT false;
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS dns_live boolean NOT NULL DEFAULT false;
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS edge_warning text NOT NULL DEFAULT '';
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS delivery_pending boolean NOT NULL DEFAULT false;
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS renew_after timestamptz;
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS bound_master text;
ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS follow_master boolean NOT NULL DEFAULT false;
"""
SKIP = re.compile(r'^(?:lo$|docker|veth|br-|tun|tap|wg|ipip|sit|gre|virbr|tailscale|zt|vxlan|cni|flannel)',re.I)


def public(raw):
    try:
        ip = ipaddress.ip_address(raw.strip())
        if (ip.is_global and not ip.is_multicast and not ip.is_reserved and not ip.is_link_local
                and not getattr(ip, 'ipv4_mapped', None) and '%' not in raw):
            return str(ip)
    except (ValueError, AttributeError):
        pass
    return ''


def inventory(links):
    found = {}
    for link in links:
        name = link['ifname']
        if SKIP.match(name) or 'LOOPBACK' in link.get('flags',[]) or link.get('operstate')=='DOWN':
            continue
        if link.get('link_type') in ('ipip','tunnel','tunnel6','sit','gre','none'):
            continue
        for a in link.get('addr_info',[]):
            addr = public(a.get('local'))
            if not addr or a.get('scope')!='global' or a.get('preferred_life_time')==0:
                continue
            if any(a.get(k) or k in a.get('flags',[]) for k in ('deprecated','tentative','dadfailed','temporary')):
                continue
            found[addr] = name
    return found


async def ip_json(*args, optional=False):
    proc = await asyncio.create_subprocess_exec('/usr/sbin/ip','-j',*args,
        stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
    try:
        out,_ = await asyncio.wait_for(proc.communicate(),5)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        if optional:
            return []
        raise ValueError("Не удалось прочитать интерфейсы")
    rows=json.loads(out)
    if not isinstance(rows,list):
        raise ValueError("Некорректный ответ ip")
    return rows


async def scan():
    links=await ip_json('addr','show','scope','global')
    found=inventory(links)
    routes=set()
    for flag,dst in (('-4','192.0.2.1'),('-6','2001:db8::1')):
        for row in await ip_json(flag,'route','get',dst,optional=True):
            addr=public(row.get('prefsrc') or row.get('src'))
            if addr in found and found[addr]==row.get('dev'):
                routes.add(addr)
    return found,routes


def active(rows):
    if not rows:
        return [s for s in ed.parse_ip_list(config.EDGE_MASTER_IPS) if public(s)]
    return [r['ip'] for r in rows if r['inbound'] and (r['present'] or r['external'])]


def merge(old,found,routes,auto,legacy):
    current={x['ip']:dict(x) for x in old}
    for ip in found:
        if ip not in current:
            current[ip]=dict(ip=ip,inbound=auto or (not old and ip in legacy),
                             outbound=ip in routes,external=False)
    for ip,r in current.items():
        r.update(iface=found.get(ip,''),present=ip in found,routed=ip in routes)
    return list(current.values())


async def state(c):
    settings=dict(await c.fetchrow("SELECT auto_new,auto_dns,revision,warning,checked FROM edge_sync WHERE id=1"))
    settings['reviews']=[dict(r) for r in await c.fetch("SELECT * FROM edge_review ORDER BY server_id")]
    settings['items']=[dict(r) for r in await c.fetch(
        "SELECT ip,inbound,outbound,external,present,routed,iface FROM master_ips ORDER BY created_at,ip")]
    return settings


def edits(rows,changes):
    if not isinstance(changes,list):
        raise ValueError('Нужен список IP.')
    result={}
    known={r['ip']:r for r in rows}
    for x in changes:
        ip=public(x.get('ip')) if isinstance(x,dict) else ''
        if not ip or ip in result or any(type(x.get(k))!=bool for k in ('inbound','outbound')):
            raise ValueError('Нужны уникальные публичные IPv4 или IPv6 и обе настройки IP.')
        result[ip]=dict(known.get(ip,dict(ip=ip,present=False,iface='',routed=False,external=True)),
                        inbound=x['inbound'],outbound=x['outbound'])
    if any(not r['external'] and r['ip'] not in result for r in rows):
        raise ValueError('Адрес интерфейса можно отключить. Обновите список.')
    return list(result.values())


async def sync(c,body=None,who='edge-timer'):
    async with c.transaction():
        await c.fetchval('SELECT id FROM edge_sync WHERE id=1 FOR UPDATE')
        before=await state(c)
        try:
            found,routes=await scan()
        except (ValueError,OSError,TimeoutError,KeyError,TypeError):
            await c.execute("UPDATE edge_sync SET warning='Интерфейсы недоступны. Реестр и DNS сохранены.'")
            if body is not None:
                raise ValueError('Интерфейсы недоступны. Изменения не сохранены.')
            return await state(c)
        old=before['items']
        legacy=ed.parse_ip_list(config.EDGE_MASTER_IPS)
        rows=merge(old,found,routes,before['auto_new'],legacy)
        if body is not None:
            if body.get('revision')!=before['revision'] or rows!=old:
                raise ValueError('Список изменился. Откройте настройки заново.')
            rows=edits(rows,body.get('ips'))
            if any(type(body.get(k))!=bool for k in ('auto_new','auto_dns')):
                raise ValueError('Проверьте параметры синхронизации.')
            await c.execute('UPDATE edge_sync SET auto_new=$1,auto_dns=$2',body['auto_new'],body['auto_dns'])
            await c.execute('DELETE FROM master_ips WHERE external AND NOT(ip=ANY($1::text[]))',[r['ip'] for r in rows])
        if rows!=old or body is not None:
            await c.executemany("""INSERT INTO master_ips(ip,inbound,outbound,external,present,routed,iface)
                VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(ip) DO UPDATE SET inbound=excluded.inbound,
                outbound=excluded.outbound,present=excluded.present,routed=excluded.routed,iface=excluded.iface""",
                [(x['ip'],x['inbound'],x['outbound'],x['external'],x['present'],x['routed'],x['iface']) for x in rows])
            await c.execute('UPDATE edge_sync SET revision=revision+1')
            prev={r['ip'] for r in old if r['routed']}
            current=active(rows)
            if set(current)!=set(active(old)) or (before['checked'] and prev!=routes):
                await c.execute("""UPDATE edge_domains SET dns_pending=true WHERE follow_master OR id IN
                    (SELECT domain_id FROM edge_domain_targets WHERE server_id IS NULL)""")
            if before['checked'] and prev!=routes:
                await c.execute("""INSERT INTO edge_review(server_id,reason)
                    SELECT s.id, concat_ws(' · ',CASE WHEN nullif(s.bek_host,'') IS NOT NULL THEN 'IPIP prio 90' END,
                    CASE WHEN proxy.used THEN '3proxy whitelist' END)
                    FROM servers s CROSS JOIN LATERAL (SELECT EXISTS(SELECT 1 FROM node_install i
                       WHERE i.proxy_used AND host(i.ip)=s.host) AS used) proxy
                    WHERE nullif(s.bek_host,'') IS NOT NULL OR proxy.used
                    ON CONFLICT(server_id) DO UPDATE SET reason=excluded.reason,changed=now()""")
            await audit_log.log_action(c,who,'master_ips.save' if body else 'master_ips.sync',
                details=dict(dns=current,interfaces=sorted(found),previous=sorted(prev),outgoing=sorted(routes),
                             disabled_out=[r['ip'] for r in rows if not r['outbound']]))
        await c.execute("UPDATE edge_sync SET warning='',checked=now()")
        return await state(c)


def targets(d,rows):
    """Expand automatic targets without ever adding the master to a node-only name."""
    eligible=set(active(rows))
    addresses={r['ip'] for r in rows}
    selected=[t for t in d['targets'] if t['server_id'] is not None or
              t['ip'] not in addresses or t['ip'] in eligible]
    seen={t['ip'] for t in selected}
    if d.get('follow_master'):
        selected.extend(dict(ip=ip,server_id=None) for ip in sorted(eligible-seen))
    return selected
