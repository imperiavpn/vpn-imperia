#!/usr/bin/env bash
# VPN Imperia. Render the Ed25519 release key before publishing. Input is a one-time ticket on stdin.
set -Eeuo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
export DEBIAN_FRONTEND=noninteractive
unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY
read -r ticket
[[ "$ticket" =~ ^[0-9a-f]{32}\.[a-zA-Z0-9_-]{43}$ && $EUID == 0 ]] || { echo 'Run the copied command as root in Bash.' >&2; exit 1; }
exec </dev/null
exec 8>/run/imperia-install.lock
flock -n 8 || { echo 'Another installation is running.'; exit 1; }
source /etc/os-release
case "$ID:$VERSION_ID" in ubuntu:22.04|ubuntu:24.04|ubuntu:26.04|debian:12|debian:13) ;; *) echo 'Use a clean Ubuntu 22.04/24.04/26.04 or Debian 12/13 VPS.'; exit 1;; esac
[[ -d /run/systemd/system && -s /etc/ssh/ssh_host_ed25519_key.pub ]]
arch=$(dpkg --print-architecture)
case "$arch" in
    amd64) xhash=7aa3b6126dc28e72605965e239cdb18fff87d065f555ac634694713b74ce3086 ;;
    arm64) xhash=0ac5479484ec6256319cf88ffa5e640d941ee243075a4725e465fd17d805d701 ;;
    *) echo 'Expected amd64 or arm64.'; exit 1 ;;
esac
site=https://test.klac.website/node/v1
root=/opt/vpn-imperia
cfg=/etc/imperia
stage=preflight
trap 'echo "VPN Imperia: $stage failed at line $LINENO. Fix the issue and repeat the same command." >&2' ERR
if [[ -f "$cfg/registered" ]]; then echo 'This VPS is already registered.'; exit 1; fi
if [[ ! -s "$cfg/install-nonce" ]]; then
    for target in /etc/x-ui /usr/local/x-ui /etc/systemd/system/x-ui.service /etc/default/x-ui "$root" "$cfg"; do
        if [[ -e "$target" || -L "$target" ]]; then echo "Existing installation: $target. Stopping."; exit 1; fi
    done
    install -d -m 700 "$cfg"
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n' >"$cfg/install-nonce"
fi
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
port=$(sshd -T | awk '$1=="port" && !p {p=$2} END{print p}')
if [[ -n "${SSH_CONNECTION:-}" ]]; then
    read -r _ _ local_ip local_port <<< "$SSH_CONNECTION"
    if ip -o addr show | grep -Fq " $local_ip/"; then port=$local_port; fi
 fi
[[ "$port" =~ ^[0-9]{1,5}$ ]]
pin=$(awk 'NR==1 {print $1" "$2}' /etc/ssh/ssh_host_ed25519_key.pub)
[[ "$pin" =~ ^ssh-ed25519\ [A-Za-z0-9+/]{68}$ ]]
printf '{"nonce":"%s","port":%s,"pin":"%s","arch":"%s"}' "$(cat "$cfg/install-nonce")" "$port" "$pin" "$arch" > request
request(){
    printf 'Authorization: Bearer %s\n' "$ticket" | curl -q -4fsS --proto '=https' --connect-timeout 12 \
       --max-time 240 -H @- -H 'Content-Type: application/json' --data-binary "@$2" "$site/$1" -o "$3"
}
stage=claim
echo '[1/5] Checking one-time ticket'
if ! request claim request response; then
    if request receipt request result 2>/dev/null; then
        jq -er 'select(.ok==true) | .id' result > "$cfg/registered"
        echo "VPN Imperia: already registered, card #$(cat "$cfg/registered")"
        exit 0
    fi
    echo 'Ticket invalid, expired or bound to another host.' >&2
    exit 1
fi
stage=packages
echo '[2/5] Installing dependencies'
apt-get -o DPkg::Lock::Timeout=180 update -qq
apt-get -o DPkg::Lock::Timeout=180 install -y -qq --no-install-recommends \
    ca-certificates curl python3 python3-cryptography openssl jq iproute2 iptables iputils-ping \
    sqlite3 ufw coreutils util-linux gzip tar >/dev/null
role=$(jq -er .role response)
host=$(jq -er .host response)
master=$(jq -er .master response)
[[ "$host" != "$master" && "$master" =~ ^[0-9.]+$ ]]
ip -4 -o addr show scope global | awk '{split($4,a,"/");print a[1]}' | grep -Fx "$host" >/dev/null || {
    echo 'VPS must have a directly assigned public IPv4 address.'; exit 1; }
case "$role" in exit|origin|back) ;; *) exit 1;; esac
stage=agent
echo "[3/5] Checking signed agent package ($role)"
install -d -m 700 "$root" "$root/deploy"
cat > "$cfg/release.pub" <<'KEY'
@@PUBLIC_KEY@@
KEY
printf '%s\n' "$site" > "$cfg/release-origin"
curl -q -4fsS --proto '=https' --max-filesize 3000000 --max-time 60 "$site/release.bin" -o release.bin
python3 -I -B - <<'PY'
from pathlib import Path
import io,zipfile
from cryptography.hazmat.primitives.serialization import load_pem_public_key
data=Path("release.bin").read_bytes()
payload=data[64:]
load_pem_public_key(Path("/etc/imperia/release.pub").read_bytes()).verify(data[:64],payload)
magic=b"VPN-IMPERIA-AGENT-1\0"
if not payload.startswith(magic): raise ValueError("Invalid release format")
with zipfile.ZipFile(io.BytesIO(payload[len(magic):])) as z:
    Path("verify.py").write_bytes(z.read("release.py"))
