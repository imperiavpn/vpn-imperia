#!/bin/bash
# test-setup-egress.sh — offline-тест setup-egress.sh (IPIP egress exit→бек).
# БЕЗ root/сети: фейковые ip/iptables/ufw/sysctl/ss/sshd в PATH (логируют argv),
# APPAZ_EGRESS_TEST=1. Проверяет план (dry-run) и факт-команды (apply) для ОБЕИХ
# ролей, валидацию и remove:
#   1) via dry-run: IPIP + 3×ip rule (90/100/200) + connmark (set/restore) + route table;
#   2) gw  dry-run: FORWARD + MASQUERADE(! -s wanip) + ufw deny/allow from exit/ssh;
#   3) валидация: плохой ROLE/PEER_IP/без TUN_LOCAL → rc!=0;
#   4) via apply: туннель создан, ip rule fwmark→main, connmark в mangle;
#   5) gw  apply: MASQUERADE на WAN, ufw default deny incoming;
#   6) remove: ip link del + снятие правил (rc=0).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../setup-egress.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }

TMP="$(mktemp -d)"; BIN="$TMP/bin"; mkdir -p "$BIN"; trap 'rm -rf "$TMP"' EXIT
LOG="$TMP/cmd.log"

cat > "$BIN/ip" <<'EOF'
#!/bin/bash
echo "ip $*" >> "$FAKE_LOG"
case "$*" in
  "route show default") echo "default via 10.0.0.1 dev eth0 proto static" ;;
  *"addr show dev eth0"*) echo "    inet 203.0.113.50/24 brd 203.0.113.255 scope global eth0" ;;
  *"route get"*) echo "1.1.1.1 via 10.0.0.1 dev eth0 src 203.0.113.50 uid 0" ;;
  # tunnel show: при FAKE_CONFLICT_TUN эмулируем РУЧНОЙ ipip-туннель к тому же беку (peer
  # 203.0.113.9 в VIA_ENV) под ДРУГИМ именем — его должен снести strip_conflicting_tunnels.
  *"tunnel show"*) [ -n "${FAKE_CONFLICT_TUN:-}" ] && printf 'tunl0: ip/ip  remote any  local any  ttl inherit\noldmanual: ip/ip  remote 203.0.113.9  local 203.0.113.50  ttl inherit\n' ;;
  "rule"*|*" -S "*) : ;;
esac
exit 0
EOF
cat > "$BIN/iptables" <<'EOF'
#!/bin/bash
echo "iptables $*" >> "$FAKE_LOG"
# -S возвращает пусто (нет наших прежних строк → strip-цикл не крутится)
case "$*" in *"-S "*) exit 0;; esac
exit 0
EOF
for b in ufw sysctl ss sshd; do
  cat > "$BIN/$b" <<EOF
#!/bin/bash
echo "$b \$*" >> "\$FAKE_LOG"
exit 0
EOF
done
# fake getent: ahostsv4 <host> → IP из карты FAKE_RESOLVE="host1=ip1 host2=ip2"
cat > "$BIN/getent" <<'EOF'
#!/bin/bash
if [ "$1" = "ahostsv4" ]; then
  for pair in ${FAKE_RESOLVE:-}; do
    [ "$2" = "${pair%%=*}" ] && echo "${pair##*=} STREAM $2"
  done
