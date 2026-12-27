#!/bin/bash
# ============================================================================
# setup-egress.sh — «БЕК»: интернет-egress exit-ноды ЧЕРЕЗ бек-сервер по IPIP.
#
# Зачем: IP exit-ноды может быть зафлагован/заблокирован сервисами назначения.
# Бек — отдельный сервер (в ТОЙ ЖЕ стойке ДЦ → plaintext IPIP ок) с чистым IP;
# весь интернет-трафик КЛИЕНТОВ выходит через него (SNAT на беке → назначение
# видит IP бека, а не exit'а). VPN-ВХОД клиентов и управление (SSH/панель) НЕ
# трогаются — остаются на реальном IP exit'а.
#
# Механизм (kernel-only, БЕЗ правки xray на ноде):
#   • IPIP-туннель exit↔бек (ptp /30);
#   • EXIT (ROLE=via): connmark — ВХОДЯЩИЕ соединения (VPN :443, SSH, панель)
#     метятся, их ОТВЕТЫ уходят по main-IP; всё НОВОЕ исходящее (это и есть
#     egress, который эмитит xray-freedom клиентам) уходит в туннель → бек.
#     policy-route: fwmark→main, to <бек>→main (чтобы инкапсуляция не зациклилась),
#     остальное → таблица через туннель. rp_filter=2 (loose, нужен для policy-route);
#   • БЕК (ROLE=gw): ip_forward + MASQUERADE туннель→WAN + FORWARD; ufw: default
#     deny incoming, allow SSH + всё от exit (IPIP=proto4) — лишние порты закрыты.
#
# Идемпотентно (наши правила помечены маркером), DRY-RUN по умолчанию.
# Запуск НА СЕРВЕРЕ от root. Адреса туннеля назначает ОРКЕСТРАТОР (бэкенд) —
# детерминированно по id exit'а, чтобы один бек мог обслуживать несколько exit'ов.
#
#   БЕК:   ROLE=gw  PEER_IP=<exit-IP>  TUN_NAME=siha-egr-5 TUN_LOCAL=10.201.5.1/30 \
#          TUN_REMOTE=10.201.5.2 DRY_RUN=0 bash setup-egress.sh
#   EXIT:  ROLE=via PEER_IP=<бек-IP>   TUN_NAME=siha-egress TUN_LOCAL=10.201.5.2/30 \
#          TUN_REMOTE=10.201.5.1 TABLE_ID=51 FWMARK=0x1 DRY_RUN=0 bash setup-egress.sh
#   Снять: REMOVE=1 DRY_RUN=0 (+ те же ROLE/TUN_NAME/TABLE_ID/FWMARK что ставили)
# ============================================================================
set -euo pipefail

ROLE="${ROLE:-}"                               # gw (бек) | via (exit)
PEER_IP="${PEER_IP:-}"                          # IP другого конца (на gw: exit; на via: бек)
TUN_NAME="${TUN_NAME:-siha-egress}"             # имя IPIP-интерфейса
TUN_LOCAL="${TUN_LOCAL:-}"                       # CIDR этого конца туннеля (напр. 10.201.5.2/30)
TUN_REMOTE="${TUN_REMOTE:-}"                     # IP другого конца туннеля (напр. 10.201.5.1)
WAN_IFACE="${WAN_IFACE:-}"                       # интерфейс default-route; пусто → авто-детект
TABLE_ID="${TABLE_ID:-51}"                       # (via) номер таблицы policy-route
FWMARK="${FWMARK:-0x1}"                          # (via) метка входящих соединений
SSH_PORTS="${SSH_PORTS:-}"                        # (gw) порт(ы) sshd для ufw-allow; пусто → авто-детект
MASTER_IPS="${MASTER_IPS:-}"                      # (via) IP(ы) МАСТЕРА → main (прямо, не через туннель):
                                                 # если эта нода ещё и deploy-прокси (бутстрап бека
                                                 # на мастер), иначе её трафик к мастеру ушёл бы на бек
MASTER_HOSTS="${MASTER_HOSTS:-}"                 # (via) ХОСТ(Ы) мастера/раздачи — нода резолвит САМА
                                                 # (её IP назначения) → direct. Надёжнее MASTER_IPS:
                                                 # мастер мог резолвить хост в другой/пустой IP.
