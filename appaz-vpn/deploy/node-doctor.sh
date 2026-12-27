#!/bin/bash
# ============================================================================
# node-doctor.sh — диагностика VPN-ноды (READ-ONLY, ничего не меняет).
#
# Проверяет: службы xray/nginx, IP и роли, слушающие порты, инбаунды и их
# доступность, сверку путей nginx ↔ xray по каждому каналу (WS/xHTTP/gRPC),
# Hysteria/REALITY, ufw + port-hopping (REDIRECT), сертификат, БД панели
# (тип, ключи settings, outbounds шаблона — для egress). Печатает итог.
#
# Запуск на ноде (root):  bash node-doctor.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
ok(){ echo -e "  ${GREEN}✓${NC} $*"; }
bad(){ echo -e "  ${RED}✗${NC} $*"; }
note(){ echo -e "  ${YELLOW}•${NC} $*"; }
hdr(){ echo -e "\n${BLUE}══════ $* ══════${NC}"; }

[ "$(id -u)" -eq 0 ] || { echo "Запусти от root."; exit 1; }
command -v jq >/dev/null 2>&1 || { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq </dev/null >/dev/null 2>&1 || true; }

echo -e "${BLUE}#### node-doctor: $(hostname) — $(date '+%F %T') ####${NC}"

# ── xray config ─────────────────────────────────────────────────────────────
CFG=""
for c in /usr/local/x-ui/bin/config.json /etc/x-ui/config.json \
         /usr/local/x-ui/config.json /usr/local/etc/xray/config.json; do
  [ -f "$c" ] && { CFG="$c"; break; }
done

# ── 1. Службы ───────────────────────────────────────────────────────────────
hdr "1. Службы"
for s in x-ui nginx; do
  if systemctl is-active --quiet "$s"; then ok "$s active"; else bad "$s НЕ active"; fi
done
XV=$(/usr/local/x-ui/bin/xray-linux-amd64 version 2>/dev/null | head -1 || echo "?")
note "xray: $XV"
# последние ошибки xray
XERR=$(journalctl -u x-ui --since "5 min ago" --no-pager 2>/dev/null | grep -iE 'ERROR|Failed|address already' | tail -3)
[ -n "$XERR" ] && { bad "свежие ошибки x-ui:"; echo "$XERR" | sed 's/^/      /'; } || ok "свежих ERROR в логе x-ui нет"

# ── 2. IP и роли ────────────────────────────────────────────────────────────
hdr "2. IP сервера"
ip -4 -o addr show scope global 2>/dev/null | awk '{print "  v4 "$4}'
ip -6 -o addr show scope global 2>/dev/null | grep -v 'fe80' | awk '{print "  v6 "$4}'

# ── 3. Инбаунды xray ────────────────────────────────────────────────────────
hdr "3. Инбаунды (xray)"
if [ -n "$CFG" ] && jq -e . "$CFG" >/dev/null 2>&1; then
  note "config: $CFG"
  echo "  tag | proto | listen | port | net | security | path/serviceName"
  jq -r '.inbounds[]? | select(.protocol!="tunnel") | "  \(.tag//"-") | \(.protocol//"-") | \(.listen//"0.0.0.0") | \(.port|tostring) | \(.streamSettings.network//"-") | \(.streamSettings.security//"-") | \(.streamSettings.wsSettings.path//.streamSettings.xhttpSettings.path//.streamSettings.grpcSettings.serviceName//"-")"' "$CFG"
  # проверка, что каждый инбаунд реально слушает
  echo "  --- слушает? ---"
  while IFS='|' read -r li po; do
    li=$(echo "$li"|xargs); po=$(echo "$po"|xargs)
    [ -z "$po" ] && continue
    if ss -tlnH "sport = :$po" 2>/dev/null | grep -q ':' || ss -ulnH "sport = :$po" 2>/dev/null | grep -q ':'; then
      ok "порт $po (listen $li) — слушает"
    else
      bad "порт $po (listen $li) — НЕ слушает"
    fi
  done < <(jq -r '.inbounds[]? | select(.protocol!="tunnel") | "\(.listen//"0.0.0.0")|\(.port)"' "$CFG")
else
  bad "config.json не найден/не парсится — покажи ls -l /usr/local/x-ui/bin/"
fi

# ── 4. nginx: привязка и каналы ─────────────────────────────────────────────
hdr "4. nginx"
AP=/etc/nginx/sites-available/appaz
if nginx -t >/dev/null 2>&1; then ok "nginx -t OK"; else bad "nginx -t ПРОВАЛ (nginx -t покажет причину)"; fi
echo "  listen :443 →"; grep -nE '^\s*listen .*443' "$AP" 2>/dev/null | sed 's/^/    /'
echo "  location-каналы в nginx:"; grep -nE 'location .*(render/stream|ws-vpn|chri-grpc|sync/state)' "$AP" 2>/dev/null | sed 's/^/    /'
# upstream'ы за nginx (локальные порты) — живы?
hdr "4b. Доступность upstream'ов за nginx (127.0.0.1)"
for pp in 10000 10005 2053 10006; do
  grep -q ":$pp" "$AP" 2>/dev/null || continue
  if timeout 3 bash -c "echo > /dev/tcp/127.0.0.1/$pp" 2>/dev/null; then
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 "http://127.0.0.1:$pp/" 2>/dev/null || echo "000")
    ok "127.0.0.1:$pp принимает TCP (HTTP-код на / = $code — для VPN-инбаунда норм любой ответ)"
  else
    bad "127.0.0.1:$pp НЕ принимает соединение (инбаунд не поднят/не на этом порту)"
  fi
