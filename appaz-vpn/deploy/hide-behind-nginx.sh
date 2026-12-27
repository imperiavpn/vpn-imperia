#!/bin/bash
# ============================================================================
# hide-behind-nginx.sh — раскладка VPN-инбаундов по IP + nginx + firewall.
#
# МОДЕЛЬ (multi-IP): один IP = одна роль.
#   • HTTP-IP    — nginx: сайт + VLESS WS/xHTTP/gRPC (за nginx) + панель/подписка;
#                  открыт 443/tcp. (WS/xHTTP/gRPC-инбаунды слушают 127.0.0.1.)
#   • REALITY-IP — xray VLESS TCP REALITY НАПРЯМУЮ (без nginx); открыт 443/tcp.
#   • HY-IP      — Hysteria2 (UDP); открыт 443/udp + 20000-30000/udp.
# Роли берутся из `listen` инбаундов (REALITY/Hysteria ты привязываешь к своим IP
# в 3x-ui). Никакого stream-роутера — REALITY на своём IP владеет 443 сам.
# Единый выход: xray sendThrough + системный SNAT на EGRESS-IP (Фаза 2).
#
# ⚠️ ФАЗА 1 — ТОЛЬКО ОТЧЁТ. Ничего не меняет: читает инбаунды, IP, порты и
#    печатает раскладку/план. Запусти на ноде и пришли вывод — по нему сделаю
#    применение (Фаза 2: nginx на HTTP-IP, per-IP ufw, single-egress, в tmux).
#
# Запуск (безопасно, read-only):  bash deploy/hide-behind-nginx.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log()  { echo -e "${GREEN}[+]${NC} $*"; }
warn() { echo -e "${YELLOW}[!]${NC} $*"; }
err()  { echo -e "${RED}[✗]${NC} $*" >&2; }
hdr()  { echo -e "\n${BLUE}══════ $* ══════${NC}"; }

[ "$EUID" -eq 0 ] || { err "Запусти от root."; exit 1; }
command -v jq >/dev/null 2>&1 || { warn "Ставлю jq (нужен для чтения xray-конфига)."; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq </dev/null >/dev/null 2>&1 || true; }

echo -e "${BLUE}#############################################################${NC}"
echo -e "${BLUE}#  hide-behind-nginx.sh — ФАЗА 1: ОТЧЁТ (ничего не меняю)   #${NC}"
echo -e "${BLUE}#############################################################${NC}"

# ── 1. xray-конфиг ──────────────────────────────────────────────────────────
hdr "1. xray-конфиг"
XRAY_CFG=""
for c in /usr/local/x-ui/bin/config.json /etc/x-ui/config.json \
         /usr/local/x-ui/config.json /usr/local/etc/xray/config.json; do
    [ -f "$c" ] && { XRAY_CFG="$c"; break; }
done
[ -z "$XRAY_CFG" ] && XRAY_CFG=$(ps -eo args 2>/dev/null | grep -oE '/[^ ]+\.json' | grep -iE 'xray|x-ui' | head -1 || true)
if [ -n "$XRAY_CFG" ] && [ -f "$XRAY_CFG" ]; then log "Найден: $XRAY_CFG"; else
    warn "config.json не найден. Покажи: ps -eo args | grep -i xray ; ls -l /usr/local/x-ui/bin/"; XRAY_CFG=""; fi

# ── 2. Инбаунды ─────────────────────────────────────────────────────────────
hdr "2. Инбаунды (xray)"
JQ_ROW='.inbounds[]? | [ (.tag//"-"),(.protocol//"-"),(.listen//"0.0.0.0"),(.port//"-"|tostring),(.streamSettings.network//"-"),(.streamSettings.security//"-"), (.streamSettings.wsSettings.path//.streamSettings.xhttpSettings.path//.streamSettings.splithttpSettings.path//.streamSettings.httpupgradeSettings.path//.streamSettings.grpcSettings.serviceName//"-"), ((.streamSettings.realitySettings.serverNames//[])|join(",")|if .=="" then "-" else . end) ] | join(" | ")'
if [ -n "$XRAY_CFG" ] && jq -e . "$XRAY_CFG" >/dev/null 2>&1; then
    echo "tag | protocol | listen | port | network | security | path/serviceName | reality-SNI"
    echo "----|----------|--------|------|---------|----------|------------------|-----------"
    jq -r "$JQ_ROW" "$XRAY_CFG" 2>/dev/null || warn "не распарсил inbounds — пришли config.json"
else warn "пропускаю (нет валидного config.json)"; fi

# ── 3. IP сервера ───────────────────────────────────────────────────────────
hdr "3. IP сервера (global, без loopback/link-local)"
IP4=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u)
IP6=$(ip -6 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | grep -v '^fe80' | sort -u)
echo "IPv4:"; echo "${IP4:-  (нет)}" | sed 's/^/  /'
echo "IPv6:"; echo "${IP6:-  (нет)}" | sed 's/^/  /'
N4=$(echo "$IP4" | grep -c . || true)
log "IPv4-адресов: $N4"

# ── 4. Слушающие порты ──────────────────────────────────────────────────────
hdr "4. Слушающие порты (ss)"
echo "--- TCP ---"; ss -tlnp 2>/dev/null | awk 'NR==1 || /LISTEN/'
echo "--- UDP ---"; ss -ulnp 2>/dev/null | awk 'NR==1 || /UNCONN/'