PY
python3 -I -B verify.py install release.bin "$cfg/release.pub"
backend=$(jq -er .public_key response)
[[ "$backend" =~ ^ssh-ed25519\ [A-Za-z0-9+/]{68}\ VPN-Imperia$ ]]
MASTER_IPV4="$master" bash "$root/deploy/install-backend-key.sh" "$backend" >/dev/null
stage=panel
if [[ "$role" != back ]]; then
    echo '[4/5] Installing 3x-ui v3.13.0 and verifying private JSON subscription'
    request archive request x-ui.tar.gz
    echo "$xhash  x-ui.tar.gz" | sha256sum -c -
    if systemctl is-active --quiet x-ui; then systemctl stop x-ui; fi
    tar --no-same-owner -xzf x-ui.tar.gz -C /usr/local
    panel=/usr/local/x-ui
    chmod 750 "$panel/x-ui" "$panel/bin/xray-linux-$arch"
    install -d -m 700 /etc/x-ui /var/log/x-ui
    install -m 644 "$panel/x-ui.service.debian" /etc/systemd/system/x-ui.service
    if [[ ! -s "$cfg/panel.json" ]]; then
        openssl req -new -x509 -newkey rsa:2048 -nodes -days 825 -keyout /etc/x-ui/server.key -out /etc/x-ui/server.crt \
           -subj '/CN=localhost' -addext "subjectAltName=IP:127.0.0.1,IP:$host" 2>/dev/null
        python3 -I -B - <<'PY'
import json,secrets,uuid,pathlib
p=pathlib.Path('/etc/imperia/panel.json')
p.write_text(json.dumps(dict(path=secrets.token_hex(16),user=secrets.token_hex(10),password=secrets.token_hex(24),
                             sub=secrets.token_hex(16),uuid=str(uuid.uuid4()))))
PY
    fi
    cd "$panel"
    ./x-ui setting -port 2053 -listenIP 127.0.0.1 -webBasePath "/$(jq -r .path "$cfg/panel.json")/" \
       -webCert /etc/x-ui/server.crt -webCertKey /etc/x-ui/server.key \
       -username "$(jq -r .user "$cfg/panel.json")" -password "$(jq -r .password "$cfg/panel.json")" >"$work/setup.log" 2>&1
    ./x-ui setting -getApiToken > "$work/token" 2>&1
    cd "$work"
    python3 -I -B - <<'PY'
import sqlite3,re,pathlib,json
token=re.search(r'(?m)^apiToken:\s*(\S+)',pathlib.Path('token').read_text())[1]
settings=dict(subListen='127.0.0.1',subPort='2096',subEnable='true',subJsonEnable='true',subJsonAlwaysArray='true',
              subJsonPath='/json/',subCertFile='/etc/x-ui/server.crt',subKeyFile='/etc/x-ui/server.key',tgBotEnable='false')
with sqlite3.connect('/etc/x-ui/x-ui.db') as db:
    for key,value in settings.items():
        db.execute('DELETE FROM settings WHERE key=?',(key,))
        db.execute('INSERT INTO settings (key,value) VALUES (?,?)',(key,value))
params=json.loads(pathlib.Path('/etc/imperia/panel.json').read_text())
record=json.loads(pathlib.Path('request').read_text())
record.update(api=token,**{k:params[k] for k in ('path','sub','uuid')})
pathlib.Path('finish').write_text(json.dumps(record))
PY
    systemctl daemon-reload
    systemctl enable --now x-ui
    python3 -I -B - <<'PY'
import urllib.request as u,json,pathlib,ssl,time
cfg=json.loads(pathlib.Path('finish').read_text())
tls=ssl.create_default_context(cafile='/etc/x-ui/server.crt')
def api(path,body=None):
    req=u.Request('https://127.0.0.1:2053/'+cfg['path']+'/panel/api/inbounds/'+path,
        headers={'Authorization':'Bearer '+cfg['api'],'Content-Type':'application/json'},
        data=json.dumps(body).encode() if body else None)
    with u.urlopen(req,context=tls,timeout=5) as r:
        result=json.load(r)
        if not result.get('success'): raise RuntimeError('3x-ui rejected API request')
        return result['obj']
for _ in range(40):
    try:
        rows=api('list')
        break
    except OSError: time.sleep(1)
else: raise RuntimeError('3x-ui failed to start')
if not any(row['remark']=='imperia-local-check' for row in rows):
    client=dict(id=cfg['uuid'],email='imperia-local-check',enable=True,limitIp=4,subId=cfg['sub'])
    api('add',dict(up=0,down=0,total=0,expiryTime=0,remark='imperia-local-check',enable=True,
        listen='127.0.0.1',port=19874,protocol='vless',settings=json.dumps(dict(clients=[client],decryption='none')),
        streamSettings=json.dumps(dict(network='tcp',security='none',tcpSettings=dict(header=dict(type='none')))),
        sniffing='{"enabled":false}'))
with u.urlopen('https://127.0.0.1:2096/json/'+cfg['sub'],context=tls,timeout=6) as r:
    profiles=json.load(r)
    if not isinstance(profiles,list) or cfg['uuid'] not in json.dumps(profiles):
        raise RuntimeError('Missing JSON profile')
PY
else
    echo '[4/5] Preparing IPIP gateway'
    # Load connection tracking before opening the registration connection.
    ufw allow "$port/tcp" >/dev/null
    ufw default deny incoming >/dev/null
    ufw --force enable >/dev/null
    cp request finish
fi
stage=registration
echo '[5/5] Verifying SSH agent and registering with VPN Imperia'
if ! request finish finish result; then
    request receipt request result || { echo "Check the ticket status, SSH reachability from $master and IPIP support." >&2; exit 1; }
fi
jq -er 'select(.ok==true) | .id' result > "$cfg/registered"
echo "VPN Imperia: $role ready, card #$(cat "$cfg/registered")"
