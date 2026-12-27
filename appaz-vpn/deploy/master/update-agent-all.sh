#!/bin/bash
# ============================================================================
# update-agent-all.sh — обновить node-agent на ВСЕХ нодах ОДНОЙ командой с мастера.
#
# Читает список нод из NODES_FILE (дефолт /etc/appaz/nodes.list) и по личному
# root-SSH мастера (НЕ forced-command бэкенда) гоняет на каждой ноде штатный
# deploy/update-agent.sh — тот сам качает свежий тарбол с мастера и подменяет
# deploy/ (node-agent.sh + lib). Ошибка на одной ноде не останавливает остальные;
# в конце — сводка.
#
# ПЕРЕД запуском на мастере переупакуй тарбол (иначе ноды тянут старое):
#     bash deploy/master/publish.sh          # (с PUBLISH_DIR/BASE_URL, см. его хедер)
#     bash deploy/master/update-agent-all.sh  # разослать на все ноды
#
# Формат NODES_FILE — по строке на ноду:  <host|ip|ssh-alias> [ssh_port]
#   '#' — комментарий, пустые строки игнорируются. Порт по умолчанию 22.
#   Если у тебя есть ~/.ssh/config с Host-алиасами — впиши АЛИАСЫ (порт можно
#   опустить, ssh возьмёт его из конфига). Пример — nodes.list.example рядом.
#
# BASE_URL берётся из env или /etc/appaz/node-deploy-secrets.env (ключ BASE_URL).
# Переменные окружения (все опциональны):
#   NODES_FILE  список нод            (дефолт /etc/appaz/nodes.list)
#   BASE_URL    URL раздачи мастера   (дефолт — из node-deploy-secrets.env)
#   SSH_USER    юзер на нодах         (дефолт root)
#   SSH_PORT    порт по умолчанию     (дефолт 22; перебивается 2-й колонкой)
#   ONLY        обновить только эти хосты (comma-sep) — для точечного прогона
# ============================================================================
set -uo pipefail   # без -e: одна нода упала — идём дальше, копим статус

NODES_FILE="${NODES_FILE:-/etc/appaz/nodes.list}"
SECRETS="${SECRETS:-/etc/appaz/node-deploy-secrets.env}"
SSH_USER="${SSH_USER:-root}"
DEF_PORT="${SSH_PORT:-22}"
ONLY="${ONLY:-}"
# accept-new: не спотыкаться на первом коннекте к новой ноде, но и не игнорить
# смену ключа (защита от MITM). ConnectTimeout — не висеть на мёртвой ноде.
SSH_OPTS=(-o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o BatchMode=yes)

GREEN='\033[0;32m'; RED='\033[0;31m'; YEL='\033[0;33m'; NC='\033[0m'
log(){ echo -e "${GREEN}[update-all]${NC} $*"; }
err(){ echo -e "${RED}[update-all]${NC} $*" >&2; }

# BASE_URL: env → секреты мастера (там он уже лежит после настройки раздачи)
if [ -z "${BASE_URL:-}" ] && [ -f "$SECRETS" ]; then
    BASE_URL="$(grep -E '^BASE_URL=' "$SECRETS" | head -1 | cut -d= -f2- | tr -d "'\"")"
fi
[ -n "${BASE_URL:-}" ] || { err "BASE_URL не задан (env или $SECRETS)"; exit 1; }
BASE_URL="${BASE_URL%/}"
[ -f "$NODES_FILE" ] || {
    err "Список нод $NODES_FILE не найден."
    err "Создай его: по строке на ноду — '<host|ip|ssh-alias> [ssh_port]' (см. nodes.list.example)."
    exit 1
}

# ONLY → множество для фильтра точечного прогона
declare -A only_set=()
if [ -n "$ONLY" ]; then
    IFS=',' read -ra _o <<< "$ONLY"
    for h in "${_o[@]}"; do only_set["$(echo "$h" | tr -d '[:space:]')"]=1; done
fi

log "BASE_URL = $BASE_URL"
log "Список   = $NODES_FILE${ONLY:+  (только: $ONLY)}"
echo

ok=0; fail=0; skip=0; failed=""
while read -r host port _rest || [ -n "${host:-}" ]; do
    host="${host:-}"
    [ -z "$host" ] && continue
    case "$host" in \#*) continue;; esac
    [ -n "$ONLY" ] && [ -z "${only_set[$host]:-}" ] && { skip=$((skip+1)); continue; }
    port="${port:-$DEF_PORT}"

    printf '%b\n' "${YEL}→ ${host}:${port}${NC}"
    # -q update-agent.sh печатает свой прогресс сам; мы только маркируем ноду.
    if ssh "${SSH_OPTS[@]}" -p "$port" "${SSH_USER}@${host}" \
        "bash /opt/appaz-vpn/deploy/update-agent.sh '$BASE_URL'"; then
        ok=$((ok+1))
    else
        rc=$?
        fail=$((fail+1)); failed="$failed ${host}:${port}"
        err "  ✗ ${host} — update-agent не прошёл (ssh/скрипт rc=$rc)"
    fi
    echo
done < "$NODES_FILE"

log "Готово: обновлено ${ok}, ошибок ${fail}, пропущено ${skip}.${failed:+ Проблемные:${failed}}"
[ "$fail" = 0 ]
