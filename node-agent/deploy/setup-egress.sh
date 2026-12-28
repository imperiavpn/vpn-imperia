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
#   БЕК:   ROLE=gw  PEER_IP=<exit-IP>  TUN_NAME=vi-egr-5 TUN_LOCAL=10.201.5.1/30 \
#          TUN_REMOTE=10.201.5.2 DRY_RUN=0 bash setup-egress.sh
#   EXIT:  ROLE=via PEER_IP=<бек-IP>   TUN_NAME=vi-egress TUN_LOCAL=10.201.5.2/30 \
#          TUN_REMOTE=10.201.5.1 TABLE_ID=51 FWMARK=0x1 DRY_RUN=0 bash setup-egress.sh
#   Снять: REMOVE=1 DRY_RUN=0 (+ те же ROLE/TUN_NAME/TABLE_ID/FWMARK что ставили)
# ============================================================================
set -euo pipefail

ROLE="${ROLE:-}"                               # gw (бек) | via (exit)
PEER_IP="${PEER_IP:-}"                          # IP другого конца (на gw: exit; на via: бек)
TUN_NAME="${TUN_NAME:-vi-egress}"             # имя IPIP-интерфейса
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
MARK="vi-egress"                               # маркер наших iptables-строк (comment)
# Override для offline-теста (фейковые бинари кладём в PATH; эти пути для sysctl-persist).
SYSCTL_CONF="${IMPERIA_EGRESS_SYSCTL:-/etc/sysctl.d/99-vi-egress.conf}"
RT_TABLES="${IMPERIA_RT_TABLES:-/etc/iproute2/rt_tables}"

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[0;33m'; NC='\033[0m'
log(){ echo -e "${GREEN}[egress]${NC} $*"; }
warn(){ echo -e "${YELLOW}[egress]${NC} $*" >&2; }
err(){ echo -e "${RED}[egress]${NC} $*" >&2; }

[ "${IMPERIA_EGRESS_TEST:-0}" = "1" ] || [ "${EUID:-$(id -u)}" -eq 0 ] || { err "запусти от root"; exit 1; }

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
  for spec in "filter INPUT" "filter FORWARD" "nat POSTROUTING" "mangle PREROUTING" "mangle OUTPUT"; do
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
# Bootstrap does not remove other IPIP interfaces.
if [[ -f /etc/imperia/install-nonce && "$DRY_RUN" == 0 ]]; then
  conf=/etc/imperia/ipip.env
  unit=/etc/systemd/system/imperia-ipip.service
  if [[ "$REMOVE" == 1 ]]; then
    systemctl disable imperia-ipip.service >/dev/null 2>&1 || true
    if [[ ! -s "$conf" && ! -f "$conf.pending" ]]; then exit 0; fi
    rm -f -- "$conf" "$conf.pending"
  elif [[ ! -s "$conf" ]]; then
    if ip link show "$TUN_NAME" >/dev/null 2>&1; then echo 'Interface already exists'; exit 2; fi
    if [[ "$ROLE" == via ]] && ip rule show | grep -Eq '^(90|100|200):'; then echo 'Rule in use'; exit 2; fi
    touch "$conf.pending"
  fi
fi
log "снимаю прежние наши правила (идемпотентность)"
strip_marked
[ "$ROLE" = "via" ] && strip_rules
ip link del "$TUN_NAME" 2>/dev/null || true

if [ "$REMOVE" = "1" ]; then
  log "✓ ГОТОВО: egress-правила сняты ($ROLE). Туннель $TUN_NAME удалён."
  exit 0
fi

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
  [[ "$(sysctl -n net.ipv4.ip_forward)" == 1 ]] || { echo 'IPv4 forwarding is disabled'; exit 1; }
  grep -qsE '^\s*net\.ipv4\.ip_forward\s*=\s*1' "$SYSCTL_CONF" 2>/dev/null \
    || { mkdir -p "$(dirname "$SYSCTL_CONF")" 2>/dev/null || true; echo 'net.ipv4.ip_forward=1' >> "$SYSCTL_CONF"; }
  iptables -A FORWARD -i "$TUN_NAME" -o "$WAN_IFACE" -m comment --comment "$MARK" -j ACCEPT
  iptables -A FORWARD -i "$WAN_IFACE" -o "$TUN_NAME" -m state --state ESTABLISHED,RELATED -m comment --comment "$MARK" -j ACCEPT
  iptables -t nat -A POSTROUTING -o "$WAN_IFACE" -s "$TUN_REMOTE/32" -m comment --comment "$MARK" -j MASQUERADE
  # ufw: закрыть лишнее, оставить SSH + всё от exit (IPIP=proto4 внутри)
  iptables -I INPUT -p 4 -s "$PEER_IP" -m comment --comment "$MARK" -j ACCEPT
  iptables -I INPUT -i "$TUN_NAME" -p icmp -s "$TUN_REMOTE" -m comment --comment "$MARK" -j ACCEPT
  for p in ${SSH_PORTS_RESOLVED}; do ufw allow "${p}/tcp" >/dev/null 2>&1 || true; done
  ufw default deny incoming >/dev/null 2>&1 || true
  if ! ufw status | grep -q '^Status: active'; then ufw --force enable >/dev/null; fi
  log "✓ ГОТОВО (бек): MASQUERADE туннель→$WAN_IFACE; ufw deny incoming + SSH($SSH_PORTS_RESOLVED) + from $PEER_IP."
else
  sysctl -w net.ipv4.conf.all.rp_filter=2 >/dev/null 2>&1 || true
  sysctl -w "net.ipv4.conf.${WAN_IFACE}.rp_filter=2" >/dev/null 2>&1 || true
  sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
  grep -qsE 'rp_filter\s*=\s*2' "$SYSCTL_CONF" 2>/dev/null \
    || { mkdir -p "$(dirname "$SYSCTL_CONF")" 2>/dev/null || true
         { echo 'net.ipv4.conf.all.rp_filter=2'; echo "net.ipv4.conf.${WAN_IFACE}.rp_filter=2"; echo 'net.ipv4.ip_forward=1'; } >> "$SYSCTL_CONF"; }
  if [[ -f /etc/imperia/install-nonce ]]; then
    iptables -I INPUT -p 4 -s "$PEER_IP" -m comment --comment "$MARK" -j ACCEPT
    ping -I "$TUN_NAME" -c 2 -W 3 "$TUN_REMOTE" >/dev/null || { echo "IPIP link unavailable"; exit 1; }
  fi
  ip route replace default dev "$TUN_NAME" table "$TABLE_ID"
  ip rule add to "$PEER_IP" table main pref 90
  # МАСТЕР/РАЗДАЧА → main (direct): БЫЛ БАГ — apply-ветка не ставила эти правила (только plan_via
  # для dry-run), из-за чего живьём трафик ноды к мастеру шёл через бек → update-agent/enroll
  # таймаут (боевой кейс ноя-2026). Ставим и MASTER_IPS, и резолв MASTER_HOSTS на ноде.
  for _m in $(master_direct_ips); do ip rule add to "$_m" table main pref 90 2>/dev/null || true; done
  ip rule add fwmark "$FWMARK" table main pref 100
  iptables -t mangle -A PREROUTING -i "$WAN_IFACE" -m conntrack --ctstate NEW -m comment --comment "$MARK" -j CONNMARK --set-mark "$FWMARK"
  iptables -t mangle -A OUTPUT -m comment --comment "$MARK" -j CONNMARK --restore-mark
  ip rule add table "$TABLE_ID" pref 200
  log "✓ ГОТОВО (exit): egress клиентов → туннель $TUN_NAME → бек $PEER_IP; вход/управление на main-IP."
  log "  Проверка: ip rule ; ip route show table $TABLE_ID ; на беке tcpdump -ni $TUN_NAME"
fi

if [[ -f /etc/imperia/install-nonce && "$REMOVE" == 0 ]]; then
    umask 077
    {
        for name in ROLE PEER_IP TUN_NAME TUN_LOCAL TUN_REMOTE TABLE_ID FWMARK SSH_PORTS MASTER_IPS MASTER_HOSTS; do
            printf '%s=%q\n' "$name" "${!name}"
        done
        echo 'DRY_RUN=0'
    } > "$conf.new"
    mv "$conf.new" "$conf"
    rm -f -- "$conf.pending"
    cat > "$unit" <<'UNIT'
[Unit]
Description=VPN Imperia IPIP link
After=network-online.target ufw.service
Wants=network-online.target
ConditionPathExists=/etc/imperia/ipip.env
[Service]
Type=oneshot
RemainAfterExit=true
ExecStart=/bin/bash -c 'set -a; source /etc/imperia/ipip.env; exec /opt/vpn-imperia/deploy/setup-egress.sh'
Restart=on-failure
RestartSec=20
[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable imperia-ipip.service
fi
