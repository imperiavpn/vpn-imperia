#!/usr/bin/python3 -I
"""Root-owned systemd socket handler. No shell, paths or nginx fragments from callers."""
import fcntl
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CONF=Path('/etc/nginx/conf.d')
STORE=Path('/var/lib/imperia-edge')
RUN=Path('/run/imperia-edge')


def run(*args,raw=None):
    return subprocess.run(args,input=raw,capture_output=True,check=True,timeout=12).stdout


def write(path,data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as t:
        t.write(data)
    os.replace(t.name,path)


TRUST=STORE/'realip.inc'


def realip(data):
    ips=data['trusted']
    if not isinstance(ips,list) or len(ips)>4096:
        raise ValueError
    parsed=set()
    for raw in ips:
        ip=ipaddress.ip_address(raw)
        if not isinstance(raw,str) or not ip.is_global or ip.is_multicast or ip.is_reserved or '%' in raw:
            raise ValueError
        parsed.add(str(ip))
    content=('real_ip_header X-Real-IP;\nreal_ip_recursive off;\n'+
             ''.join('set_real_ip_from '+ip+';\n' for ip in sorted(parsed))).encode()
    old=TRUST.read_bytes() if TRUST.exists() else None
    if data.get('dry'):
        return 'CHANGED' if old!=content else 'SAME'
    try:
        if old!=content:
            write(TRUST,content)
        run('/usr/sbin/nginx','-t')
        if old!=content:
            run('/usr/bin/systemctl','reload','nginx')
    except BaseException:
        write(TRUST,old)
        raise
    return 'CHANGED' if old!=content else 'SAME'


def render(name,data):
    purpose=data['purpose']
    if purpose not in ('site','tg_app','sub','cdn'):
        raise ValueError
    sub=data.get('sub') or 'sub'
    if not re.fullmatch('[a-zA-Z0-9_-]{1,64}',sub):
        raise ValueError
    block=f"""server {{
 listen 443 ssl;
 listen [::]:443 ssl;
 server_name {name};
 ssl_certificate {RUN}/{name}.crt;
 ssl_certificate_key {RUN}/{name}.key;
 include {TRUST};
 location = /.well-known/imperia-edge-check {{
    default_type text/plain;
    add_header Cache-Control no-store;
    return 200 "imperia-edge $realip_remote_addr";
 }}
 location ~ "^/appaz-deploy/([a-f0-9]{{16,64}})/(bootstrap[.]sh|appaz-vpn[.]tar[.]gz(?:[.]sha256)?|backend_node_key[.]pub)$" {{
    alias /var/www/imperia-base/$1/$2;
    limit_except GET {{ deny all; }}
    access_log off;
    log_not_found off;
    error_log /dev/null emerg;
    disable_symlinks on;
    add_header Cache-Control no-store always;
    default_type application/octet-stream;
 }}
 location ~* ^/appaz-deploy(?:/|$) {{ access_log off; return 404; }}
 include /etc/nginx/snippets/imperia-install.conf;
 location ~ ^/api/node/(?:token-auth|enroll-bek|egress-pubkey|server-flags)$ {{
    limit_except GET POST {{ deny all; }}
    error_log /dev/null emerg;
    limit_req zone=imperia_enroll burst=18 nodelay;
    limit_req_status 429;
    client_max_body_size 64k;
    client_body_buffer_size 64k;
    access_log off;
    proxy_pass http://127.0.0.1:18020;
    proxy_set_header Host {os.environ['EDGE_PRIMARY']};
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header Cookie "";
    proxy_set_header Forwarded "";
    proxy_set_header X-Admin-Tier "";
 }}
 location ~* ^/(admin|api/(admin|node)|grafana)(/|$) {{ return 404; }}
"""
    locations=['/'] if purpose in ('site','tg_app') else [f'/{sub}/']
    if data.get('cabinet') and '/' not in locations:
        locations+=['/auth/','/cabinet','/api/']
    if name==os.environ.get('EDGE_CHECK_NAME'):
        block+=' location = / { default_type text/plain; return 200 "VPN Imperia edge OK"; }\n'
        locations=[]
    for path in locations:
        block+=f""" location {path} {{
    proxy_pass http://127.0.0.1:18020;
    proxy_set_header Host {name};
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
 }}
"""
    if '/' not in locations:
        block+=' location / { return 404; }\n'
    return (block+'}\n').encode()


def apply(data,restore=False):
    name=data['name']
    if not re.fullmatch(r'(?=.{1,190}$)(?:[a-z0-9][a-z0-9-]{0,61}\.)+[a-z]{2,63}',name) or name==os.environ['EDGE_PRIMARY']:
        raise ValueError
    cert,key=RUN/(name+'.crt'),RUN/(name+'.key')
    conf=CONF/('imperia-edge-'+name+'.conf')
    enc=STORE/(name+'.cred')
    old={p:p.read_bytes() if p.exists() else None for p in (cert,key,conf,enc)}
    try:
        if data.get('remove'):
            if not enc.is_file():
                return
            for path in old:
                write(path,None)
        else:
            config=render(name,data)
            write(cert,data['cert'].encode())
            write(key,data['key'].encode())
            if not restore:
                run('/usr/bin/openssl','verify','-verify_hostname',name,'-untrusted',str(cert),str(cert))
                if run('/usr/bin/openssl','x509','-in',str(cert),'-pubkey','-noout')!=run(
                        '/usr/bin/openssl','pkey','-in',str(key),'-passin','pass:','-pubout'):
                    raise ValueError
                write(enc,run('/usr/bin/systemd-creds','encrypt','--with-key=host','--name=edge-tls','-','-',
                              raw=json.dumps(data).encode()))
            write(conf,config)
        if not restore:
            r=subprocess.run(['/usr/sbin/nginx','-t'],capture_output=True,timeout=10,check=True)
            if b'conflicting server name' in r.stderr:
                raise ValueError
            run('/usr/bin/systemctl','reload','nginx')
    except BaseException:
        for p,v in old.items():
            write(p,v)
        raise


os.umask(0o077)
RUN.mkdir(exist_ok=True,mode=0o700)
STORE.mkdir(exist_ok=True,mode=0o700)
with (RUN/'lock').open('a') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX)
    if not TRUST.exists():
        write(TRUST,b'# No trusted nodes yet\n')
    if '--restore' in sys.argv:
        for path in STORE.glob('*.cred'):
            apply(json.loads(run('/usr/bin/systemd-creds','decrypt','--name=edge-tls',str(path),'-')),True)
    else:
        try:
            req=json.loads(sys.stdin.buffer.readline(65536))
            if req.get('op')=='realip':
                print(realip(req))
            else:
                apply(req)
                print('OK')
        except Exception:
            print('ERROR')
