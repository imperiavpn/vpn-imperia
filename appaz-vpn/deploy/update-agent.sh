#!/bin/bash
# ============================================================================
# update-agent.sh — обновить ТОЛЬКО deploy/ (node-agent.sh + lib/) с мастера, без
# полного ре-деплоя ноды (M4 SSH-оркестрация). Нужен, когда правился
# appaz-vpn/deploy/ (напр. новый глагол node-agent.sh) и обновление надо
# раскатать на УЖЕ поднятые ноды, не гоняя deploy.sh заново.
#
# Запускать НА НОДЕ от root. node-agent.sh — не демон (вызывается свежим на
# каждый forced-command), поэтому рестарт сервисов НЕ нужен: следующий SSH-вызов
# берёт новый код. Идемпотентно, sha256-проверка тарбола (как bootstrap).
#
#   bash /opt/appaz-vpn/deploy/update-agent.sh https://МАСТЕР/appaz-deploy/<TOKEN>
#   BASE_URL=https://МАСТЕР/appaz-deploy/<TOKEN> bash update-agent.sh
#
# BASE_URL — ТОТ ЖЕ, под которым нода поднята (master-serve, см. docs/08). Git на
# ноду НЕ ставится и монорепо НЕ клонируется — тянем только тарбол appaz-vpn/.
# ============================================================================
set -euo pipefail

BASE_URL="${1:-${BASE_URL:-}}"
if [[ "$BASE_URL" == --stdin ]]; then IFS= read -r BASE_URL; fi
BASE_URL="${BASE_URL%/}"
WORKDIR="${WORKDIR:-/opt/appaz-vpn}"     # куда распакована appaz-vpn на ноде

RED='\033[0;31m'; GREEN='\033[0;32m'; NC='\033[0m'
log(){ echo -e "${GREEN}[update-agent]${NC} $*"; }
err(){ echo -e "${RED}[update-agent]${NC} $*" >&2; }

[ "$EUID" -eq 0 ] || { err "запусти от root"; exit 1; }
[[ "$BASE_URL" =~ ^https://[a-zA-Z0-9.-]+(:[0-9]+)?/[a-zA-Z0-9_./~-]+$ ]] ||
    { err "Требуется HTTPS URL раздачи мастера"; exit 1; }
command -v curl >/dev/null 2>&1 || { err "нет curl"; exit 1; }
command -v tar  >/dev/null 2>&1 || { err "нет tar"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

log "Качаю тарбол с мастера"
download(){
    printf 'url = "%s/%s"\n' "$BASE_URL" "$1" |
        curl -q --proto '=https' --noproxy '*' -fsS --max-time 12 --config - -o "$2"
}
download appaz-vpn.tar.gz "$TMP/av.tgz"
download appaz-vpn.tar.gz.sha256 "$TMP/av.sha256"

EXP="$(tr -d '[:space:]' < "$TMP/av.sha256")"
ACT="$(sha256sum "$TMP/av.tgz" | awk '{print $1}')"
[ "$EXP" = "$ACT" ] || { err "sha256 тарбола не совпал (ожидался $EXP, получен $ACT)"; exit 1; }
log "✓ Тарбол целый: ${ACT:0:16}…"

# Внутри архива префикс appaz-vpn/ → распаковка appaz-vpn/deploy в dirname(WORKDIR)
# кладёт файлы в $WORKDIR/deploy. Обновляем ТОЛЬКО deploy/ (nginx/website/… не трогаем).
log "Обновляю $WORKDIR/deploy"
tar xzf "$TMP/av.tgz" -C "$(dirname "$WORKDIR")" appaz-vpn/deploy
[ -f "$WORKDIR/deploy/node-agent.sh" ] || { err "в тарболе нет deploy/node-agent.sh — публикация битая?"; exit 1; }
chmod +x "$WORKDIR"/deploy/*.sh "$WORKDIR"/deploy/lib/*.sh 2>/dev/null || true

log "✓ Готово: $WORKDIR/deploy обновлён (node-agent.sh + lib). Рестарт не нужен —"
log "  forced-command берёт новый скрипт на следующем SSH-вызове бэкенда."
log "  Проверка с биллинга:  ssh -i <backend_key> -p <SSH_PORT> root@<нода> dump-config"
