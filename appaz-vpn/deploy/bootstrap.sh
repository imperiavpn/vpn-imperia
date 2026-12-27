#!/bin/bash
# ============================================================================
# appaz-vpn bootstrap.sh
# Клонирует монорепу vpn-billing (только подкаталог appaz-vpn/),
# проверяет SHA256 deploy.sh, запускает установщик.
#
# Использование на чистом сервере (репо vpn-billing должно быть публичным на
# время установки — см. README; для приватного репо используй ручной путь с PAT):
#   curl -sSL https://raw.githubusercontent.com/MuhammadAmadi/vpn-billing/main/appaz-vpn/deploy/bootstrap.sh | bash
# ============================================================================

set -e

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
log()  { echo -e "${GREEN}[bootstrap]${NC} $*"; }
warn() { echo -e "${YELLOW}[bootstrap]${NC} $*"; }
err()  { echo -e "${RED}[bootstrap]${NC} $*" >&2; }

# appaz-vpn теперь живёт внутри монорепы vpn-billing, в подкаталоге appaz-vpn/.
REPO_URL="https://github.com/MuhammadAmadi/vpn-billing.git"
REPO_DIR="/opt/vpn-billing"   # сюда клонируем монорепу
SUBDIR="appaz-vpn"            # наш компонент внутри монорепы
WORKDIR="$REPO_DIR/$SUBDIR"   # рабочая директория установщика

# Проверка root
if [ "$EUID" -ne 0 ]; then err "Запусти от root: sudo bash bootstrap.sh"; exit 1; fi

# Ставим минимальный набор для клонирования
log "Установка git и curl"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl ca-certificates

# Клонируем монорепу (или обновляем если уже есть). На VPN-ноду нужен ТОЛЬКО
# подкаталог appaz-vpn/, поэтому используем partial + sparse checkout: на диск
# не попадают ни Python-бэкенд биллинга (siha-billing/), ни внутренние доки
# монорепы. Если sparse-checkout недоступен — откатываемся на полный клон.
if [ -d "$REPO_DIR/.git" ]; then
    log "Монорепа уже склонирована, обновляю"
    git -C "$REPO_DIR" pull --quiet origin main
else
    log "Клонирую $REPO_URL (только $SUBDIR/) в $REPO_DIR"
    if git clone --quiet --filter=blob:none --no-checkout "$REPO_URL" "$REPO_DIR" \
        && git -C "$REPO_DIR" sparse-checkout set --no-cone "$SUBDIR" \
        && git -C "$REPO_DIR" checkout --quiet; then
        log "✓ Sparse-клон: на диске только $SUBDIR/"
    else
        warn "Sparse-checkout недоступен — делаю полный клон монорепы"
        rm -rf "$REPO_DIR"
        git clone --quiet "$REPO_URL" "$REPO_DIR"
    fi
fi

# Дальше всё выполняется из подкаталога компонента. deploy.sh сам вычисляет
# REPO_ROOT относительно своего расположения, поэтому подкаталог его не смущает.
if [ ! -d "$WORKDIR/deploy" ]; then
    err "Подкаталог $SUBDIR/ не найден в $REPO_DIR — клон повреждён?"
    exit 1
fi
cd "$WORKDIR"

# Проверяем целостность deploy.sh
log "Проверка SHA256 хеша deploy.sh"
if [ ! -f "deploy/deploy.sh.sha256" ]; then
    err "Файл с эталонным хешем не найден"
    err "Кто-то мог подменить deploy.sh в репо. Прерываю."
    exit 1
fi

EXPECTED=$(cat deploy/deploy.sh.sha256 | tr -d '[:space:]')
ACTUAL=$(sha256sum deploy/deploy.sh | awk '{print $1}')

if [ "$EXPECTED" != "$ACTUAL" ]; then
    err "ХЕШИ НЕ СОВПАДАЮТ"
    err "Ожидался: $EXPECTED"
    err "Получен:  $ACTUAL"
    err "Это значит deploy.sh был изменён. Не запускаю."
    err "Если ты сам его правил — пересчитай хеш командой:"
    err "  sha256sum deploy/deploy.sh | awk '{print \$1}' > deploy/deploy.sh.sha256"
    err "  git commit -am 'update deploy.sh hash' && git push"
    exit 1
fi
log "✓ Хеш совпадает: ${ACTUAL:0:16}..."

# Запускаем установку. Оборачиваем в tmux — начальная настройка (init-server.sh)
# может сменить порт SSH / отключить пароль и оборвать сессию; tmux позволит
# переподключиться (`tmux attach -t appaz-deploy`) и продолжить с того же места.
# init-server.sh сначала спросит про начальную настройку, потом (или на "n"
# сразу) передаст управление deploy.sh.
log "Запуск установщика"
chmod +x deploy/deploy.sh deploy/init-server.sh 2>/dev/null || true
SESSION="appaz-deploy"
# Кириллица в вопросах: включаем UTF-8 локаль ДО старта tmux (C.UTF-8 встроена,
# ставить не надо). Экспортируется → init-server.sh и deploy.sh её наследуют.
case "${LANG:-}" in *[Uu][Tt][Ff]*) : ;; *) export LANG=C.UTF-8 LC_ALL=C.UTF-8 ;; esac
if [ -e /dev/tty ] && [ -t 1 ]; then
    command -v tmux >/dev/null 2>&1 || { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tmux </dev/null >/dev/null 2>&1 || true; }
    if command -v tmux >/dev/null 2>&1 && [ -z "${TMUX:-}" ]; then
        # Отделённая сессия создаётся надёжно из curl|bash (терминал ей не нужен),
        # затем подключаемся. Не выйдет авто-подключение — установка всё равно уже
        # идёт в сессии, подключишься сам: tmux attach -t appaz-deploy.
        # -u форсит UTF-8 в tmux (иначе кириллица в вопросах ломается).
        tmux -u new-session -d -s "$SESSION" "bash '$WORKDIR/deploy/init-server.sh'; bash '$WORKDIR/deploy/hold-session.sh'" 2>/dev/null || true
        if tmux has-session -t "$SESSION" 2>/dev/null; then
            log "Установка идёт в tmux '$SESSION' — переживёт обрыв SSH."
            log "Если терминал не переключится сам — подключись: tmux -u attach -t $SESSION"
            tmux -u attach -t "$SESSION" </dev/tty 2>/dev/null \
                || warn "Авто-подключение не удалось — выполни вручную: tmux -u attach -t $SESSION"
            exit 0
        fi
        warn "tmux не запустился — продолжаю без него (сессия не переживёт обрыв SSH)."
    fi
    exec bash deploy/init-server.sh </dev/tty
else
    warn "Нет управляющего терминала — интерактивный режим недоступен."
    warn "Для неинтерактивной установки используй флаг --auto и env-переменные."
    exec bash deploy/init-server.sh "$@"
fi
