#!/bin/bash
# ============================================================================
# patch-nginx-node.sh — точечно обновляет nginx на УЖЕ установленной ноде:
#   1) nginx.conf: worker_connections 8192 + worker_rlimit_nofile 65535
#   2) appaz.conf: убирает server-level limit_conn, вешает его на location /
#   3) appaz.conf: добавляет КАНАЛ 4 (VLESS xHTTP → 127.0.0.1:10006)
#
# БЕЗОПАСНО: делает бэкап, СОХРАНЯЕТ блок панели 3x-ui, идемпотентно,
# при ошибке nginx -t автоматически откатывается. Запускать на ноде от root.
# ============================================================================
set -uo pipefail
NG=/etc/nginx/nginx.conf
AP=/etc/nginx/sites-available/appaz
TS=$(date +%Y%m%d-%H%M%S)

[ "$(id -u)" -eq 0 ] || { echo "Запусти от root."; exit 1; }
[ -f "$NG" ] || { echo "Нет $NG"; exit 1; }
[ -f "$AP" ] || { echo "Нет $AP"; exit 1; }

cp -a "$NG" "$NG.bak.$TS"
cp -a "$AP" "$AP.bak.$TS"
echo "[+] Бэкапы:"
echo "    $NG.bak.$TS"
echo "    $AP.bak.$TS"

# ── 1) nginx.conf ───────────────────────────────────────────────────────────
grep -q 'worker_rlimit_nofile' "$NG" || \
  sed -i '/include \/etc\/nginx\/modules-enabled\/\*\.conf;/a worker_rlimit_nofile 65535;' "$NG"
sed -i -E 's/worker_connections[[:space:]]+[0-9]+;/worker_connections 8192;/' "$NG"
echo "[+] nginx.conf: worker_connections=8192, worker_rlimit_nofile=65535"

# ── 2) appaz.conf (через python3 — надёжнее многострочного sed) ──────────────
echo "[*] appaz.conf:"
python3 - "$AP" <<'PY'
import sys
f = sys.argv[1]
s = open(f, encoding='utf-8').read()
orig = s
notes = []

# 2a) снять server-level limit_conn (точное совпадение старого блока)
old_srv = '''    # ========================================================================
    # Глобальный лимит: макс 100 одновременных TCP-соединений с одного IP
    # ========================================================================
    limit_conn appaz_conn 100;
'''
if old_srv in s:
    s = s.replace(old_srv, '''    # ВНИМАНИЕ: limit_conn/limit_req на уровне server НЕ ставить — наследуются во
    # ВСЕ location, включая VPN-каналы. Лимиты вешаем точечно на location /.
''')
    notes.append('server-level limit_conn снят')
else:
    notes.append('server-level limit_conn НЕ найден (уже снят / файл правлен вручную)')

# 2b) добавить limit_conn в location /
loc = '''    location / {
        limit_req zone=appaz_general burst=50 nodelay;
        limit_req_status 429;
'''
tail = s.split('location / {', 1)[1] if 'location / {' in s else ''
if loc in s and 'limit_conn appaz_conn 100;' not in tail:
    s = s.replace(loc, loc + '''        # Макс 100 соединений с IP — ТОЛЬКО на заглушку, не на VPN.
        limit_conn appaz_conn 100;
''')
    notes.append('limit_conn добавлен в location /')
else:
    notes.append('limit_conn в location / уже есть / якорь не найден')

# 2c) КАНАЛ 4 после gRPC-блока
if '/api/sync/state/' not in s:
    ch4 = '''
    # ========================================================================
    # КАНАЛ 4: VLESS + xHTTP на 127.0.0.1:10006 — БЕЗ rate-limit
    # ========================================================================
    location ^~ /api/sync/state/ {
        client_max_body_size 0;
        proxy_pass http://127.0.0.1:10006;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_request_buffering off;
        chunked_transfer_encoding on;
        proxy_read_timeout 36000s;
        proxy_send_timeout 36000s;
    }
'''
    anchor = 'grpc_socket_keepalive on;'
    i = s.find(anchor)
    if i != -1:
        b = s.find('}', i)
        if b != -1:
            s = s[:b+1] + '\n' + ch4 + s[b+1:]
            notes.append('КАНАЛ 4 добавлен')
        else:
            notes.append('КАНАЛ 4: не нашёл конец gRPC-блока — ПРОПУСК')
    else:
        notes.append('КАНАЛ 4: gRPC-якорь не найден — ПРОПУСК (нет gRPC-канала?)')
else:
    notes.append('КАНАЛ 4 уже есть')

if s != orig:
    open(f, 'w', encoding='utf-8').write(s)
print('\n'.join('    - ' + n for n in notes))
PY

# ── 3) проверка + reload, иначе откат ───────────────────────────────────────
echo "[*] nginx -t ..."
if nginx -t; then
    systemctl reload nginx && echo "[OK] nginx перезагружен. Готово."
else
    echo "[!!] nginx -t ПРОВАЛ — откатываю из бэкапа."
    cp -a "$NG.bak.$TS" "$NG"
    cp -a "$AP.bak.$TS" "$AP"
    nginx -t && systemctl reload nginx
    echo "[i] Откат выполнен, конфиг как был. Пришли вывод выше — разберёмся."
    exit 1
fi
