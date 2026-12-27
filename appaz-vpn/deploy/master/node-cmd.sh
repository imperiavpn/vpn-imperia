#!/bin/bash
# ============================================================================
# node-cmd.sh — генератор команды установки ноды (с кешем токенов на мастере).
#
# Запускать НА МАСТЕРЕ. Спрашивает домен ноды, подставляет сохранённые для его
# ЗОНЫ CF-токен + общие TG-креды (или спрашивает новые и сохраняет), и печатает
# готовую команду `curl … | DOMAIN=… CF_TOKEN=… … bash` для копипаста на ноду.
# deploy.sh на ноде читает эти переменные из окружения и не задаёт эти вопросы.
#
# Секреты хранятся в root-only файле (по умолчанию
# /etc/appaz/node-deploy-secrets.env), НЕ в git и НЕ в раздаче. Токены едут на
# ноду только через твою SSH-сессию (в команде), а не через публичный канал.
#
# Конфиг (env):
#   SECRETS_FILE   где хранить креды (по умолч. /etc/appaz/node-deploy-secrets.env)
# ============================================================================
set -euo pipefail

SECRETS_FILE="${SECRETS_FILE:-/etc/appaz/node-deploy-secrets.env}"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
log(){  echo -e "${GREEN}[node-cmd]${NC} $*" >&2; }
warn(){ echo -e "${YELLOW}[node-cmd]${NC} $*" >&2; }

[ "$EUID" -eq 0 ] || { echo "Запусти от root — файл секретов root-only ($SECRETS_FILE)"; exit 1; }

mkdir -p "$(dirname "$SECRETS_FILE")"
touch "$SECRETS_FILE"; chmod 600 "$SECRETS_FILE"
# shellcheck disable=SC1090
source "$SECRETS_FILE"

# upsert KEY='value' в файл секретов (перезаписывает строку этого ключа)
save_secret(){
    local key="$1" val="$2"
    sed -i "/^${key}=/d" "$SECRETS_FILE"
    printf "%s='%s'\n" "$key" "$val" >> "$SECRETS_FILE"
    chmod 600 "$SECRETS_FILE"
}

mask(){ local s="$1"; [ "${#s}" -le 8 ] && echo "****" || echo "${s:0:4}…${s: -4}"; }

# ask <prompt> [default] -> значение в stdout (промпт в stderr)
ask(){
    local p="$1" d="${2:-}" v
    if [ -n "$d" ]; then printf '%s [%s]: ' "$p" "$d" >&2; else printf '%s: ' "$p" >&2; fi
    read -r v
    printf '%s' "${v:-$d}"
}

# get_or_ask <var-in-file> <label> <secret?0/1> -> значение в stdout
# Если сохранено — спрашивает «использовать сохранённый / ввести новый».
get_or_ask(){
    local key="$1" label="$2" secret="${3:-0}" cur ans val shown
    eval "cur=\"\${${key}-}\""
    if [ -n "$cur" ]; then
        [ "$secret" = "1" ] && shown="$(mask "$cur")" || shown="$cur"
        printf 'Есть сохранённый %s (%s). Использовать? [Y/n] ' "$label" "$shown" >&2
        read -r ans
        [[ ! "$ans" =~ ^[Nn] ]] && { printf '%s' "$cur"; return; }
    fi
    if [ "$secret" = "1" ]; then printf 'Введи %s: ' "$label" >&2; read -rs val; printf '\n' >&2
    else printf 'Введи %s: ' "$label" >&2; read -r val; fi
    save_secret "$key" "$val"
    printf '%s' "$val"
}

# --- URL раздачи (BASE_URL) — спрашиваем один раз, дальше берём сохранённый ---
if [ -z "${BASE_URL:-}" ]; then
    BASE_URL="$(ask 'URL раздачи (BASE_URL, напр. https://host/appaz-deploy/ТОКЕН)')"
    save_secret BASE_URL "$BASE_URL"
fi
BASE_URL="${BASE_URL%/}"

# --- домен ноды и его зона ---
DOMAIN="$(ask 'Домен ноды (без www, напр. fn2.appaz.xyz)')"
[ -n "$DOMAIN" ] || { echo "Домен пуст"; exit 1; }
ZONE="$(echo "$DOMAIN" | awk -F. '{ if (NF>=2) print $(NF-1)"."$NF; else print $0 }')"
ZKEY="CF_TOKEN_$(printf '%s' "$ZONE" | tr -c 'a-zA-Z0-9' '_')"
log "Зона: $ZONE   (ключ CF-токена: $ZKEY)"

# --- значения (CF-токен — по зоне; email/TG — общие) ---
EMAIL="$(get_or_ask EMAIL "Email для Let's Encrypt" 0)"
CF_TOKEN="$(get_or_ask "$ZKEY" "Cloudflare API Token для зоны $ZONE" 1)"
TG_BOT_TOKEN="$(get_or_ask TG_BOT_TOKEN "Telegram bot token" 1)"
TG_CHAT_ID="$(get_or_ask TG_CHAT_ID "Telegram chat ID" 0)"

# --- публичный ключ бэкенда (forced-command, для авто-install на ноде; M4) ---
# НЕ секрет (публичный ключ). Приоритет: env → сохранённый в SECRETS_FILE → файл
# (BACKEND_NODE_PUBKEY_FILE или /root/backend_node_key.pub). Уходит на ноду env'ом
# в команде (deploy.sh сам поставит его через install-backend-key.sh). Пусто →
# backend авто-SSH не настроится (warn ниже). Общий ОДИН ключ на все ноды.
if [ -z "${BACKEND_NODE_PUBKEY:-}" ]; then
    PUBFILE="${BACKEND_NODE_PUBKEY_FILE:-/root/backend_node_key.pub}"
    if [ -r "$PUBFILE" ]; then
        BACKEND_NODE_PUBKEY="$(cat "$PUBFILE")"
        save_secret BACKEND_NODE_PUBKEY "$BACKEND_NODE_PUBKEY"
        log "backend-pubkey взят из $PUBFILE и сохранён в $SECRETS_FILE"
    fi
fi
# Строка env для команды (с завершающим \ для переноса) — только если ключ есть.
BK_ENV=""
[ -n "${BACKEND_NODE_PUBKEY:-}" ] && BK_ENV=$'\n'"  BACKEND_NODE_PUBKEY='${BACKEND_NODE_PUBKEY}' \\"

# --- готовая команда ---
log "Секреты сохранены в $SECRETS_FILE (root-only)."
echo >&2
log "Скопируй и выполни на НОВОЙ ноде (root):"
echo >&2
cat <<EOF
curl -sSL ${BASE_URL}/bootstrap.sh | \\
  DOMAIN='${DOMAIN}' \\
  EMAIL='${EMAIL}' \\
  CF_TOKEN='${CF_TOKEN}' \\
  TG_BOT_TOKEN='${TG_BOT_TOKEN}' \\
  TG_CHAT_ID='${TG_CHAT_ID}' \\${BK_ENV}
  bash
EOF
echo >&2
warn "В команде есть секреты: не свети её в чатах, на ноде она попадёт в shell history."
warn "Останется ответить на ноде на 7 Y/n и вопросы установщика 3x-ui (SSL → вариант 3)."
if [ -z "${BACKEND_NODE_PUBKEY:-}" ]; then
    warn "BACKEND_NODE_PUBKEY не задан → backend авто-SSH на ноде НЕ настроится."
    warn "Один раз на бэкенде: scripts/setup_node_ssh_key.sh (положит pubkey), затем повтори node-cmd."
fi
