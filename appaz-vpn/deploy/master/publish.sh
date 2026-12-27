#!/bin/bash
# ============================================================================
# publish.sh — публикация appaz-vpn/ с МАСТЕРА для раздачи нодам по HTTPS.
#
# Запускать НА МАСТЕРЕ (там, где лежит актуальный клон монорепы vpn-billing).
# Пакует ТОЛЬКО подкаталог appaz-vpn/ в тарбол и кладёт его + node-bootstrap
# в каталог, который отдаёт nginx. Бэкенд биллинга в тарбол НЕ попадает —
# даже при утечке эндпоинта нода/чужой получат только appaz-vpn/.
#
# Конфиг через env (или экспортни перед запуском):
#   REPO_DIR     клон монорепы на мастере        (по умолч. /opt/vpn-billing)
#   PUBLISH_DIR  каталог, который отдаёт nginx    (ОБЯЗАТЕЛЬНО)
#                — используй неугадываемый сегмент-«токен», напр.
#                  /var/www/appaz-deploy/8f3c1a9e0b.../
#   BASE_URL     как ноды видят PUBLISH_DIR       (ОБЯЗАТЕЛЬНО)
#                напр. https://sihavpn.site/appaz-deploy/8f3c1a9e0b...
#   PULL         git pull перед публикацией       (по умолч. 1)
#
# Пример:
#   PUBLISH_DIR=/var/www/appaz-deploy/8f3c1a9e0b \
#   BASE_URL=https://sihavpn.site/appaz-deploy/8f3c1a9e0b \
#   bash deploy/master/publish.sh
# ============================================================================
set -euo pipefail