DRY_RUN="${DRY_RUN:-1}"
REMOVE="${REMOVE:-0}"
MARK="siha-egress"                               # маркер наших iptables-строк (comment)
# Override для offline-теста (фейковые бинари кладём в PATH; эти пути для sysctl-persist).
SYSCTL_CONF="${APPAZ_EGRESS_SYSCTL:-/etc/sysctl.d/99-siha-egress.conf}"
RT_TABLES="${APPAZ_RT_TABLES:-/etc/iproute2/rt_tables}"

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[0;33m'; NC='\033[0m'
log(){ echo -e "${GREEN}[egress]${NC} $*"; }
warn(){ echo -e "${YELLOW}[egress]${NC} $*" >&2; }
err(){ echo -e "${RED}[egress]${NC} $*" >&2; }

[ "${APPAZ_EGRESS_TEST:-0}" = "1" ] || [ "${EUID:-$(id -u)}" -eq 0 ] || { err "запусти от root"; exit 1; }

is_ipv4(){ local o IFS=.; [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1; for o in $1; do [ "$o" -le 255 ] 2>/dev/null || return 1; done; return 0; }
is_cidr(){ [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$ ]] && is_ipv4 "${1%/*}"; }

# ── валидация ──
case "$ROLE" in gw|via) ;; *) err "ROLE должен быть gw (бек) или via (exit), а не '$ROLE'"; exit 2;; esac
is_ipv4 "$PEER_IP" || { err "PEER_IP='$PEER_IP' — укажи IPv4 другого конца"; exit 2; }
if [ "$REMOVE" != "1" ]; then
  is_cidr "$TUN_LOCAL"  || { err "TUN_LOCAL='$TUN_LOCAL' — CIDR туннеля (напр. 10.201.5.2/30)"; exit 2; }
  is_ipv4 "$TUN_REMOTE" || { err "TUN_REMOTE='$TUN_REMOTE' — IPv4 другого конца туннеля"; exit 2; }
fi
[[ "$TUN_NAME" =~ ^[a-zA-Z0-9_-]{1,15}$ ]] || { err "TUN_NAME='$TUN_NAME' — [a-zA-Z0-9_-], ≤15 симв."; exit 2; }
if [ "$ROLE" = "via" ]; then
  [[ "$TABLE_ID" =~ ^[0-9]{1,4}$ ]] || { err "TABLE_ID='$TABLE_ID' — число"; exit 2; }
  [[ "$FWMARK" =~ ^0x[0-9a-fA-F]+$|^[0-9]+$ ]] || { err "FWMARK='$FWMARK' — 0xN или N"; exit 2; }
fi

