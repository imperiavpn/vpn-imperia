"""Access domain deployment. Never send credentials in command strings or audit data."""
import asyncio
import json
import logging
from core import audit_log, config, node_ssh
from stores import edge_cert, edge_dns, edge_domains as ed, edge_inventory as inv
from stores import node_orchestrator, server_store

log=logging.getLogger('edge')
CHECK='/.well-known/imperia-edge-check'


async def master(d,credentials,remove):
    reader,writer=await asyncio.open_unix_connection('/run/imperia-edge.sock')
    try:
        req=dict(name=d['name'],purpose=d['purpose'],cabinet=d.get('serve_lk'),
                 sub=(config.SUB_PATH or '').strip('/') or 'sub',remove=remove,**credentials)
        writer.write(json.dumps(req).encode()+b'\n')
        await writer.drain()
        if await asyncio.wait_for(reader.readline(),38)!=b'OK\n':
            raise ValueError('Мастер отклонил сертификат или конфигурацию nginx.')
    finally:
        writer.close()
        await writer.wait_closed()


def upstream(rows):
    for r in rows:
        if r['present'] and r['routed'] and r['outbound'] and ':' not in r['ip']:
            return r['ip']
    raise ValueError('Нет разрешённого исходящего IPv4 мастера. Проверьте маршрут и флаг «Исходящий».')


async def route(c,t,ip,*,servers=None):
    server = (servers.get(t['server_id']) if servers is not None
              else await server_store.get_server(c,t['server_id']))
    if not server or not server['is_active'] or not inv.public(server['host']):
        raise ValueError('Проверьте активность ноды и её IP.')
    result=await node_ssh.run(server,'edge-route',ip)
    if not result.ok:
        sid=t['server_id']
        reason=result.error or ''
        if 'edge_host_key' in reason or 'HostKey' in reason or 'ключ SSH ноды' in reason:
            raise ValueError(f'Нода #{sid} — ключ хоста не подтверждён или изменился. Нажмите «Ключ SSH» рядом с IP и сверьте отпечаток с консолью VPS.')
        if 'PermissionDenied' in reason:
            raise ValueError(f'Нода #{sid} — SSH отклонил ключ бэкенда. Проверьте установку агента.')
        if reason:
            raise ValueError(f'Нода #{sid} — SSH недоступен. Проверьте порт и ограничение подключений UFW.')
        raise ValueError(f'Нода #{sid} — агент не подтвердил прямой маршрут. Проверьте версию агента и prio 90.')
    if result.data.get('source')!=server['host']:
        raise ValueError(f"Нода #{t['server_id']} — нет прямого маршрута к мастеру с IP ноды. Проверьте адрес ноды и prio 90.")
    return server['host']


