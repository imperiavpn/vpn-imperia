#!/bin/bash
# ============================================================================
# net-tune.sh — стабильность сети ноды: BBR + авто-MTU.
#
# Лечит «видео буферизуется / сайты подтормаживают», когда:
#   • реальный path MTU < 1500 (overlay датацентра съедает байты) — пакеты в
#     1500 с DF дропаются, крупные TCP-потоки (видео) встают;
#   • congestion control = cubic вместо bbr (bbr держит throughput при потерях).
#
# Что делает (идемпотентно, с бэкапами):
#   1) BBR + fq через /etc/sysctl.d/99-appaz-bbr.conf (персистентно);
#   2) определяет path MTU до интернета и, если < интерфейсного, выставляет его
#      на интерфейс сейчас + systemd-oneshot для переживания ребута.
# Ноды с честными 1500 — MTU не трогает.
#
# Запуск на ноде (root):  bash net-tune.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; B='\033[0;34m'; N='\033[0m'
log(){ echo -e "${G}[+]${N} $*"; }
warn(){ echo -e "${Y}[!]${N} $*"; }
err(){ echo -e "${R}[✗]${N} $*" >&2; }
hdr(){ echo -e "\n${B}══════ $* ══════${N}"; }

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }
IFACE=$(ip route 2>/dev/null | awk '/default/{print $5; exit}')
[ -n "$IFACE" ] || { err "не нашёл default-интерфейс"; exit 1; }
CUR_MTU=$(cat "/sys/class/net/$IFACE/mtu" 2>/dev/null || echo 1500)
log "интерфейс: $IFACE, текущий MTU: $CUR_MTU"

# ── 1. BBR + fq ─────────────────────────────────────────────────────────────
hdr "1. BBR + fq"
CUR_CC=$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)
if [ "$CUR_CC" = "bbr" ]; then
  log "congestion уже bbr — ок"
else
  cat > /etc/sysctl.d/99-appaz-bbr.conf <<'EOF'
# appaz: BBR + fq — стабильный throughput VPN при потерях/латентности.
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
EOF
  sysctl --system >/dev/null 2>&1 || true
  NEW_CC=$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)
  [ "$NEW_CC" = "bbr" ] && log "включён bbr+fq (было: $CUR_CC)" \
    || warn "не удалось включить bbr (сейчас: $NEW_CC) — модуль tcp_bbr доступен? (modprobe tcp_bbr)"
fi

# ── 2. Path MTU ─────────────────────────────────────────────────────────────
hdr "2. Path MTU до интернета"
best=0
for sz in 1472 1462 1452 1442 1432 1422 1412 1402 1392 1382 1372 1352 1300 1200; do
  if ping -M do -s "$sz" -c1 -W2 1.1.1.1 >/dev/null 2>&1; then best=$sz; break; fi
done
if [ "$best" -eq 0 ]; then
  warn "ни один размер не прошёл (ICMP режется?) — MTU не трогаю, оставляю $CUR_MTU."
  PMTU=0
else
  PMTU=$((best + 28))   # payload + ICMP(8) + IP(20)
  log "определён path MTU ≈ $PMTU (payload $best прошёл без фрагментации)"
fi

if [ "$PMTU" -gt 0 ] && [ "$PMTU" -lt "$CUR_MTU" ]; then
  hdr "3. Понижаю MTU интерфейса $CUR_MTU → $PMTU (персистентно)"
  # runtime
  ip link set dev "$IFACE" mtu "$PMTU" && log "MTU выставлен сейчас: $PMTU"
  # проверка связности после смены
  if ping -c1 -W2 1.1.1.1 >/dev/null 2>&1; then log "связность после смены MTU: ОК"; \
    else err "СВЯЗНОСТЬ ПРОПАЛА — возвращаю $CUR_MTU"; ip link set dev "$IFACE" mtu "$CUR_MTU"; exit 1; fi
  # персистентность через systemd-oneshot (netplan-agnostic, аддитивно)
  cat > /etc/systemd/system/appaz-mtu.service <<EOF
[Unit]
Description=appaz: выставить MTU $PMTU на $IFACE (path MTU датацентра < 1500)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/sbin/ip link set dev $IFACE mtu $PMTU
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable appaz-mtu.service >/dev/null 2>&1 && log "persist: appaz-mtu.service включён (переживёт ребут)"
  warn "NB: если провайдер использует netplan и переприменит конфиг — впиши mtu: $PMTU в /etc/netplan/*.yaml под $IFACE для 100% надёжности."
elif [ "$PMTU" -ge "$CUR_MTU" ] || [ "$PMTU" -eq 0 ]; then
  log "MTU не требует правки (path MTU ≥ интерфейсного $CUR_MTU или не определён)."
fi

hdr "Готово"
echo "congestion: $(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null) | qdisc: $(sysctl -n net.core.default_qdisc 2>/dev/null) | MTU $IFACE: $(cat /sys/class/net/$IFACE/mtu)"
echo "Проверь видео в приложении — буферизация должна уйти."
echo "Откат MTU: systemctl disable --now appaz-mtu.service && ip link set dev $IFACE mtu $CUR_MTU"
echo "Откат BBR: rm -f /etc/sysctl.d/99-appaz-bbr.conf && sysctl --system"
