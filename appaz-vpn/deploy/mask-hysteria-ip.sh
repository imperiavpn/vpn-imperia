#!/bin/bash
# ============================================================================
# mask-hysteria-ip.sh — маскировка Hysteria-IP (закрыть «TCP:443 closed» палево).
#
# Проблема: на multi-IP ноде Hysteria слушает <HY-IP>:443/UDP, а <HY-IP>:443/TCP
# ПУСТ (nginx привязан только к HTTP-IP). На скане видно «UDP 443 открыт,
# TCP 443 закрыт» → нетипично → намёк на QUIC-only сервис (= Hysteria).
#
# Фикс: nginx начинает слушать <HY-IP>:443/TCP той же заглушкой + отдаёт
# заголовок `Alt-Svc: h3=":443"`. Итог: <HY-IP> = обычный HTTPS-сайт с HTTP/3
# (TCP=сайт, UDP=Hysteria/masquerade). REALITY (свой IP) маскируется сам.
#
# Идемпотентно, бэкап + nginx -t + reload/restart + проверка. Только multi-IP
# (если nginx на 0.0.0.0:443 — single-IP, TCP уже открыт, скрипт не нужен).
# Запуск на ноде (root):  bash mask-hysteria-ip.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; B='\033[0;34m'; N='\033[0m'
log(){ echo -e "${G}[+]${N} $*"; }
warn(){ echo -e "${Y}[!]${N} $*"; }
err(){ echo -e "${R}[✗]${N} $*" >&2; }
hdr(){ echo -e "\n${B}══════ $* ══════${N}"; }

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }
command -v jq >/dev/null 2>&1 || { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq </dev/null >/dev/null 2>&1 || { err "нужен jq"; exit 1; }; }

AP=/etc/nginx/sites-available/appaz
[ -f "$AP" ] || { err "нет $AP"; exit 1; }
CFG=""
for c in /usr/local/x-ui/bin/config.json /etc/x-ui/config.json /usr/local/x-ui/config.json; do
  [ -f "$c" ] && { CFG="$c"; break; }
done
[ -n "$CFG" ] || { err "не нашёл xray config.json"; exit 1; }

# nginx на 0.0.0.0:443 (single-IP) → TCP уже открыт на всех IP, маскировка не нужна
if grep -qE '^\s*listen\s+443\s+ssl|^\s*listen\s+0\.0\.0\.0:443' "$AP"; then
  warn "nginx слушает все IP (0.0.0.0:443) — это single-IP расклад, TCP:443 уже открыт на Hysteria-IP. Маскировка не требуется."
  exit 0
fi

# Hysteria-IP (конкретные listen)
mapfile -t HY < <(jq -r '.inbounds[]? | select(.protocol=="hysteria" or .protocol=="hysteria2") | .listen // empty' "$CFG" | grep -E '^[0-9]+\.' | grep -vE '^(127\.|0\.0\.0\.0)' | sort -u)
[ "${#HY[@]}" -gt 0 ] || { err "нет Hysteria-инбаундов с конкретным IP — нечего маскировать."; exit 1; }
hdr "Hysteria-IP для маскировки"; printf '  %s\n' "${HY[@]}"

BK="$AP.bak.mask.$(date +%Y%m%d-%H%M%S)"
cp -a "$AP" "$BK"; log "бэкап: $BK"

hdr "Правка nginx (listen <HY-IP>:443 + Alt-Svc)"
python3 - "$AP" "${HY[@]}" <<'PY'
import sys, re
ap = sys.argv[1]; hy_ips = sys.argv[2:]
s = open(ap, encoding='utf-8').read()
lines = s.split('\n')
notes = []

# индекс последней строки `listen ...443 ssl` (IPv4) в :443-сервере
li = [i for i,l in enumerate(lines) if re.search(r'^\s*listen\s+[0-9.]+:443\s+ssl', l)]
if not li:
    print("  НЕТ строки 'listen <ip>:443 ssl' — сначала привяжи nginx к HTTP-IP (bind-nginx-ip.sh)."); sys.exit(2)
indent = re.match(r'^(\s*)', lines[li[0]]).group(1)
insert_at = li[-1] + 1
for ip in hy_ips:
    if any(re.search(r'^\s*listen\s+%s:443' % re.escape(ip), l) for l in lines):
        notes.append("listen %s:443 уже есть" % ip); continue
    lines.insert(insert_at, "%slisten %s:443 ssl;   # маскировка Hysteria-IP под HTTP/3-сайт" % (indent, ip))
    insert_at += 1
    notes.append("добавлен listen %s:443 ssl" % ip)

# Alt-Svc — один раз, после последнего add_header ... always;
if 'Alt-Svc' not in s:
    ah = [i for i,l in enumerate(lines) if re.search(r'add_header .*always;', l)]
    if ah:
        ind = re.match(r'^(\s*)', lines[ah[-1]]).group(1)
        lines.insert(ah[-1]+1, '%sadd_header Alt-Svc \'h3=":443"; ma=86400\' always;   # намёк HTTP/3 (камуфляж Hysteria-IP)' % ind)
        notes.append("добавлен Alt-Svc: h3")
    else:
        notes.append("не нашёл add_header-блок — Alt-Svc не добавлен (не критично)")
else:
    notes.append("Alt-Svc уже есть")

open(ap, 'w', encoding='utf-8').write('\n'.join(lines))
print('\n'.join('  - '+n for n in notes))
PY
rc=$?
[ "$rc" = 2 ] && { err "правка не применена (нет listen <ip>:443) — восстанавливаю."; cp -a "$BK" "$AP"; exit 1; }

hdr "Проверка и применение"
if nginx -t; then
  systemctl reload nginx
  # reload должен забиндить новый listen; проверим, что HY-IP:443 слушается
  sleep 1
  need_restart=0
  for ip in "${HY[@]}"; do
    ss -tlnH "src $ip:443" 2>/dev/null | grep -q ':443' || need_restart=1
  done
  [ "$need_restart" = 1 ] && { warn "reload не забиндил все HY-IP:443 — делаю restart"; systemctl restart nginx; sleep 1; }
  log "nginx применён"
else
  err "nginx -t ПРОВАЛ — откат."; cp -a "$BK" "$AP"; nginx -t && systemctl reload nginx; exit 1
fi

hdr "Проверка TCP:443 на Hysteria-IP (должен отдавать сайт)"
for ip in "${HY[@]}"; do
  code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 6 "https://$ip/" 2>/dev/null || echo 000)
  if [ "$code" = "200" ] || [ "$code" = "301" ] || [ "$code" = "302" ] || [ "$code" = "404" ]; then
    log "$ip:443/TCP отдаёт сайт (HTTP $code) — TCP-палево закрыто ✓"
  else
    warn "$ip:443/TCP код=$code — проверь вручную (ss -tlnp | grep $ip:443)"
  fi
done

hdr "Готово"
echo "Hysteria-IP теперь выглядит как обычный HTTPS+HTTP/3 сайт:"
echo "  TCP:443 → заглушка appaz (+Alt-Svc: h3), UDP:443 → Hysteria/masquerade."
echo "REALITY-IP маскируется сам (проксирует зонды на донор-SNI)."
echo "Откат: cp -a $BK $AP && nginx -t && systemctl reload nginx"