# ── 5. SSH-порт (по факту) ──────────────────────────────────────────────────
hdr "5. SSH-порт"
SSH_PORTS=$(ss -tlnp 2>/dev/null | grep -i 'users:..("sshd' | grep -oE ':[0-9]+ ' | tr -d ': ' | sort -u | tr '\n' ' ')
[ -z "$SSH_PORTS" ] && SSH_PORTS=$(ss -tlnp 2>/dev/null | grep -oE ':(22|1922|2222) ' | tr -d ': ' | sort -u | tr '\n' ' ')
CUR_SSH_IP=$(echo "${SSH_CONNECTION:-}" | awk '{print $3}')
log "sshd слушает порт(ы): ${SSH_PORTS:-'?'}  (НИКОГДА не закрою)"
[ -n "$CUR_SSH_IP" ] && log "твоя текущая сессия пришла на IP сервера: $CUR_SSH_IP (на нём SSH точно оставлю)"

# ── 6. 3proxy ───────────────────────────────────────────────────────────────
hdr "6. 3proxy"
PROXY_PORTS=$(ss -tlnp 2>/dev/null | grep -i '3proxy' | grep -oE ':[0-9]+ ' | tr -d ': ' | sort -u | tr '\n' ' ')
[ -n "$PROXY_PORTS" ] && log "3proxy слушает: $PROXY_PORTS (оставлю, whitelist уже в ufw)" || log "3proxy не слушает — не трогаю."

# ── 7. Панель/подписка: адрес прослушки ─────────────────────────────────────
hdr "7. Панель (2083) и подписка (2096)"
for p in 2083 2096; do
    line=$(ss -tlnp 2>/dev/null | grep -E "[:.]$p " || true)
    if [ -z "$line" ]; then echo "  $p: не слушает";
    elif echo "$line" | grep -qE '127\.0\.0\.1:'"$p"'|\[::1\]:'"$p"; then echo "  $p: 127.0.0.1 (изолирован → закрыть снаружи БЕЗОПАСНО)";
    else echo "  $p: публично → НЕ закрою, сначала изоляция за nginx (предупреждение)"; fi
done

# ── 8. Hysteria2 + masquerade ───────────────────────────────────────────────
hdr "8. Hysteria2 + masquerade"
ss -ulnp 2>/dev/null | grep -iE 'hysteria|:443 ' | head -5 || true
HY_CFG=$(ls /etc/hysteria/*.yaml /etc/hysteria/*.json 2>/dev/null | head -1 || true)
if [ -n "$HY_CFG" ]; then echo "  конфиг: $HY_CFG"; grep -qi 'masquerade' "$HY_CFG" 2>/dev/null && log "masquerade найден ✓" || warn "masquerade НЕ найден → будет предупреждение"; \
else warn "отдельный конфиг Hysteria не найден — если это инбаунд 3x-ui, пришли его настройки (там masquerade)."; fi

# ── 9. Предполагаемая раскладка ролей по IP (из listen инбаундов) ────────────
hdr "9. Раскладка ролей по IP (из listen)"
if [ -n "$XRAY_CFG" ] && jq -e . "$XRAY_CFG" >/dev/null 2>&1; then
    REALITY_IPS=$(jq -r '.inbounds[]? | select(.streamSettings.security=="reality") | .listen // "0.0.0.0"' "$XRAY_CFG" 2>/dev/null | sort -u | tr '\n' ' ')
    echo "  REALITY-инбаунды слушают: ${REALITY_IPS:-нет}"
    echo "  Hysteria (UDP 443) слушает: $(ss -ulnp 2>/dev/null | grep -oE '[0-9.]+:443' | grep -v '127.0.0.1' | sort -u | tr '\n' ' ' || echo '?')"
    echo "  WS/xHTTP/gRPC — на 127.0.0.1 (их отдаёт nginx с HTTP-IP)"
    echo "  ⇒ HTTP-IP = IP сервера, не занятый REALITY/Hysteria."
    case "$REALITY_IPS" in *0.0.0.0*|"") warn "REALITY listen = 0.0.0.0 или пусто — для multi-IP поставь в 3x-ui listen = отдельный REALITY-IP.";; esac
fi

# ── 10. ПЛАН (Фаза 2) ───────────────────────────────────────────────────────
hdr "10. ПЛАН (что сделаю на Фазе 2)"
cat <<PLAN
Раскладка (пример для 2-3 IP):
  HTTP-IP    : nginx listen <HTTP-IP>:443 (сайт + WS/xHTTP/gRPC + панель/подписка). Открыть 443/tcp.
  REALITY-IP : xray REALITY напрямую на <REALITY-IP>:443. Открыть 443/tcp. (nginx туда НЕ биндится.)
  HY-IP      : Hysteria2 на <HY-IP>:443/udp + 20000-30000/udp → 443 (REDIRECT --dst HY-IP).
  (1 IP: всё на нём, REALITY отсутствует. 2 IP: HTTP+HY на IP1, REALITY на IP2.)

Firewall (ufw, per-IP):  открыть ровно роль каждого IP; остальное закрыть.
  • SSH — на управляющем/HTTP-IP (+ IP твоей сессии). На чисто-VPN IP закрыт (камуфляж). Опция SSH_ON_ALL_IPS=1.
  • 80/tcp — оставить (по твоей просьбе).
  • 3proxy ($PROXY_PORTS) — если слушает.
  • Закрыть: старые прямые порты (8443 REALITY, 2053 gRPC, 1443 Hysteria-бэкап), 2083/2096 если 127.0.0.1.

Единый выход: xray outbound sendThrough=<EGRESS-IP> + iptables SNAT --to-source <EGRESS-IP> (весь исходящий с одного IP).
PLAN

echo
echo -e "${YELLOW}#############################################################${NC}"
echo -e "${YELLOW}#  ЭТО ОТЧЁТ. НИЧЕГО НЕ ИЗМЕНЕНО. Пришли весь вывод.        #${NC}"
echo -e "${YELLOW}#############################################################${NC}"
