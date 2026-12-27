#!/bin/bash
# ============================================================================
# node-stability.sh — READ-ONLY диагностика нестабильности/тормозов ноды.
# Ищет узкое место: сама нода/датацентр vs путь до клиента (ТСПУ/маршрут).
# Гоняй на ПРОБЛЕМНОЙ и на РАБОЧЕЙ ноде — сравнивай цифры. Ничего не меняет.
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
B='\033[0;34m'; G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; N='\033[0m'
hdr(){ echo -e "\n${B}══════ $* ══════${N}"; }
ok(){ echo -e "  ${G}✓${N} $*"; }
warn(){ echo -e "  ${Y}!${N} $*"; }
bad(){ echo -e "  ${R}✗${N} $*"; }

echo -e "${B}#### node-stability: $(hostname) — $(date '+%F %T') ####${N}"
IFACE=$(ip route 2>/dev/null | awk '/default/{print $5; exit}')

# ── 1. Нагрузка / CPU / RAM ─────────────────────────────────────────────────
hdr "1. Нагрузка"
echo "  $(uptime)"
echo "  CPU cores: $(nproc)"
free -h 2>/dev/null | awk 'NR<=2{print "  "$0}'
echo "  --- топ-5 по CPU ---"
ps -eo pcpu,pmem,comm --sort=-pcpu 2>/dev/null | head -6 | sed 's/^/  /'

# ── 2. conntrack (КЛЮЧ для hopping-нод) ─────────────────────────────────────
hdr "2. conntrack (переполнение = дропы пакетов)"
CC=$(cat /proc/sys/net/netfilter/nf_conntrack_count 2>/dev/null)
CM=$(cat /proc/sys/net/netfilter/nf_conntrack_max 2>/dev/null)
if [ -n "$CC" ] && [ -n "$CM" ]; then
  PCT=$(( CC * 100 / (CM>0?CM:1) ))
  echo "  используется: $CC / $CM  (${PCT}%)"
  [ "$PCT" -ge 80 ] && bad "conntrack ≥80% — вероятны дропы! (поднять nf_conntrack_max)" || ok "conntrack в норме"
else warn "nf_conntrack не читается (модуль не загружен?)"; fi
# дропы из-за переполнения таблицы
DROPS=$(dmesg 2>/dev/null | grep -ci 'nf_conntrack: table full' || true)
[ "${DROPS:-0}" -gt 0 ] && bad "в dmesg $DROPS раз(а) 'nf_conntrack: table full' — таблица переполнялась!" || ok "в dmesg переполнений conntrack нет"

# ── 3. TCP-ретрансмиты и ошибки (потери на egress) ──────────────────────────
hdr "3. TCP retransmit / ошибки"
if command -v nstat >/dev/null 2>&1; then
  nstat -az 2>/dev/null | awk '/TcpRetransSegs|TcpOutSegs|TcpInSegs|TcpExtTCPLostRetransmit|TcpExtListenDrops|UdpInErrors|UdpRcvbufErrors/{print "  "$1" = "$2}'
fi
echo "  --- NIC ($IFACE) errors/drops ---"
ip -s link show "$IFACE" 2>/dev/null | sed 's/^/  /'

# ── 4. MTU / фрагментация ───────────────────────────────────────────────────
hdr "4. MTU до интернета"
echo "  MTU интерфейса $IFACE: $(cat /sys/class/net/$IFACE/mtu 2>/dev/null)"
for sz in 1472 1400 1300; do
  if ping -M do -s "$sz" -c1 -W2 1.1.1.1 >/dev/null 2>&1; then
    ok "проходит без фрагментации payload=$sz (≈MTU $((sz+28)))"; break
  else warn "payload=$sz НЕ проходит (MTU < $((sz+28)))"; fi
done

# ── 5. Латентность и потери до интернета ────────────────────────────────────
hdr "5. Ping/loss (нода → интернет)"
for tgt in 1.1.1.1 8.8.8.8; do
  line=$(ping -c 20 -i 0.2 -W2 "$tgt" 2>/dev/null | tail -2)
  echo "  $tgt:"; echo "$line" | sed 's/^/    /'
done
command -v mtr >/dev/null 2>&1 || { warn "ставлю mtr для трассы потерь по хопам"; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq mtr-tiny </dev/null >/dev/null 2>&1 || true; }
if command -v mtr >/dev/null 2>&1; then
  echo "  --- mtr до 1.1.1.1 (Loss% по хопам) ---"
  mtr -n -r -c 20 1.1.1.1 2>/dev/null | sed 's/^/  /'
fi

# ── 6. Egress-скорость (нода → интернет) ────────────────────────────────────
hdr "6. Скорость egress (нода → CDN)"
echo "  качаю ~50 МБ с Cloudflare..."
SPD=$(curl -s -o /dev/null -w '%{speed_download}' --max-time 30 \
      "https://speed.cloudflare.com/__down?bytes=50000000" 2>/dev/null || echo 0)
MBPS=$(awk "BEGIN{printf \"%.1f\", $SPD*8/1000000}")
echo "  download: ${MBPS} Mbit/s"
awk "BEGIN{exit !($MBPS < 50)}" && bad "egress ноды медленный (<50 Mbit/s) → похоже на нода/датацентр" \
  || ok "egress ноды нормальный (если у клиента всё равно тормозит — режут путь РФ→нода: ТСПУ/маршрут)"

# ── 7. sysctl-буферы (важно для QUIC/Hysteria) ──────────────────────────────
hdr "7. Сетевые буферы (для UDP/QUIC)"
for k in net.core.rmem_max net.core.wmem_max net.core.default_qdisc net.ipv4.tcp_congestion_control; do
  echo "  $k = $(sysctl -n $k 2>/dev/null)"
done

hdr "Итог"
echo "Сравни с рабочей нодой. Грубая логика:"
echo "  • conntrack ≥80% / 'table full'      → переполнение (hopping) → поднять nf_conntrack_max."
echo "  • egress <50 Mbit/s или высокий Loss  → сама нода/датацентр/пиринг."
echo "  • egress норм + низкий Loss локально, а у клиента тормозит → режут путь РФ→нода (ТСПУ/маршрут IP)."
echo "  • MTU < 1500 (payload<1472)           → фрагментация, тюнить MTU/clamp."