fi
exit 0
EOF
chmod +x "$BIN"/*
export PATH="$BIN:$PATH" FAKE_LOG="$LOG"
export APPAZ_EGRESS_TEST=1 APPAZ_EGRESS_SYSCTL="$TMP/sysctl.conf" APPAZ_RT_TABLES="$TMP/rt_tables"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
VIA_ENV=(ROLE=via PEER_IP=203.0.113.9 TUN_NAME=siha-egress TUN_LOCAL=10.201.5.2/30 TUN_REMOTE=10.201.5.1 TABLE_ID=51 FWMARK=0x1)
GW_ENV=(ROLE=gw PEER_IP=203.0.113.50 TUN_NAME=siha-egr-5 TUN_LOCAL=10.201.5.1/30 TUN_REMOTE=10.201.5.2 SSH_PORTS=1922)

echo "== 1) via dry-run — план (IPIP + policy-route + connmark) =="
OUT=$(env "${VIA_ENV[@]}" DRY_RUN=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'mode ipip local %WANIP% remote 203.0.113.9' && ok "IPIP-туннель в плане" || bad "нет IPIP ($OUT)"
echo "$OUT" | grep -q 'ip rule add to 203.0.113.9 table main pref 90' && ok "ip rule to peer→main (анти-петля)" || bad "нет rule pref 90"
echo "$OUT" | grep -q 'ip rule add fwmark 0x1 table main pref 100' && ok "ip rule fwmark→main (ответы входящим)" || bad "нет rule pref 100"
echo "$OUT" | grep -q 'ip rule add table 51 pref 200' && ok "ip rule default→туннель pref 200" || bad "нет rule pref 200"
echo "$OUT" | grep -q 'ip route add default dev siha-egress table 51' && ok "default route в таблице 51" || bad "нет default route"
echo "$OUT" | grep -q 'conntrack --ctdir ORIGINAL .*CONNMARK --set-mark 0x1' && ok "connmark set на входящих" || bad "нет connmark set"
echo "$OUT" | grep -q 'OUTPUT .*CONNMARK --restore-mark' && ok "connmark restore на OUTPUT" || bad "нет connmark restore"

echo "== 1b) via + MASTER_IPS — к мастеру ПРЯМО (deploy-прокси нода не гонит мастер через туннель) =="
OUT=$(env "${VIA_ENV[@]}" MASTER_IPS="198.51.100.7 198.51.100.8" DRY_RUN=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'ip rule add to 198.51.100.7 table main pref 90' && ok "master-IP #1 → main" || bad "нет rule для master #1: $OUT"
echo "$OUT" | grep -q 'ip rule add to 198.51.100.8 table main pref 90' && ok "master-IP #2 → main" || bad "нет rule для master #2"
# битый master-IP отфильтрован (is_ipv4), не ломает план
OUT2=$(env "${VIA_ENV[@]}" MASTER_IPS="bad.ip 198.51.100.9" DRY_RUN=1 bash "$AGENT" 2>&1)
echo "$OUT2" | grep -q 'ip rule add to 198.51.100.9 table main pref 90' && ! echo "$OUT2" | grep -q 'to bad.ip' \
  && ok "битый master-IP отфильтрован, валидный применён" || bad "фильтр master-IP сломан: $OUT2"

echo "== 1c) via + MASTER_HOSTS — нода РЕЗОЛВИТ хост САМА → direct (надёжнее master-резолва) =="
OUT=$(env "${VIA_ENV[@]}" MASTER_HOSTS="stability.example" FAKE_RESOLVE="stability.example=198.51.100.27" DRY_RUN=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'ip rule add to 198.51.100.27 table main pref 90' && ok "MASTER_HOSTS резолвится на ноде → direct" || bad "нет rule для резолва хоста: $OUT"

echo "== 2) gw dry-run — план (FORWARD + MASQUERADE + ufw lockdown) =="
OUT=$(env "${GW_ENV[@]}" DRY_RUN=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'FORWARD -i siha-egr-5 -o eth0 .*ACCEPT' && ok "FORWARD туннель→WAN" || bad "нет FORWARD ($OUT)"
echo "$OUT" | grep -q 'POSTROUTING -o eth0 ! -s %WANIP% .*MASQUERADE' && ok "MASQUERADE (кроме своего WAN-IP)" || bad "нет MASQUERADE"
echo "$OUT" | grep -q 'ufw default deny incoming' && ok "ufw default deny incoming" || bad "нет deny incoming"
echo "$OUT" | grep -q 'ufw allow from 203.0.113.50' && ok "ufw allow от exit (IPIP)" || bad "нет allow from exit"
echo "$OUT" | grep -q 'ufw allow 1922/tcp' && ok "ufw allow SSH 1922" || bad "нет allow SSH"

echo "== 3) валидация → rc!=0 =="
env ROLE=bogus PEER_IP=1.2.3.4 TUN_LOCAL=10.0.0.1/30 TUN_REMOTE=10.0.0.2 DRY_RUN=1 bash "$AGENT" >/dev/null 2>&1 && bad "принял плохой ROLE" || ok "плохой ROLE → rc!=0"
env ROLE=via PEER_IP=999.1.1.1 TUN_LOCAL=10.0.0.1/30 TUN_REMOTE=10.0.0.2 DRY_RUN=1 bash "$AGENT" >/dev/null 2>&1 && bad "принял битый PEER_IP" || ok "битый PEER_IP → rc!=0"
env ROLE=via PEER_IP=1.2.3.4 TUN_REMOTE=10.0.0.2 DRY_RUN=1 bash "$AGENT" >/dev/null 2>&1 && bad "принял без TUN_LOCAL" || ok "без TUN_LOCAL → rc!=0"

echo "== 4) via apply — туннель + policy-route + connmark по факту =="
: > "$LOG"
env "${VIA_ENV[@]}" DRY_RUN=0 bash "$AGENT" >/dev/null 2>&1; rc=$?
[ "$rc" = 0 ] && ok "rc=0" || bad "rc=$rc"
grep -q 'ip tunnel add siha-egress mode ipip local 203.0.113.50 remote 203.0.113.9' "$LOG" && ok "туннель создан с реальным WAN-IP" || bad "нет создания туннеля ($(grep 'tunnel add' "$LOG"))"
grep -q 'ip rule add fwmark 0x1 table main pref 100' "$LOG" && ok "ip rule fwmark→main применён" || bad "нет ip rule fwmark"
grep -q 'iptables -t mangle -A PREROUTING -i eth0 .*--set-mark 0x1' "$LOG" && ok "connmark set-mark применён" || bad "нет connmark set"
grep -q 'ip route replace default dev siha-egress table 51' "$LOG" && ok "default route в таблице применён" || bad "нет route replace"

echo "== 4b) via APPLY ставит master-direct правило ПО ФАКТУ (регресс: apply-ветка его не ставила) =="
: > "$LOG"
env "${VIA_ENV[@]}" MASTER_IPS="198.51.100.7" MASTER_HOSTS="stability.example" \
  FAKE_RESOLVE="stability.example=198.51.100.27" DRY_RUN=0 bash "$AGENT" >/dev/null 2>&1
grep -q 'ip rule add to 198.51.100.7 table main pref 90' "$LOG" && ok "master-IP → main ПРИМЕНЁН" || bad "apply не поставил master-IP: $(grep 'rule add' "$LOG")"
grep -q 'ip rule add to 198.51.100.27 table main pref 90' "$LOG" && ok "резолв MASTER_HOSTS → main ПРИМЕНЁН" || bad "apply не поставил резолв хоста"

echo "== split-horizon: skip local answers and keep valid IPs =="
: > "$LOG"
env "${VIA_ENV[@]}" MASTER_IPS="127.0.0.1 198.51.100.7 127.0.0.9" MASTER_HOSTS="stability.example" \
 FAKE_RESOLVE="stability.example=198.51.100.7" DRY_RUN=0 bash "$AGENT" >/dev/null 2>&1
[[ $(grep -c 'rule add to 198.51.100.7 table main pref 90' "$LOG") == 1 ]] &&
 ! grep -q 'rule add to 127[.]' "$LOG" && ok "без loopback и дублей" || bad "некорректная фильтрация"
echo "== 4c) via APPLY сносит РУЧНОЙ конфликтующий ipip-туннель к тому же беку (идемпотентность) =="
: > "$LOG"
env "${VIA_ENV[@]}" FAKE_CONFLICT_TUN=1 DRY_RUN=0 bash "$AGENT" >/dev/null 2>&1; rc=$?
[ "$rc" = 0 ] && ok "rc=0 (конфликт разрулен, не упал)" || bad "rc=$rc (упал на конфликте)"
grep -q 'ip link del oldmanual' "$LOG" && ok "чужой ipip-туннель 'oldmanual' (remote=бек) снесён" || bad "не снёс конфликтующий туннель: $(grep 'link del' "$LOG")"
grep -q 'ip link del tunl0' "$LOG" && bad "НЕЛЬЗЯ сносить tunl0 (remote any)" || ok "tunl0 не тронут"
grep -q 'ip link del siha-egress' "$LOG" && ok "наш туннель тоже пере-создан (link del siha-egress)" || bad "наш туннель не сброшен"

echo "== 5) gw apply — MASQUERADE + ufw lockdown по факту =="
: > "$LOG"
env "${GW_ENV[@]}" DRY_RUN=0 bash "$AGENT" >/dev/null 2>&1; rc=$?
[ "$rc" = 0 ] && ok "rc=0" || bad "rc=$rc"
grep -q 'iptables -t nat -A POSTROUTING -o eth0 ! -s 203.0.113.50 .*MASQUERADE' "$LOG" && ok "MASQUERADE на WAN применён" || bad "нет MASQUERADE ($(grep MASQUERADE "$LOG"))"
grep -q 'ufw default deny incoming' "$LOG" && ok "ufw default deny incoming применён" || bad "нет deny incoming"
grep -q 'ufw allow from 203.0.113.50' "$LOG" && ok "ufw allow от exit применён" || bad "нет allow from exit"

echo "== 6) remove — туннель и правила сняты (rc=0) =="
: > "$LOG"
env "${VIA_ENV[@]}" REMOVE=1 DRY_RUN=0 bash "$AGENT" >/dev/null 2>&1; rc=$?
[ "$rc" = 0 ] && ok "remove rc=0" || bad "remove rc=$rc"
grep -q 'ip link del siha-egress' "$LOG" && ok "туннель удалён при remove" || bad "нет link del"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ PASS" || echo "ЕСТЬ ПРОВАЛЫ"
exit "$FAILED"