async def probe(name,target,source):
    ip=inv.public(target)
    if not ip:
        raise ValueError('Недопустимый IP цели.')
    literal='['+ip+']' if ':' in ip else ip
    process=await asyncio.create_subprocess_exec('/usr/bin/curl','-q','--noproxy','*','-fsS',
        '--max-time','10','--max-filesize','128','--resolve',f'{name}:443:{literal}',
        'https://'+name+CHECK,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
    try:
        out,_=await asyncio.wait_for(process.communicate(), timeout=12)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                log.debug("edge probe already exited ip=%s", ip)
            await process.wait()
        raise
    if process.returncode or not out.startswith(b'imperia-edge '):
        raise ValueError(f'TLS или ответ мастера через {ip} не подтверждён.')
    if source and out!=b'imperia-edge '+source.encode():
        raise ValueError(f'Мастер видит другой IP через {ip}. Возможен маршрут через бэк. DNS заблокирован.')


async def verify(c,d,targets,ip,*,servers=None):
    for t in targets:
        src = None
        if t.get('server_id'):
            src = await route(c,t,ip) if servers is None else await route(c,t,ip,servers=servers)
        await probe(d['name'],t['ip'],src)


async def deploy(c,d,rows,dry,remove):
    ip=upstream(rows) if not remove else ''
    nodes={t['server_id']:t for t in d['targets'] if t['server_id'] is not None}
    creds={} if remove else edge_cert.seal(edge_cert.root()/(edge_cert.safe_name(d['name'])+'.tls'))
    if not remove:
        for t in nodes.values():
            await route(c,t,ip)
        if not dry:
            await master(d,creds,False)
    results=[]
    for sid,t in nodes.items():
        r=await node_orchestrator.push_edge_site(sid,d['name'],purpose=d['purpose'],sub_path=config.SUB_PATH,
            master_addr=ip,cert_pem=creds.get('cert',''),key_pem=creds.get('key',''),dry_run=dry,
            remove=remove,serve_lk=d.get('serve_lk',False))
        if not r['ok']:
            raise ValueError(f'Не удалось применить настройки на ноде #{sid}. Проверьте агент и nginx.')
        results.append(dict(ip=t['ip'],server_id=sid,ok=True,data={'msg':'Проверено' if dry else 'Готово'}))
    if not dry:
        if remove:
            await master(d,{},True)
        else:
            await asyncio.sleep(1)
            await verify(c,d,inv.targets(d,rows),ip)
        await c.execute('UPDATE edge_domains SET edge_live=$2,bound_master=$3 WHERE id=$1',d['id'],not remove,ip)
    return dict(results=results,master_note='Проверка без изменений' if dry else 'Снято' if remove else 'TLS и маршрут проверены')


async def renew(c,d,rows,email):
    # Retry delivery of an already renewed certificate without repeated ACME orders.
    name=d['name']
    if not d.get('delivery_pending'):
        await edge_cert.issue(name,email)
        await c.execute("UPDATE edge_domains SET delivery_pending=true WHERE id=$1",d['id'])
    if d['edge_live']:
        await deploy(c,d,rows,False,False)
    await c.execute("""UPDATE edge_domains SET renew_after=now()+interval '55 days',
                       delivery_pending=false WHERE id=$1""",d['id'])


async def run(c,ident,op,dry=False,remove=False,actor='edge-timer'):
    if not await c.fetchval('SELECT pg_try_advisory_lock(192272,$1::integer)',ident):
        raise ValueError('Домен уже обрабатывается.')
    try:
        d=await ed.get_domain(c,ident)
        if not d or d['name']==config.MAIN_DOMAIN:
            raise ValueError('Проверьте домен. Главный домен мастера защищён.')
        name=edge_cert.safe_name(d['name'])
        state=await inv.sync(c)
        if state['warning']:
            raise ValueError(state['warning'])
        rows=state['items']
        targets=inv.targets(d,rows)
        output={}
        if op=='cert':
            email=await c.fetchval("SELECT settings->>'email' FROM node_preset WHERE id=1")
            if dry:
                await edge_cert.issue(name,email,True)
            else:
                await renew(c,d,rows,email)
            output=dict(result={'method':'Cloudflare DNS-01'},msg='Зона проверена' if dry else 'Сертификат выпущен')
        elif op=='deploy':
            output=await deploy(c,d,rows,dry,remove)
        elif op=='dns':
            if d['dns_provider']!='cloudflare':
                raise ValueError('Этот провайдер обслуживается вручную.')
            ips=[t['ip'] for t in targets]
            if not d.get('cname_target') and not ips and not (d['dns_live'] and (d['follow_master'] or d['targets'])):
                raise ValueError('Нет активных целей.')
            if not dry and not d.get('cname_target') and targets:
                if not d['edge_live']:
                    raise ValueError('Сначала раскатайте сертификат и прокси.')
                ip=upstream(rows)
                if d['bound_master']!=ip and any(t['server_id'] for t in targets):
                    raise ValueError('Адрес мастера изменён. Обновите маршруты и прокси на нодах.')
                await verify(c,d,targets,ip)
            result=await edge_dns.apply(d,ips,dry)
            if not dry:
                await c.execute('UPDATE edge_domains SET dns_pending=false,dns_live=true WHERE id=$1',ident)
            output=dict(result=result,msg='Предварительный план' if dry else 'DNS синхронизирован')
        if not dry:
            await c.execute("UPDATE edge_domains SET edge_warning='' WHERE id=$1",ident)
            await audit_log.log_action(c,actor,'edge_domain.'+op,target=name,details={'remove':remove})
        return dict(status='ok',**output)
    except Exception as exc:
        message=str(exc) if type(exc) is ValueError and not isinstance(exc,json.JSONDecodeError) else 'Ошибка обработки домена. Проверьте службы и маршрут.'
        if not dry:
            await c.execute('UPDATE edge_domains SET edge_warning=$2 WHERE id=$1',ident,message[:260])
        log.warning('edge operation %s #%d: %s',op,ident,type(exc).__name__)
        raise ValueError(message) from None
    finally:
        await c.execute('SELECT pg_advisory_unlock(192272,$1::integer)',ident)


async def tick(pool):
    async with pool.acquire() as c:
        if not await c.fetchval('SELECT pg_try_advisory_lock(192271,1)'):
            return
        try:
            state=await inv.sync(c)
            if state['warning']:
                return
            if not state['auto_dns']:
                return
            jobs=await c.fetch("""SELECT id FROM edge_domains WHERE enabled AND dns_pending
                AND dns_live AND dns_provider='cloudflare' AND coalesce(cname_target,'')=''""")
            for job in jobs:
                try:
                    await run(c,job['id'],'dns')
                except ValueError:
                    continue
        finally:
            await c.execute('SELECT pg_advisory_unlock(192271,1)')


async def monitor(pool):
    while True:
        try:
            await tick(pool)
        except Exception as exc:
            log.warning('edge timer: %s',type(exc).__name__)
        await asyncio.sleep(180)