REPO_DIR="${REPO_DIR:-/opt/vpn-billing}"
PUBLISH_DIR="${PUBLISH_DIR:?Задай PUBLISH_DIR — каталог, который отдаёт nginx}"
BASE_URL="${BASE_URL:?Задай BASE_URL — как ноды видят PUBLISH_DIR (https://host/appaz-deploy/TOKEN)}"
PULL="${PULL:-1}"
SUBDIR="appaz-vpn"
BASE_URL="${BASE_URL%/}"   # без завершающего слэша

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[0;33m'; NC='\033[0m'
log(){ echo -e "${GREEN}[publish]${NC} $*"; }
err(){ echo -e "${RED}[publish]${NC} $*" >&2; }
# warn — НЕфатальное предупреждение (pubkey не найден и т.п.). Без него `warn ...`
# падал «command not found» → под set -e publish.sh крашился (exit 127) ещё ДО печати
# «Опубликовано», хотя тарбол уже собран — админская «Опубликовать все» показывала провал.
warn(){ echo -e "${YELLOW}[publish]${NC} $*" >&2; }

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE="$SELF_DIR/bootstrap-node.sh.template"

[ -d "$REPO_DIR/$SUBDIR" ] || { err "$REPO_DIR/$SUBDIR не найден — сначала склонируй монорепу в $REPO_DIR"; exit 1; }
[ -f "$TEMPLATE" ]         || { err "Шаблон $TEMPLATE не найден"; exit 1; }

if [ "$PULL" = "1" ]; then
    log "git pull в $REPO_DIR"
    git -C "$REPO_DIR" pull --ff-only
fi

# Целостность deploy.sh (тот же контроль, что и на ноде) — не публикуем битое
EXP="$(tr -d '[:space:]' < "$REPO_DIR/$SUBDIR/deploy/deploy.sh.sha256")"
ACT="$(sha256sum "$REPO_DIR/$SUBDIR/deploy/deploy.sh" | awk '{print $1}')"
[ "$EXP" = "$ACT" ] || { err "SHA256 deploy.sh не совпал — кто-то правил deploy.sh без пересчёта хеша? Прерываю."; exit 1; }

mkdir -p "$PUBLISH_DIR"

# 1) Тарбол ТОЛЬКО appaz-vpn/ (появится префикс appaz-vpn/ внутри архива)
log "Пакую $SUBDIR/ -> appaz-vpn.tar.gz"
tar czf "$PUBLISH_DIR/appaz-vpn.tar.gz" -C "$REPO_DIR" "$SUBDIR"
sha256sum "$PUBLISH_DIR/appaz-vpn.tar.gz" | awk '{print $1}' > "$PUBLISH_DIR/appaz-vpn.tar.gz.sha256"

# 2) node-bootstrap с зашитым BASE_URL
# MASTER_API_HOST — стабильный хост нода→мастер API (EDGE_MASTER_ADDR). Пусто → нода берёт
# host из BASE_URL (обратная совместимость). Биллинг передаёт его в publish_env.
MASTER_API_HOST="${MASTER_API_HOST:-}"
log "Рендерю bootstrap.sh для нод (BASE_URL=$BASE_URL, API-host=${MASTER_API_HOST:-из BASE_URL})"
sed -e "s|@BASE_URL@|$BASE_URL|g" -e "s|@MASTER_API_HOST@|$MASTER_API_HOST|g" \
    "$TEMPLATE" > "$PUBLISH_DIR/bootstrap.sh"

chmod 0644 "$PUBLISH_DIR/appaz-vpn.tar.gz" "$PUBLISH_DIR/appaz-vpn.tar.gz.sha256" "$PUBLISH_DIR/bootstrap.sh"

# 3) Публичный backend-ключ (forced-command) — чтобы ГОЛЫЙ one-liner тоже подтянул
#    его и нода сразу управлялась мастером по SSH (иначе ключ инжектит ТОЛЬКО
#    node-cmd.sh → bootstrap без него оставлял ноду без backend-SSH, см.
#    bootstrap-node.sh.template §backend-key). Это ПУБЛИЧНЫЙ ключ (не приватный
#    вход на мастер) — отдавать по HTTPS безопасно; forced-command+no-pty делают
#    его бесполезным без приватного ключа бэкенда (в credstore). Источник — тот же,
#    что у node-cmd.sh (BACKEND_NODE_PUBKEY_FILE или /root/backend_node_key.pub).
# PUBLISH_PUBKEY: 1 (деф) — класть pubkey в раздачу (нода подтянет backend-SSH);
# 0 — НЕ класть + убрать если был (осознанно «ручная» нода без backend-SSH). Это
# тумблер из админки (2.2): пер-токен выбор «подключать ноду к мастеру по SSH».
PUBLISH_PUBKEY="${PUBLISH_PUBKEY:-1}"
PUBKEY_SRC="${BACKEND_NODE_PUBKEY_FILE:-/root/backend_node_key.pub}"
if [ "$PUBLISH_PUBKEY" != "1" ]; then
    rm -f "$PUBLISH_DIR/backend_node_key.pub" 2>/dev/null || true
    log "backend-pubkey НЕ публикуется (PUBLISH_PUBKEY=$PUBLISH_PUBKEY) — нода без backend-SSH (осознанно)"
elif [ -s "$PUBKEY_SRC" ]; then
    install -m 0644 "$PUBKEY_SRC" "$PUBLISH_DIR/backend_node_key.pub"
    log "✓ backend-pubkey опубликован ($PUBKEY_SRC → backend_node_key.pub)"
else
    # Не фейлим публикацию: мастер мог ещё не завести ключ. Но предупредим — иначе
    # ноды с голого one-liner не будут управляться по SSH (как было в Bug #4).
    rm -f "$PUBLISH_DIR/backend_node_key.pub" 2>/dev/null || true
    warn "backend-pubkey НЕ найден ($PUBKEY_SRC) → ноды с голого one-liner не подтянут"
    warn "  SSH-ключ. Один раз на бэкенде: siha-billing/scripts/setup_node_ssh_key.sh,"
    warn "  затем повтори publish.sh (или заводи ноды через node-cmd.sh с инжектом ключа)."
fi

log "✓ Опубликовано в $PUBLISH_DIR"
echo
log "Команда для НОВОЙ ноды (root):"
echo "    curl -sSL $BASE_URL/bootstrap.sh | bash"
echo
