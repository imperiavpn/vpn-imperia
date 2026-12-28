#!/bin/bash
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
source "$here/lib/xui-tls.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat >"$tmp/setup" <<'STUB'
read -rp "Database: " db
read -rp "SSL: " ssl_choice
read -rp "Domain: " custom_domain
read -rp "Certificate: " custom_cert
read -rp "Key: " custom_key
[[ $db == postgres && $ssl_choice == 3 && $custom_domain == node.example.invalid &&
   $custom_cert == /etc/ssl/private/cert.crt && $custom_key == /etc/ssl/private/private.key ]]
STUB
xui_prepare_installer "$tmp/setup" "$tmp/prepared"
IMPERIA_CERT_DOMAIN=node.example.invalid bash -e "$tmp/prepared" <<<postgres
! xui_prepare_installer "$tmp/prepared" "$tmp/repeat"
xui_render_site "$here/../nginx/appaz.conf" "$tmp/site" /testPath/ 2583 node.example.invalid
awk '/listen 443 ssl/{tls=1} /location \^~ \/testPath\//{if (!tls) exit 1;n++} END{if (n!=1) exit 1}' "$tmp/site"
grep -q 'proxy_pass https://127.0.0.1:2583;' "$tmp/site"
grep -q 'proxy_set_header Host node.example.invalid;' "$tmp/site"
! xui_render_site "$tmp/site" "$tmp/extra" /testPath/ 2583 node.example.invalid
xui_settings_db(){ printf '%s\n' "$1" >"$tmp/sql"; }
xui_set webDomain node.example.invalid webListen 127.0.0.1 webCertFile /etc/ssl/private/cert.crt subKeyFile /etc/ssl/private/private.key
python3 -B - "$tmp/sql" <<'PY'
import sqlite3,sys
db=sqlite3.connect(':memory:')
db.executescript("create table settings(id integer primary key,key text unique,value text); insert into settings values(1,'webDomain','');")
sql=open(sys.argv[1]).read()
for _ in range(2):
    db.executescript(sql)
assert dict(db.execute('select key,value from settings'))==dict(webDomain='node.example.invalid',webListen='127.0.0.1',webCertFile='/etc/ssl/private/cert.crt',subKeyFile='/etc/ssl/private/private.key')
PY
echo "PASS: TLS installer prompts, nginx 443 only, idempotent SSL settings"

xui_settings_db(){
    python3 - "$tmp/sub.db" "$1" <<'PY'
import sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.execute("create table if not exists settings(key text unique,value text)")
if sys.argv[2].startswith("SELECT"):
    print(db.execute(sys.argv[2]).fetchone()[0])
else:
    db.executescript(sys.argv[2])
PY
}
xui_enable_subscriptions
xui_settings_db "UPDATE settings SET value='false' WHERE key='subJsonEnable';"
xui_enable_subscriptions
[[ $(xui_settings_db "SELECT count(*) FROM settings WHERE value='true'") == 2 ]]
echo "PASS: clean and existing JSON subscription"
