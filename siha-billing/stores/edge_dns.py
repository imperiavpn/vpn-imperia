"""Only the master's active account may manage project-owned access records."""
import asyncio
import ipaddress
from core.node_cloudflare import Cloudflare, profile
import httpx

def public(ip):
    from stores.edge_inventory import public as address
    return address(ip)

TAG = 'vpn-imperia:edge:'
DENIED = 'Cloudflare 403. Проверьте фильтр нового исходящего IP мастера и права зоны. Записи сохранены.'


class Provider(Cloudflare):
    async def request(self,path,*,params=None,payload=None,method=None):
        try:
            async with httpx.AsyncClient(trust_env=False,follow_redirects=False,timeout=18,
                    transport=self.transport or httpx.AsyncHTTPTransport(local_address='0.0.0.0',trust_env=False)) as client:
                res=await client.request(method or ('GET' if payload is None else 'POST'),
                    'https://api.cloudflare.com/client/v4'+path,headers=self.headers,params=params,json=payload)
                if res.status_code==403:
                    raise PermissionError
                data=res.json()
        except PermissionError:
            raise ValueError(DENIED) from None
        except (httpx.HTTPError,ValueError):
            raise ValueError('Cloudflare недоступен. Проверьте соединение и DNS.') from None
        if not res.is_success or not data.get('success'):
            raise ValueError(f'Cloudflare HTTP {res.status_code}. Проверьте Zone:Zone:Read, DNS:Edit и конфликты записей.')
        return data

    async def zone(self,name):
        zones=await self.zones()
        choices=[k for k in zones if name==k or name.endswith('.'+k)]
        if not choices:
            raise ValueError('Домен вне активных зон аккаунта Cloudflare.')
        return zones[max(choices,key=len)]['id']


async def provider():
    return Provider(await asyncio.to_thread(profile,'cloudflare'))


def split(ips):
    result={'A':[],'AAAA':[]}
    for ip in ips:
        addr=public(ip)
        if not addr:
            raise ValueError('Для публикации нужен публичный адрес.')
        group=result['AAAA' if ipaddress.ip_address(addr).version==6 else 'A']
        if addr not in group:
            group.append(addr)
    return result


def plan(d,ips,records,remove=False):
    name=d['name']
    tag=TAG+str(d['id'])
    desired={} if remove else ({'CNAME':[d['cname_target']]} if d.get('cname_target') else split(ips))
    wanted={(kind,ip) for kind,values in desired.items() for ip in values}
    summary=dict(create=[],update=[],delete=[],unchanged=[])
    changes=dict(deletes=[],patches=[],posts=[])
    for r in records:
        kind=r['type']
        if r['name'].lower()!=name or kind not in ('A','AAAA','CNAME'):
            continue
        ip=public(r['content']) if kind!='CNAME' else r['content'].lower().rstrip('.')
        label=f'{kind} {ip}'
        if r.get('comment')!=tag:
            if remove:
                continue
            raise ValueError('Есть сторонняя DNS-запись этого имени. Операция отменена.')
        if (kind,ip) not in wanted:
            changes['deletes'].append({'id':r['id']})
            summary['delete'].append(label)
        else:
            wanted.remove((kind,ip))
            if bool(r.get('proxied'))!=bool(d['proxied']):
                changes['patches'].append(dict(id=r['id'],proxied=bool(d['proxied'])))
                summary['update'].append(label)
            else:
                summary['unchanged'].append(label)
    for kind,ip in sorted(wanted):
        changes['posts'].append(dict(type=kind,name=name,content=ip,ttl=1,proxied=bool(d['proxied']),comment=tag))
        summary['create'].append(f'{kind} {ip}')
    return summary,{k:v for k,v in changes.items() if v}


async def apply(d,ips,dry=True,remove=False):
    cf=await provider()
    zone=await cf.zone(d['name'])
    summary,changes=plan(d,ips,await cf.records(zone,d['name']),remove)
    if changes and not dry:
        await cf.request(f'/zones/{zone}/dns_records/batch',payload=changes)
    return dict(ok=True,plan=summary)