done

# ── 5. Сверка путей nginx ↔ xray (частая причина «канал не работает») ───────
hdr "5. Сверка путей nginx ↔ xray"
if [ -n "$CFG" ]; then
  # gRPC
  GSN=$(jq -r '.inbounds[]? | select(.streamSettings.network=="grpc") | .streamSettings.grpcSettings.serviceName // "-"' "$CFG" | head -1)
  GNG=$(grep -oE 'location [^ ]*chri-grpc[^ ]*' "$AP" 2>/dev/null | head -1)
  note "gRPC: xray serviceName='$GSN' | nginx '$GNG' (grpc_pass →2053). Должны соответствовать."
  # WS
  WSN=$(jq -r '.inbounds[]? | select(.streamSettings.network=="ws") | .streamSettings.wsSettings.path // "-"' "$CFG" | tr '\n' ' ')
  note "WS: xray path(ы)='$WSN' | nginx: $(grep -oE '/(api/render/stream|ws-vpn-2)' "$AP" 2>/dev/null | tr '\n' ' ')"
  # xHTTP
  XHN=$(jq -r '.inbounds[]? | select(.streamSettings.network=="xhttp") | .streamSettings.xhttpSettings.path // "-"' "$CFG" | tr '\n' ' ')
  note "xHTTP: xray path='$XHN' | nginx: $(grep -oE '/api/sync/state/' "$AP" 2>/dev/null | head -1)"
fi

# ── 6. Firewall (ufw) + port-hopping ────────────────────────────────────────
hdr "6. Firewall (ufw) + hopping"
if command -v ufw >/dev/null 2>&1; then
  ufw status verbose 2>/dev/null | sed 's/^/  /' | head -40
else note "ufw не установлен"; fi
echo "  --- iptables nat (hopping REDIRECT → 443) ---"
iptables -t nat -S 2>/dev/null | grep -iE 'REDIRECT|dports 20000|:443' | sed 's/^/    /' || note "нет правил REDIRECT (Hysteria hopping может не работать)"

# ── 7. Сертификат ───────────────────────────────────────────────────────────
hdr "7. Сертификат"
for crt in /etc/ssl/private/cert.crt; do
  if [ -f "$crt" ]; then
    end=$(openssl x509 -enddate -noout -in "$crt" 2>/dev/null | cut -d= -f2)
    sub=$(openssl x509 -subject -noout -in "$crt" 2>/dev/null)
    ok "$crt — действителен до: ${end:-?}"
    note "$sub"
  else bad "$crt не найден"; fi
done

# ── 8. Порты наружу ─────────────────────────────────────────────────────────
hdr "8. Слушающие порты (для проверки, что закрыто/открыто)"
echo "  --- TCP ---"; ss -tlnp 2>/dev/null | awk 'NR==1 || /LISTEN/' | sed 's/^/  /'
echo "  --- UDP ---"; ss -ulnp 2>/dev/null | awk 'NR==1 || /UNCONN/' | sed 's/^/  /'

# ── 9. БД панели (для egress: найти ключ шаблона и outbounds) ────────────────
hdr "9. БД 3x-ui (тип, ключи, outbounds шаблона)"
DBT=$(grep -oP 'XUI_DB_TYPE=\K\S+' /etc/default/x-ui 2>/dev/null || echo sqlite)
note "XUI_DB_TYPE=$DBT"
if [ "$DBT" = "postgres" ]; then
  db(){ sudo -u postgres psql -d xui -tAc "$1" 2>&1; }
else
  db(){ sqlite3 /etc/x-ui/x-ui.db "$1" 2>&1; }
fi
echo "  проверка доступа к БД:"; echo "    $(db "SELECT 'ok';" | head -1)"
echo "  ключи settings, похожие на шаблон/outbound:"
db "SELECT key||' (len='||length(value)||')' FROM settings WHERE key ILIKE '%template%' OR key ILIKE '%xray%' OR key ILIKE '%outbound%';" 2>/dev/null | sed 's/^/    /'
echo "  все ключи settings:"; db "SELECT key FROM settings ORDER BY key;" 2>/dev/null | tr '\n' ' ' | sed 's/^/    /'; echo
echo "  outbounds из шаблона (если ключ xrayTemplateConfig):"
db "SELECT value FROM settings WHERE key='xrayTemplateConfig';" 2>/dev/null | jq -c '.outbounds[]? | {protocol,tag}' 2>/dev/null | sed 's/^/    /' || note "не прочитал — по списку ключей выше найдём верный"

hdr "Готово"
echo "Это только диагностика — ничего не менялось. Пришли весь вывод."
