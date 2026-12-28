#!/bin/bash
# ============================================================================
# install-backend-key.sh — ставит forced-command SSH-ключ бэкенда на ноду (M4).
#
# Запускать НА НОДЕ от root (руками или из bootstrap/deploy). Идемпотентно.
# Восстанавливает инвариант: ключ бэкенда в authorized_keys умеет запускать
# ТОЛЬКО node-agent.sh (least privilege), с отключёнными pty/forwarding.
#
# Публичный ключ бэкенда — аргументом (строка или путь к файлу) или в
# $BACKEND_PUBKEY. Сам агент — $AGENT_PATH (дефолт из штатной раскладки).
#
# Пример:  bash install-backend-key.sh 'ssh-ed25519 AAAA… backend@imperia'
# ============================================================================
set -euo pipefail

AGENT="${AGENT_PATH:-/opt/vpn-imperia/deploy/node-agent.sh}"
AK="${AUTH_KEYS:-/root/.ssh/authorized_keys}"
PUB="${1:-${BACKEND_PUBKEY:-}}"

[ -f "$AGENT" ] || { echo "[✗] нет $AGENT — сперва разверни vpn-imperia (или задай AGENT_PATH)"; exit 1; }
[ -n "$PUB" ]   || { echo "[✗] укажи публичный ключ: install-backend-key.sh 'ssh-ed25519 AAAA… backend@imperia'"; exit 1; }
[ -f "$PUB" ] && PUB="$(cat "$PUB")"     # передали путь к файлу — прочитать

# тип+материал (без comment) — для дедупа/обновления строки
KEYID="$(awk '{print $1" "$2}' <<<"$PUB")"
[ -n "${KEYID// /}" ] || { echo "[✗] не похоже на публичный ключ: $PUB"; exit 1; }

OPTS='no-pty,no-port-forwarding,no-X11-forwarding,no-agent-forwarding'
if [[ -n "${MASTER_IPV4:-}" ]]; then
  [[ "$MASTER_IPV4" =~ ^[0-9.]+$ ]] || exit 2
  OPTS="restrict,from=\"$MASTER_IPV4\""
fi
LINE="command=\"$AGENT\",$OPTS $PUB"

install -d -m 700 "$(dirname "$AK")"
touch "$AK"; chmod 600 "$AK"
# убрать прежнюю строку этого ключа (мог смениться путь агента/опции), затем добавить
if grep -qF "$KEYID" "$AK" 2>/dev/null; then
  grep -vF "$KEYID" "$AK" > "$AK.tmp" || true    # пусто (все строки — этот ключ) = ок
  mv "$AK.tmp" "$AK"; chmod 600 "$AK"
fi
printf '%s\n' "$LINE" >> "$AK"
echo "[+] forced-command ключ бэкенда установлен в $AK → $AGENT"
echo "    проверка: ssh -i <backend_key> -p <SSH_PORT> root@<нода> ping   # ждём {\"ok\":true,…\"pong\"…}"