# WAN-интерфейс (default route) — авто-детект, если не задан.
detect_wan(){ ip route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev") print $(i+1)}' | head -1; }
[ -n "$WAN_IFACE" ] || WAN_IFACE="$(detect_wan)"
[ -n "$WAN_IFACE" ] || { [ "$REMOVE" = "1" ] || { err "не нашёл WAN-интерфейс (default route) — задай WAN_IFACE="; exit 2; }; WAN_IFACE="eth0"; }

# sshd-порт(ы) для ufw (gw) — чтобы не запереть себя. Авто-детект из текущей сессии/ss.
detect_ssh_ports(){
  local p cur
  p="$(sshd -T 2>/dev/null | awk 'tolower($1)=="port"{print $2}')"
  [ -z "${p// /}" ] && p="$(ss -tlnpH 2>/dev/null | grep -i sshd | grep -oE ':[0-9]+' | tr -d ':' | sort -u)"
  cur="$(awk '{print $4}' <<<"${SSH_CONNECTION:-}")"; [[ "$cur" =~ ^[0-9]+$ ]] && p="$p $cur"
  [ -z "${p// /}" ] && p="22"
  printf '%s\n' $p | sort -un | tr '\n' ' '
}

echo "──────────────────────────────────────────────────────────"
log "РОЛЬ: $ROLE | туннель $TUN_NAME → peer $PEER_IP | WAN: $WAN_IFACE${REMOVE:+}"
[ "$REMOVE" = "1" ] && log "РЕЖИМ: СНЯТЬ (маркер '$MARK', туннель, ip rule/route)" \
                     || log "туннель: $TUN_LOCAL ↔ $TUN_REMOTE"

# ═══════════════ план команд (чистая сборка, одна на роль) ═══════════════
# Печатаем ПЛАН (dry-run видит его целиком); apply исполняет те же строки.
plan_gw(){
  cat <<CMD
ip link del $TUN_NAME
ip tunnel add $TUN_NAME mode ipip local %WANIP% remote $PEER_IP
ip addr add $TUN_LOCAL dev $TUN_NAME
ip link set $TUN_NAME up
sysctl -w net.ipv4.ip_forward=1
iptables -A FORWARD -i $TUN_NAME -o $WAN_IFACE -m comment --comment $MARK -j ACCEPT
iptables -A FORWARD -i $WAN_IFACE -o $TUN_NAME -m state --state ESTABLISHED,RELATED -m comment --comment $MARK -j ACCEPT
iptables -t nat -A POSTROUTING -o $WAN_IFACE ! -s %WANIP% -m comment --comment $MARK -j MASQUERADE
ufw default deny incoming
ufw allow from $PEER_IP
CMD
  for p in ${SSH_PORTS_RESOLVED}; do echo "ufw allow ${p}/tcp"; done
}
# (via) IP(ы) мастера для direct-правила (pref 90 → table main): явные MASTER_IPS + резолв
# MASTER_HOSTS НА НОДЕ (её IP назначения). Уникальные валидные IPv4. Резолв на ноде надёжнее
# master-резолва (у мастера хост мог резолвиться в другой/пустой IP — боевой баг ноя-2026).
master_direct_ips(){
  {
    for _m in ${MASTER_IPS:-}; do is_ipv4 "$_m" && echo "$_m"; done
    for _h in ${MASTER_HOSTS:-}; do
      getent ahostsv4 "$_h" 2>/dev/null | awk '{print $1}' | while read -r _ip; do is_ipv4 "$_ip" && echo "$_ip"; done
    done
  } | sort -u
}

plan_via(){
  cat <<CMD
ip link del $TUN_NAME
ip tunnel add $TUN_NAME mode ipip local %WANIP% remote $PEER_IP
ip addr add $TUN_LOCAL dev $TUN_NAME
ip link set $TUN_NAME up
sysctl -w net.ipv4.conf.all.rp_filter=2
sysctl -w net.ipv4.conf.$WAN_IFACE.rp_filter=2
sysctl -w net.ipv4.ip_forward=1
ip route add default dev $TUN_NAME table $TABLE_ID
ip rule add to $PEER_IP table main pref 90
CMD
  # МАСТЕР/РАЗДАЧА → main (ПРЯМО, не через туннель): исходящее ноды к мастеру (update-agent,
  # enroll, TG-реле) иначе ушло бы в туннель → на бек (заблокированный IP) → таймаут. Тот же
  # pref 90, что у анти-петли на бек. IP = MASTER_IPS + резолв MASTER_HOSTS на ноде.
  for _m in $(master_direct_ips); do echo "ip rule add to $_m table main pref 90"; done
  cat <<CMD
ip rule add fwmark $FWMARK table main pref 100
ip rule add table $TABLE_ID pref 200
iptables -t mangle -A PREROUTING -i $WAN_IFACE -m conntrack --ctstate NEW -m comment --comment $MARK -j CONNMARK --set-mark $FWMARK
iptables -t mangle -A OUTPUT -m comment --comment $MARK -j CONNMARK --restore-mark
CMD
}

if [ "$ROLE" = "gw" ] && [ "$REMOVE" != "1" ]; then
  [ -n "${SSH_PORTS:-}" ] && SSH_PORTS_RESOLVED="$SSH_PORTS" || SSH_PORTS_RESOLVED="$(detect_ssh_ports)"
  SSH_PORTS_RESOLVED="$(echo "$SSH_PORTS_RESOLVED" | xargs)"
fi

if [ "$REMOVE" != "1" ]; then
  echo "План команд:"
  if [ "$ROLE" = "gw" ]; then plan_gw | sed 's/^/    /'; else plan_via | sed 's/^/    /'; fi
  [ "$ROLE" = "gw" ] && echo "    (ufw: default deny incoming; SSH + всё от $PEER_IP открыто; остальное закрыто)"
fi
echo "──────────────────────────────────────────────────────────"

if [ "$DRY_RUN" = "1" ]; then
  log "DRY-RUN: ничего не применял. Применить — DRY_RUN=0 (снять — REMOVE=1 DRY_RUN=0)."
  exit 0
fi

# ═══════════════ APPLY ═══════════════
WANIP="$(ip -4 addr show dev "$WAN_IFACE" 2>/dev/null | awk '/inet /{print $2}' | cut -d/ -f1 | head -1)"
[ -n "$WANIP" ] || WANIP="$(ip -4 route get "$PEER_IP" 2>/dev/null | grep -oP 'src \K[0-9.]+' | head -1 || true)"
[ "$REMOVE" = "1" ] || is_ipv4 "$WANIP" || { err "не смог определить локальный WAN-IP на $WAN_IFACE"; exit 1; }

# снять наши iptables-строки по маркеру (идемпотентность / REMOVE)
strip_marked(){
  local table chain
  for spec in "filter FORWARD" "nat POSTROUTING" "mangle PREROUTING" "mangle OUTPUT"; do
    table="${spec% *}"; chain="${spec#* }"
    while iptables -t "$table" -S "$chain" 2>/dev/null | grep -q -- "--comment $MARK"; do
      # удаляем первую нашу строку (по номеру с конца безопаснее, но -D по спеке надёжнее)
      local line; line="$(iptables -t "$table" -S "$chain" 2>/dev/null | grep -- "--comment $MARK" | head -1)"
      [ -n "$line" ] || break
      # shellcheck disable=SC2086
      iptables -t "$table" ${line/#-A /-D } 2>/dev/null || break
    done
  done
}
# снять наши ip rule (по pref) и таблицу
strip_rules(){
  # pref 90 — их МОЖЕТ быть несколько (анти-петля на бек + каждый МАСТЕР-IP) → снимаем ВСЕ.
  # Кап 16 — защита от зацикливания, если `ip rule del` врёт rc=0 (реальных правил единицы).
  local _n=0; while [ "$_n" -lt 16 ] && ip rule del pref 90 2>/dev/null; do _n=$((_n+1)); done
  ip rule del pref 100 2>/dev/null || true
  ip rule del pref 200 2>/dev/null || true
  ip route flush table "$TABLE_ID" 2>/dev/null || true
}
# Снести ЛЮБОЙ конфликтующий ipip-туннель к НАШЕМУ peer — даже созданный ВРУЧНУЮ под ДРУГИМ именем.
# Ядро ключует ipip по endpoints (local+remote), не по имени: при ручном туннеле к тому же беку наш
# `ip tunnel add` падает «File exists», а следующий `ip link set up` роняет скрипт (set -e). Чистим
# по remote=PEER_IP (это адрес бека) — не трогаем ни tunl0 (remote any), ни наш $TUN_NAME (его сносит
# отдельный `ip link del`). Боевой кейс ноя-2026: нода была настроена вручную → привязка бека падала.
strip_conflicting_tunnels(){
  local _n
  ip tunnel show 2>/dev/null | awk -v peer="$PEER_IP" '
    $0 ~ /ip\/ip/ && $0 ~ ("remote " peer "( |$)") { n=$1; sub(/:$/,"",n); print n }' \
  | while read -r _n; do
      { [ -n "$_n" ] && [ "$_n" != "$TUN_NAME" ] && [ "$_n" != "tunl0" ]; } || continue
      warn "сношу конфликтующий ipip-туннель '$_n' (remote $PEER_IP) — был создан вне нашего скрипта"
      ip link del "$_n" 2>/dev/null || ip tunnel del "$_n" 2>/dev/null || true
    done
}

log "снимаю прежние наши правила (идемпотентность)"
strip_marked
[ "$ROLE" = "via" ] && strip_rules
ip link del "$TUN_NAME" 2>/dev/null || true

if [ "$REMOVE" = "1" ]; then
  [ "$ROLE" = "gw" ] && { iptables -t nat -D POSTROUTING -o "$WAN_IFACE" -j MASQUERADE 2>/dev/null || true; }
  log "✓ ГОТОВО: egress-правила сняты ($ROLE). Туннель $TUN_NAME удалён."
  exit 0
fi

# туннель — СНАЧАЛА снести конфликтующие ipip к тому же беку (ручные/остаток прошлой попытки),
# иначе `ip tunnel add` упрётся в «File exists» (ядро ключует ipip по local+remote, не по имени).
strip_conflicting_tunnels
ip tunnel add "$TUN_NAME" mode ipip local "$WANIP" remote "$PEER_IP" 2>/dev/null \
  || ip link add "$TUN_NAME" type ipip local "$WANIP" remote "$PEER_IP" 2>/dev/null || true
# Явная диагностика вместо тихого падения на `ip link set up` (боевой кейс: вручную
# настроенная нода → туннель не создавался → via.ok=false с невнятным сообщением).
ip link show "$TUN_NAME" >/dev/null 2>&1 \
  || { err "туннель $TUN_NAME не создался (конфликт endpoints с ручным туннелем к $PEER_IP? proto-4/IPIP запрещён провайдером?)"; exit 1; }
ip addr add "$TUN_LOCAL" dev "$TUN_NAME" 2>/dev/null || true
ip link set "$TUN_NAME" up
log "туннель $TUN_NAME up ($WANIP → $PEER_IP)"

if [ "$ROLE" = "gw" ]; then
  sysctl -w net.ipv4.ip_forward=1 >/dev/null
  grep -qsE '^\s*net\.ipv4\.ip_forward\s*=\s*1' "$SYSCTL_CONF" 2>/dev/null \
    || { mkdir -p "$(dirname "$SYSCTL_CONF")" 2>/dev/null || true; echo 'net.ipv4.ip_forward=1' >> "$SYSCTL_CONF"; }
  iptables -A FORWARD -i "$TUN_NAME" -o "$WAN_IFACE" -m comment --comment "$MARK" -j ACCEPT
  iptables -A FORWARD -i "$WAN_IFACE" -o "$TUN_NAME" -m state --state ESTABLISHED,RELATED -m comment --comment "$MARK" -j ACCEPT
  iptables -t nat -A POSTROUTING -o "$WAN_IFACE" ! -s "$WANIP" -m comment --comment "$MARK" -j MASQUERADE
  # ufw: закрыть лишнее, оставить SSH + всё от exit (IPIP=proto4 внутри)
  ufw allow from "$PEER_IP" >/dev/null 2>&1 || true
  for p in ${SSH_PORTS_RESOLVED}; do ufw allow "${p}/tcp" >/dev/null 2>&1 || true; done
  ufw default deny incoming >/dev/null 2>&1 || true
  ufw --force enable >/dev/null 2>&1 || ufw reload >/dev/null 2>&1 || true
  log "✓ ГОТОВО (бек): MASQUERADE туннель→$WAN_IFACE; ufw deny incoming + SSH($SSH_PORTS_RESOLVED) + from $PEER_IP."
else
  sysctl -w net.ipv4.conf.all.rp_filter=2 >/dev/null 2>&1 || true
  sysctl -w "net.ipv4.conf.${WAN_IFACE}.rp_filter=2" >/dev/null 2>&1 || true
  sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
  grep -qsE 'rp_filter\s*=\s*2' "$SYSCTL_CONF" 2>/dev/null \
    || { mkdir -p "$(dirname "$SYSCTL_CONF")" 2>/dev/null || true
         { echo 'net.ipv4.conf.all.rp_filter=2'; echo "net.ipv4.conf.${WAN_IFACE}.rp_filter=2"; echo 'net.ipv4.ip_forward=1'; } >> "$SYSCTL_CONF"; }
  ip route replace default dev "$TUN_NAME" table "$TABLE_ID"
  ip rule add to "$PEER_IP" table main pref 90
  # МАСТЕР/РАЗДАЧА → main (direct): БЫЛ БАГ — apply-ветка не ставила эти правила (только plan_via
  # для dry-run), из-за чего живьём трафик ноды к мастеру шёл через бек → update-agent/enroll
  # таймаут (боевой кейс ноя-2026). Ставим и MASTER_IPS, и резолв MASTER_HOSTS на ноде.
  for _m in $(master_direct_ips); do ip rule add to "$_m" table main pref 90 2>/dev/null || true; done
  ip rule add fwmark "$FWMARK" table main pref 100
  ip rule add table "$TABLE_ID" pref 200
  iptables -t mangle -A PREROUTING -i "$WAN_IFACE" -m conntrack --ctstate NEW -m comment --comment "$MARK" -j CONNMARK --set-mark "$FWMARK"
  iptables -t mangle -A OUTPUT -m comment --comment "$MARK" -j CONNMARK --restore-mark
  log "✓ ГОТОВО (exit): egress клиентов → туннель $TUN_NAME → бек $PEER_IP; вход/управление на main-IP."
  log "  Проверка: ip rule ; ip route show table $TABLE_ID ; на беке tcpdump -ni $TUN_NAME"
fi
