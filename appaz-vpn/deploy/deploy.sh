#!/bin/bash
# ============================================================================
# appaz-vpn deploy.sh
# Универсальный установщик для Ubuntu 22.04/24.04
# Ставит: nginx + LE + 3x-ui + 3proxy + fail2ban + sysctl + ufw
# ----------------------------------------------------------------------------
# Использование:
#   sudo bash deploy.sh                       # интерактивный режим
#   sudo bash deploy.sh --auto                # неинтерактивный, всё ставим
#   sudo DOMAIN=appaz.xyz CF_TOKEN=... bash deploy.sh --auto
# ============================================================================

set -e
set -o pipefail

# ── Цвета и хелперы ─────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log()  { echo -e "${GREEN}[+]${NC} $*"; }
warn() { echo -e "${YELLOW}[!]${NC} $*"; }
err()  { echo -e "${RED}[✗]${NC} $*" >&2; }
step() { echo -e "\n${BLUE}═══ $* ═══${NC}\n"; }

# Спрашиваем Y/n. По умолчанию Y если параметр Y, иначе N. Поддерживает --auto.
ask_yn() {
    local prompt="$1"; local default="${2:-Y}"; local answer
    if [ "$AUTO" = "1" ]; then echo "[auto] $prompt → $default"; [ "$default" = "Y" ] && return 0 || return 1; fi
    if [ "$default" = "Y" ]; then read -p "$prompt [Y/n] " answer; answer="${answer:-Y}";
    else read -p "$prompt [y/N] " answer; answer="${answer:-N}"; fi
    [[ "$answer" =~ ^[Yy] ]]
}

# Спрашивает строку с дефолтным значением, поддерживает env
ask_str() {
    local prompt="$1"; local var="$2"; local default="${3:-}"; local value
    if [ -n "${!var}" ]; then echo "[env] $var=${!var}"; eval "$var=\"${!var}\""; return; fi
    if [ "$AUTO" = "1" ]; then eval "$var=\"$default\""; echo "[auto] $var=$default"; return; fi
    if [ -n "$default" ]; then read -p "$prompt [$default]: " value; value="${value:-$default}"
    else read -p "$prompt: " value; fi
    eval "$var=\"$value\""
}

# Спрашивает секрет. ВВОД ВИДИМЫЙ (не -s): при вставке длинного токена/пароля
# в терминале видно, что именно вставилось (иначе непонятно, сработала ли вставка).
# ⚠️ Значение остаётся в истории экрана — это осознанный компромисс ради проверки вставки.
ask_secret() {
    local prompt="$1"; local var="$2"; local value
    if [ -n "${!var}" ]; then echo "[env] $var=${!var}"; eval "$var=\"${!var}\""; return; fi
    if [ "$AUTO" = "1" ]; then err "В режиме --auto нужно передать $var через env"; exit 1; fi
    read -p "$prompt: " value
    eval "$var=\"$value\""
}


# ── Подключение библиотек уведомлений (notify.sh + report.sh) ───────────────
SCRIPT_DIR_BOOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$SCRIPT_DIR_BOOT/lib/notify.sh" ] && source "$SCRIPT_DIR_BOOT/lib/notify.sh"
[ -f "$SCRIPT_DIR_BOOT/lib/report.sh" ] && source "$SCRIPT_DIR_BOOT/lib/report.sh"
[ -f "$SCRIPT_DIR_BOOT/lib/enroll.sh" ] && source "$SCRIPT_DIR_BOOT/lib/enroll.sh"

# Засекаем время старта
SCRIPT_START_TS=$(date +%s)

# Глобальный обработчик ошибок — шлёт в TG при падении скрипта
on_error() {
    local exit_code=$?
    local line_no=$1
    if [ "$exit_code" -ne 0 ]; then
        tg_notify_error "deploy.sh failed (exit $exit_code) at line $line_no" "Host: $(hostname)"
    fi
}
trap 'on_error $LINENO' ERR

# Спрашиваем про TG-уведомления (если ещё не настроены)
setup_tg_notifications() {
    if [ -f /etc/appaz/notify.env ] && [ -n "${TG_BOT_TOKEN:-}" ] && [ -n "${TG_CHAT_ID:-}" ]; then
        log "TG-уведомления: используются настройки из /etc/appaz/notify.env"
        return 0
    fi
    if ask_yn "Включить Telegram-уведомления о ходе установки?" Y; then
        ask_secret "Telegram bot token" TG_BOT_TOKEN
        ask_str    "Telegram chat ID"   TG_CHAT_ID
        # Прокси для Telegram: если у ноды нет прямого доступа к api.telegram.org
        # (РФ-блок), слать через прокси (напр. прокси на мастере). Пусто = напрямую.
        ask_str    "Прокси для Telegram — host:port или http://user:pass@host:port (пусто = напрямую)" NOTIFY_PROXY ""
        tg_save_config
        log "TG-уведомления настроены и сохранены в /etc/appaz/notify.env"
    else
        log "TG-уведомления отключены"
        TG_BOT_TOKEN=""
        TG_CHAT_ID=""
    fi
}

# ── Парсинг аргументов ──────────────────────────────────────────────────────
AUTO=0
for arg in "$@"; do
    case "$arg" in
        --auto) AUTO=1 ;;
        --help|-h)
            cat <<HELP
Использование: $0 [--auto]
Переменные окружения (для --auto):
  SSH_PORT        порт, на котором слушает sshd (по умолчанию 22)
  DOMAIN          основной домен (например appaz.xyz)
  EMAIL           email для Let's Encrypt
  CF_TOKEN        Cloudflare API Token для DNS-01
  PROXY_USER      логин для 3proxy
  PROXY_PASS      пароль для 3proxy
  PROXY_ALLOWED_IP IP с которого разрешён вход в 3proxy
  SITE            подпапка website/<SITE>/index.html для заглушки (напр. siha)
  CONTACT_HOST    хост CF-воркера для формы (напр. siha-contact.acct.workers.dev)
  NOTIFY_PROXY    прокси для Telegram-уведомлений (host:port или http://user:pass@host:port;
                  пусто = напрямую). Нужен, если у ноды нет доступа к api.telegram.org.

  ROLE            exit (обычная нода, по умолчанию) | bridge (CDN-мост)
  Для ROLE=bridge (только 80/443, xHTTP→exit; SITE по умолчанию siha):
    ⚠ standalone-xray туннель по умолчанию НЕ создаётся (конфликт двух xray):
      с 3x-ui — никогда; без 3x-ui — только по ЯВНОМУ «да» (вопрос, дефолт НЕТ).
      С 3x-ui инбаунд/аутбаунд моста ведётся в панели —
      EXIT_*/BRIDGE_CLIENT_UUID не спрашиваются и не нужны. BRIDGE_PATH/
      BRIDGE_PORT нужны всегда (их знает nginx-локейшн).
    EXIT_HOST         хост exit-ноды (напр. nl.appaz.xyz)
    EXIT_UUID         UUID клиента на инбаунде exit'а (bridge-UUID)
    EXIT_TRANSPORT    транспорт тоннеля: 1/reality (деф.) | 2/tcptls | 3/ws
    EXIT_PORT         порт инбаунда exit'а (reality/tcptls деф. 8443, ws деф. 443)
    EXIT_SNI          SNI/serverName exit'а (по умолчанию = EXIT_HOST)
    EXIT_REALITY_PBK  Reality publicKey exit'а (нужен для transport=reality)
    EXIT_REALITY_SID  Reality shortId exit'а (опц.)
    EXIT_FP           uTLS fingerprint (reality, деф. chrome)
    EXIT_WS_PATH      WS-путь exit'а (только transport=ws, деф. /api/render/stream)
    BRIDGE_PATH       клиентский xHTTP-путь на мосту (по умолчанию /api-test)
    BRIDGE_PORT       локальный порт xray-инбаунда (по умолчанию 8003)
    BRIDGE_CLIENT_UUID UUID клиента на мосту (пусто = сгенерировать)
HELP
            exit 0 ;;
    esac
done

# ── Проверка root ───────────────────────────────────────────────────────────
if [ "$EUID" -ne 0 ]; then err "Запусти скрипт от root: sudo bash $0"; exit 1; fi

# ── Проверка ОС ─────────────────────────────────────────────────────────────
if ! command -v apt >/dev/null 2>&1; then err "Только Debian/Ubuntu"; exit 1; fi
OS_CODENAME=$(lsb_release -cs 2>/dev/null || echo "unknown")
log "ОС: $(lsb_release -d 2>/dev/null | cut -f2- || cat /etc/os-release | head -1)"

# ── Корень проекта (где deploy.sh) ──────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
log "Корень репо: $REPO_ROOT"

# ── Роль ноды: exit (обычная загран-нода) | bridge (CDN-мост) ───────────────
# exit   = полноценная VPN-нода (WS/gRPC/Reality/Hysteria) — поведение по умолчанию.
# bridge = CDN-мост (origin): только 80/443, nginx OPTIONS→POST + xHTTP-инбаунд,
#          трафик уходит на exit-ноду по её СУЩЕСТВУЮЩЕМУ WS-каналу (bridge-UUID).
#          Заглушка по умолчанию — Siha (SITE=siha), если SITE не задан.
ask_str "Роль ноды (exit=обычная / bridge=CDN-мост)" ROLE "exit"
case "$ROLE" in
    exit) : ;;
    bridge) log "Роль: BRIDGE (CDN-мост)"; [ -z "${SITE:-}" ] && SITE="siha" ;;
    *) err "ROLE должно быть 'exit' или 'bridge' (получено: '$ROLE')"; exit 1 ;;
esac

# ── Backend forced-command SSH-ключ (M4) ────────────────────────────────────
# Если передан BACKEND_NODE_PUBKEY (env; node-cmd.sh инжектит его в команду ноды) —
# в конце установки deploy.sh сам поставит ЭТОТ ключ в authorized_keys через
# install-backend-key.sh, чтобы бэкенд сразу ходил на ноду по SSH. Ключ —
# нод-ограниченный forced-command (command="node-agent.sh", agent-only, least-privilege),
# НЕ личный ключ входа на мастер. Пусто = пропустить (поставить вручную позже).
BACKEND_NODE_PUBKEY="${BACKEND_NODE_PUBKEY:-}"

# ── Спрашиваем компоненты заранее, чтобы wizard был «в начале» ──────────────
step "Какие компоненты установить?"
ask_yn "[1/7] Базовые пакеты (curl, git, ufw, build-essential)" Y && INSTALL_BASE=1 || INSTALL_BASE=0
ask_yn "[2/7] sysctl-hardening (защита ядра от SYN-flood/MITM)" Y && INSTALL_SYSCTL=1 || INSTALL_SYSCTL=0
ask_yn "[3/7] ufw + правила (открыть стандартные порты)"       Y && INSTALL_UFW=1 || INSTALL_UFW=0
ask_yn "[4/7] nginx 1.30 + acme.sh + Let's Encrypt сертификат" Y && INSTALL_NGINX=1 || INSTALL_NGINX=0
ask_yn "[5/7] 3x-ui панель (выбор SQLite/PostgreSQL в установщике)" Y && INSTALL_XUI=1 || INSTALL_XUI=0
ask_yn "[6/7] 3proxy (HTTP-релей с whitelist+пароль)"           N && INSTALL_3PROXY=1 || INSTALL_3PROXY=0
ask_yn "[7/7] fail2ban + наши nginx-фильтры"                    Y && INSTALL_FAIL2BAN=1 || INSTALL_FAIL2BAN=0

# Мост (bridge) не нуждается в 3proxy — принудительно выключаем.
[ "$ROLE" = "bridge" ] && INSTALL_3PROXY=0

# ── Параметры ufw (SSH-порт) ─────────────────────────────────────────────────
if [ "$INSTALL_UFW" = "1" ]; then
    step "Параметры ufw"
    # `|| true` обязателен: при дефолтном sshd_config (строка `Port` закомментирована)
    # grep ничего не находит и возвращает 1, что под `set -e`+`pipefail` уронило бы скрипт.
    SSHD_CURRENT_PORT=$(grep -Po '^\s*Port\s+\K[0-9]+' /etc/ssh/sshd_config 2>/dev/null | tail -1 || true)
    ask_str "SSH порт (на котором реально слушает sshd)" SSH_PORT "${SSHD_CURRENT_PORT:-22}"
    if [ -n "$SSHD_CURRENT_PORT" ] && [ "$SSHD_CURRENT_PORT" != "$SSH_PORT" ]; then
        warn "sshd сейчас слушает на $SSHD_CURRENT_PORT, а не на $SSH_PORT — проверь, не отрежет ли ufw доступ!"
    fi
fi

# ── Параметры (если nginx или 3proxy будут ставиться) ───────────────────────
if [ "$INSTALL_NGINX" = "1" ]; then
    step "Параметры nginx + SSL"
    ask_str "Основной домен (без www)" DOMAIN "appaz.xyz"
    ask_str "Email для Let's Encrypt"  EMAIL "type.92@mail.ru"
    if ask_yn "Использовать Cloudflare DNS-01 (нужен CF API Token)?" Y; then
        ask_secret "Cloudflare API Token (Zone:DNS:Edit для $DOMAIN)" CF_TOKEN
        SSL_METHOD="cf-dns"
    else
        warn "Без CF DNS-01: certbot HTTP-01 (домен должен резолвиться на этот сервер прямо сейчас)"
        SSL_METHOD="http"
    fi
fi

# ── Параметры CDN-моста (bridge) ────────────────────────────────────────────
if [ "$ROLE" = "bridge" ]; then
    step "Параметры CDN-моста (bridge)"
    # Standalone-xray туннель моста — опасен КОНФЛИКТОМ двух xray (standalone + тот,
    # что внутри 3x-ui) → по умолчанию НЕ поднимаем. При 3x-ui инбаунд/аутбаунд моста
    # ведём В ПАНЕЛИ (или через backend «link origin»). Без 3x-ui спрашиваем ЯВНО
    # (дефолт НЕТ): standalone заводится ТОЛЬКО по осознанному согласию владельца.
    if [ "$INSTALL_XUI" = "1" ]; then
        BRIDGE_STANDALONE=0
    else
        ask_yn "[bridge] Поднять standalone-xray туннель моста? (НЕТ, если на ноде уже есть xray/3x-ui — иначе КОНФЛИКТ двух xray)" N \
            && BRIDGE_STANDALONE=1 || BRIDGE_STANDALONE=0
    fi

    # Путь + локальный порт нужны nginx-локейшну В ЛЮБОМ случае: и для standalone,
    # и для панельного инбаунда (именно туда nginx проксирует /<BRIDGE_PATH>).
    ask_str "Клиентский xHTTP-путь на мосту"         BRIDGE_PATH  "/api-test"
    ask_str "Локальный порт xray-инбаунда моста"     BRIDGE_PORT  "8003"

    if [ "$BRIDGE_STANDALONE" = "1" ]; then
        ask_str "Хост exit-ноды (куда мост шлёт трафик, напр. nl.appaz.xyz)"  EXIT_HOST ""
        [ -n "${EXIT_HOST:-}" ] || { err "bridge: не задан EXIT_HOST"; exit 1; }
        ask_str "UUID клиента на инбаунде exit'а (bridge-UUID)"               EXIT_UUID ""
        [ -n "${EXIT_UUID:-}" ] || { err "bridge: не задан EXIT_UUID"; exit 1; }
        # Транспорт тоннеля мост→exit. Reality/TCP-TLS — СЫРОЙ TLS, идёт МИМО nginx
        # exit'а (на отдельный инбаунд/порт); WS — через nginx exit'а (по WS-пути).
        echo "  Транспорт тоннеля мост→exit:"
        echo "    1) VLESS TCP REALITY  (рекомендуется; на exit'е Reality-инбаунд, без nginx)"
        echo "    2) VLESS TCP TLS      (сырой TLS; на exit'е TCP+TLS инбаунд, без nginx)"
        echo "    3) VLESS WS TLS       (через nginx exit'а, по WS-пути)"
        ask_str "Выбор транспорта (1/2/3)"              EXIT_TRANSPORT "1"
        case "${EXIT_TRANSPORT,,}" in
            1|reality)         EXIT_NET=reality ;;
            2|tcp|tcptls|tls)  EXIT_NET=tcptls ;;
            3|ws)              EXIT_NET=ws ;;
            *) warn "Неизвестный выбор '$EXIT_TRANSPORT' — беру Reality"; EXIT_NET=reality ;;
        esac
        ask_str "SNI / serverName exit'а"               EXIT_SNI  "$EXIT_HOST"
        ask_str "Порт инбаунда exit'а"                  EXIT_PORT "$([ "$EXIT_NET" = ws ] && echo 443 || echo 8443)"
        if [ "$EXIT_NET" = "reality" ]; then
            ask_str "Reality publicKey (pbk из Reality-инбаунда exit'а)" EXIT_REALITY_PBK ""
            [ -n "${EXIT_REALITY_PBK:-}" ] || { err "bridge/reality: не задан EXIT_REALITY_PBK"; exit 1; }
            ask_str "Reality shortId (sid; пусто если без него)"         EXIT_REALITY_SID ""
            ask_str "uTLS fingerprint"                                   EXIT_FP          "chrome"
        elif [ "$EXIT_NET" = "ws" ]; then
            ask_str "WS-путь exit'а"                     EXIT_WS_PATH "/api/render/stream"
        fi
        ask_str "UUID клиента на мосту (пусто = сгенерировать)" BRIDGE_CLIENT_UUID ""
        [ -n "${BRIDGE_CLIENT_UUID:-}" ] || BRIDGE_CLIENT_UUID="$(cat /proc/sys/kernel/random/uuid)"
    else
        log "3x-ui установлен → standalone-xray моста ПРОПУСКАЕМ (не плодим 2-й xray)."
        log "  Инбаунд/аутбаунд моста заведёшь в ПАНЕЛИ (или backend «link origin»):"
        log "  from-cdn инбаунд на 127.0.0.1:${BRIDGE_PORT} (xhttp packet-up, path ${BRIDGE_PATH})."
    fi
fi

if [ "$INSTALL_3PROXY" = "1" ]; then
    step "Параметры 3proxy"
    ask_str    "Логин для прокси"               PROXY_USER       "appaz"
    ask_secret "Пароль для прокси"              PROXY_PASS
    ask_str    "Whitelist IP (откуда разрешён вход)" PROXY_ALLOWED_IP "0.0.0.0/0"
fi

# ── Резюме ──────────────────────────────────────────────────────────────────
step "Резюме"
if [ "$ROLE" = "bridge" ] && [ "${BRIDGE_STANDALONE:-0}" = "1" ]; then
    echo "  Роль ноды:         bridge (CDN-мост → exit ${EXIT_HOST:-?}, standalone-xray)"
elif [ "$ROLE" = "bridge" ]; then
    echo "  Роль ноды:         bridge (CDN-мост, инбаунд в ПАНЕЛИ 3x-ui)"
else
    echo "  Роль ноды:         $ROLE"
fi
echo "  Базовые пакеты:    $([ "$INSTALL_BASE" = "1" ] && echo ДА || echo нет)"
echo "  sysctl-хардненинг: $([ "$INSTALL_SYSCTL" = "1" ] && echo ДА || echo нет)"
if [ "$INSTALL_UFW" = "1" ]; then echo "  ufw:               ДА (SSH-порт=$SSH_PORT)"; else echo "  ufw:               нет"; fi
if [ "$INSTALL_NGINX" = "1" ]; then echo "  nginx + LE:        ДА (домен=$DOMAIN, метод=$SSL_METHOD)"; else echo "  nginx + LE:        нет"; fi
echo "  3x-ui:             $([ "$INSTALL_XUI" = "1" ] && echo ДА || echo нет)"
if [ "$INSTALL_3PROXY" = "1" ]; then echo "  3proxy:            ДА (логин=$PROXY_USER, whitelist=$PROXY_ALLOWED_IP)"; else echo "  3proxy:            нет"; fi
echo "  fail2ban:          $([ "$INSTALL_FAIL2BAN" = "1" ] && echo ДА || echo нет)"
ask_yn "Продолжить установку?" Y || { warn "Отмена пользователем"; exit 0; }

# ── Настройка TG-уведомлений (после wizard'а, до начала установки) ──────────
setup_tg_notifications

# Старт-сообщение в TG
SERVER_PUBLIC_IP=$(curl -s4 -m 5 ifconfig.me 2>/dev/null || hostname -I | awk '{print $1}')
tg_notify "🟢 deploy.sh started
Host: $(hostname)
IP: ${SERVER_PUBLIC_IP}
Time: $(date '+%Y-%m-%d %H:%M:%S %Z')"



# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 1: Базовые пакеты
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_BASE" = "1" ]; then
    step "Установка базовых пакетов"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq \
        curl wget git ca-certificates gnupg2 lsb-release \
        ufw build-essential libssl-dev socat cron \
        software-properties-common apt-transport-https \
        net-tools dnsutils jq unzip
    log "Базовые пакеты установлены"
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 2: sysctl-hardening
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_SYSCTL" = "1" ]; then
    step "Применение sysctl-hardening"
    cp -v "$REPO_ROOT/security/99-appaz-hardening.conf" /etc/sysctl.d/99-appaz-hardening.conf
    sysctl -p /etc/sysctl.d/99-appaz-hardening.conf >/dev/null
    log "sysctl-hardening применён. tcp_syncookies=$(sysctl -n net.ipv4.tcp_syncookies)"
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 3: ufw + правила
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_UFW" = "1" ]; then
    step "Настройка ufw"
    ufw --force reset >/dev/null
    ufw default deny incoming
    ufw default allow outgoing
    ufw default deny routed
    ufw limit "$SSH_PORT"/tcp comment 'SSH with rate-limit'
    ufw allow 80/tcp   comment 'HTTP (LE challenge)'
    ufw allow 443/tcp  comment 'HTTPS'
    if [ "$ROLE" = "bridge" ]; then
        # Мост: наружу только 80/443. Каналы Hysteria/Reality/gRPC не нужны.
        if [ "$INSTALL_XUI" = "1" ]; then
            ufw allow 2083/tcp comment '3x-ui panel'
            ufw allow 2096/tcp comment '3x-ui subscription'
        fi
    else
        ufw allow 443/udp  comment 'Hysteria2 main'
        ufw allow 1443/udp comment 'Hysteria2 4G'
        ufw allow 8443/tcp comment 'VLESS Reality'
        ufw allow 2053/tcp comment 'VLESS gRPC'
        ufw allow 2083/tcp comment '3x-ui panel'
        ufw allow 2096/tcp comment '3x-ui subscription'
    fi
    if [ "$INSTALL_3PROXY" = "1" ] && [ -n "$PROXY_ALLOWED_IP" ] && [ "$PROXY_ALLOWED_IP" != "0.0.0.0/0" ]; then
        ufw allow from "$PROXY_ALLOWED_IP" to any port 8888 proto tcp comment '3proxy from whitelisted IP'
    fi
    ufw --force enable
    log "ufw активен"
    ufw status verbose | grep -E '^[0-9]|^\s+[0-9]|Status:' | head -20
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 4: nginx + acme.sh + Let's Encrypt
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_NGINX" = "1" ]; then
    step "Установка nginx 1.30 из официального репозитория"
    curl -sS https://nginx.org/keys/nginx_signing.key | gpg --dearmor \
        | tee /usr/share/keyrings/nginx-archive-keyring.gpg >/dev/null
    echo "deb [signed-by=/usr/share/keyrings/nginx-archive-keyring.gpg] http://nginx.org/packages/ubuntu $OS_CODENAME nginx" \
        > /etc/apt/sources.list.d/nginx.list
    cat > /etc/apt/preferences.d/99nginx <<PIN
Package: *
Pin: origin nginx.org
Pin-Priority: 900
PIN
    apt-get update -qq
    apt-get install -y -qq nginx
    log "nginx $(nginx -v 2>&1 | awk -F/ '{print $2}')"

    step "Установка acme.sh и сертификата для $DOMAIN, *.$DOMAIN"
    if [ ! -d "/root/.acme.sh" ]; then
        curl -sS https://get.acme.sh | sh -s email="$EMAIL" >/dev/null
    fi
    export PATH="/root/.acme.sh:$PATH"
    /root/.acme.sh/acme.sh --set-default-ca --server letsencrypt >/dev/null

    if [ "$SSL_METHOD" = "cf-dns" ]; then
        export CF_Token="$CF_TOKEN"
        /root/.acme.sh/acme.sh --issue -d "$DOMAIN" -d "*.$DOMAIN" --dns dns_cf --force
    else
        systemctl stop nginx 2>/dev/null || true
        /root/.acme.sh/acme.sh --issue -d "$DOMAIN" -d "www.$DOMAIN" --standalone --force
    fi

    mkdir -p /etc/ssl/private
    # reloadcmd выполняется acme.sh при КАЖДОМ автопродлении сертификата:
    #  • reload nginx — подхватить новый серт фронтом;
    #  • try-restart x-ui — если панель 3x-ui использует этот же серт напрямую
    #    (SSL-режим «Custom Certificate»), она читает файл только при старте,
    #    поэтому без рестарта отдавала бы просроченный серт после продления.
    #    try-restart трогает юнит только если он запущен; нет x-ui — no-op.
    /root/.acme.sh/acme.sh --install-cert -d "$DOMAIN" \
        --key-file       /etc/ssl/private/private.key \
        --fullchain-file /etc/ssl/private/cert.crt \
        --reloadcmd      "systemctl reload nginx 2>/dev/null || true; systemctl try-restart x-ui 2>/dev/null || true"
    chmod 600 /etc/ssl/private/private.key
    log "Сертификат установлен в /etc/ssl/private/ (reloadcmd: nginx reload + x-ui restart)"

    step "Установка конфига nginx + сайта"
    # nginx из репозитория nginx.org не создаёт sites-available/sites-enabled
    # (это дебиановская конвенция) — создаём сами до копирования конфига.
    mkdir -p /etc/nginx/sites-available /etc/nginx/sites-enabled /etc/nginx/conf.d
    cp -v "$REPO_ROOT/nginx/nginx.conf" /etc/nginx/nginx.conf
    cp -v "$REPO_ROOT/nginx/appaz.conf" /etc/nginx/sites-available/appaz
    # server_name = реальный домен ноды (+ catch-all `_`). Иначе в логах
    # болтается шаблонный www.appaz.xyz из appaz.conf. На TLS не влияет
    # (один default_server + wildcard-сертификат). Меняем только строку с
    # шаблонными *appaz.xyz-именами, не трогая `server_name _;` у :80-редиректа.
    [ -n "${DOMAIN:-}" ] && sed -i -E "s|^([[:space:]]*)server_name .*appaz\.xyz.*;|\1server_name ${DOMAIN} _;|" /etc/nginx/sites-available/appaz
    # Контакт-форма заглушки → Cloudflare Worker (server-side, same-origin для
    # браузера). Локация /api/apply/access уже в конфиге и по умолчанию шлёт на
    # api.appaz.xyz. Через env CONTACT_HOST задаём свой хост воркера (напр.
    # api.siha.one или <name>.<acct>.workers.dev) — подменяем во всех 3 местах
    # (proxy_pass/proxy_ssl_name/Host). Воркер отвечает на POST по пути /access.
    # (server_name уже заменён выше, так что api.appaz.xyz остаётся ТОЛЬКО в этой локации.)
    if [ -n "${CONTACT_HOST:-}" ]; then
        sed -i -E "s|api\.appaz\.xyz|${CONTACT_HOST}|g" /etc/nginx/sites-available/appaz
        log "Контакт-форма: проксируем на https://${CONTACT_HOST}/access"
    fi
    ln -sf /etc/nginx/sites-available/appaz /etc/nginx/sites-enabled/appaz
    rm -f /etc/nginx/conf.d/default.conf 2>/dev/null

    mkdir -p /var/www/appaz
    # Заглушка: по умолчанию website/index.html (appaz cloud-gaming). Через env
    # SITE=<subdir> ставим другой лендинг — напр. SITE=siha → website/siha/index.html
    # (бренд Siha для siha.one-нод, чтобы не палиться appaz-гeймингом на siha.one).
    # Fallback на дефолт, если подпапки/файла нет.
    _SITE_SRC="$REPO_ROOT/website/index.html"
    if [ -n "${SITE:-}" ] && [ -f "$REPO_ROOT/website/${SITE}/index.html" ]; then
        _SITE_SRC="$REPO_ROOT/website/${SITE}/index.html"
        log "Заглушка: SITE=${SITE} → website/${SITE}/index.html"
    fi
    cp -v "$_SITE_SRC" /var/www/appaz/index.html
    chown -R www-data:www-data /var/www/appaz 2>/dev/null || true

    # ── BRIDGE: OPTIONS→POST + буферы под padding + /cdn-check + xHTTP-локейшн ──
    # (проверенный рецепт с origin.siha.one: CDN пропускает OPTIONS, xray ждёт POST)
    if [ "$ROLE" = "bridge" ]; then
        cat > /etc/nginx/conf.d/00-siha-bridge.conf <<'BRIDGEMAP'
map $request_method $bridge_method {
    default $request_method;
    OPTIONS POST;
}
client_header_buffer_size 64k;
large_client_header_buffers 8 128k;
BRIDGEMAP
        mkdir -p /etc/nginx/snippets
        cat > /etc/nginx/snippets/siha-bridge-locations.conf <<'BRIDGELOC'
location = /cdn-check {
    add_header X-Origin-Method $request_method always;
    add_header X-Origin-Content-Length $content_length always;
    return 204;
}

location @BRIDGE_PATH@ {
    proxy_pass http://127.0.0.1:@BRIDGE_PORT@;
    proxy_method $bridge_method;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_pass_request_headers on;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    client_max_body_size 0;
}
BRIDGELOC
        sed -i "s#@BRIDGE_PATH@#${BRIDGE_PATH}#; s#@BRIDGE_PORT@#${BRIDGE_PORT}#" \
            /etc/nginx/snippets/siha-bridge-locations.conf
        BR_NGX=/etc/nginx/sites-available/appaz
        grep -q 'siha-bridge-locations.conf' "$BR_NGX" || \
            sed -i 's#^\(\s*\)location / {#\1include /etc/nginx/snippets/siha-bridge-locations.conf;\n\n\1location / {#' "$BR_NGX"
        log "BRIDGE nginx: OPTIONS→POST + /cdn-check + ${BRIDGE_PATH} → 127.0.0.1:${BRIDGE_PORT}"
    fi

    nginx -t
    systemctl enable nginx
    systemctl restart nginx
    log "nginx запущен. Test: curl -ksI https://$DOMAIN/ | head -3"
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 4b: BRIDGE — standalone xray (xHTTP-инбаунд → WS-outbound на exit)
# Проверенный рецепт: клиент → CDN → nginx(OPTIONS→POST) → xray xHTTP(packet-up,
# padding) → VLESS+WS+TLS на СУЩЕСТВУЮЩИЙ WS-канал exit'а (bridge-UUID) → инет.
# ═════════════════════════════════════════════════════════════════════════════
if [ "$ROLE" = "bridge" ] && [ "${BRIDGE_STANDALONE:-0}" = "1" ]; then
    step "BRIDGE: xray-core (standalone) — xHTTP→WS-exit"
    if ! [ -x /usr/local/bin/xray ]; then
        bash -c "$(curl -sSL https://github.com/XTLS/Xray-install/raw/main/install-release.sh)" @ install >/dev/null 2>&1 \
            || { err "Не удалось установить xray-core"; exit 1; }
    fi
    mkdir -p /usr/local/etc/xray
    [ -f /usr/local/etc/xray/config.json ] && \
        cp -a /usr/local/etc/xray/config.json "/usr/local/etc/xray/config.json.bak.$(date +%s)"
    # Outbound мост→exit по выбранному транспорту (#2): reality|tcptls|ws.
    # Reality требует flow=xtls-rprx-vision у клиента; TLS/WS — без flow.
    case "${EXIT_NET:-ws}" in
      reality)
        EXIT_USER_JSON="{ \"id\": \"${EXIT_UUID}\", \"encryption\": \"none\", \"flow\": \"xtls-rprx-vision\" }"
        EXIT_STREAM_JSON="{ \"network\": \"tcp\", \"security\": \"reality\", \"realitySettings\": { \"serverName\": \"${EXIT_SNI}\", \"publicKey\": \"${EXIT_REALITY_PBK}\", \"shortId\": \"${EXIT_REALITY_SID:-}\", \"fingerprint\": \"${EXIT_FP:-chrome}\" } }"
        ;;
      tcptls)
        EXIT_USER_JSON="{ \"id\": \"${EXIT_UUID}\", \"encryption\": \"none\" }"
        EXIT_STREAM_JSON="{ \"network\": \"tcp\", \"security\": \"tls\", \"tlsSettings\": { \"serverName\": \"${EXIT_SNI}\" } }"
        ;;
      *)  # ws (по умолчанию / legacy)
        EXIT_USER_JSON="{ \"id\": \"${EXIT_UUID}\", \"encryption\": \"none\" }"
        EXIT_STREAM_JSON="{ \"network\": \"ws\", \"security\": \"tls\", \"tlsSettings\": { \"serverName\": \"${EXIT_SNI}\" }, \"wsSettings\": { \"path\": \"${EXIT_WS_PATH:-/api/render/stream}\", \"headers\": { \"Host\": \"${EXIT_SNI}\" } } }"
        ;;
    esac
    cat > /usr/local/etc/xray/config.json <<XRAYCFG
{
  "log": { "loglevel": "warning" },
  "inbounds": [
    {
      "tag": "from-cdn",
      "listen": "127.0.0.1",
      "port": ${BRIDGE_PORT},
      "protocol": "vless",
      "settings": { "clients": [ { "id": "${BRIDGE_CLIENT_UUID}" } ], "decryption": "none" },
      "streamSettings": {
        "network": "xhttp",
        "security": "none",
        "xhttpSettings": {
          "mode": "packet-up",
          "path": "${BRIDGE_PATH}",
          "xPaddingObfsMode": true,
          "xPaddingKey": "dc",
          "xPaddingHeader": "X-Cache",
          "xPaddingMethod": "tokenish",
          "xPaddingPlacement": "queryInHeader"
        }
      }
    }
  ],
  "outbounds": [
    {
      "tag": "to-exit",
      "protocol": "vless",
      "settings": {
        "vnext": [
          {
            "address": "${EXIT_HOST}",
            "port": ${EXIT_PORT:-443},
            "users": [ ${EXIT_USER_JSON} ]
          }
        ]
      },
      "streamSettings": ${EXIT_STREAM_JSON}
    },
    { "tag": "direct", "protocol": "freedom" },
    { "tag": "block", "protocol": "blackhole" }
  ]
}
XRAYCFG
    /usr/local/bin/xray -test -config /usr/local/etc/xray/config.json
    systemctl enable xray >/dev/null 2>&1 || true
    systemctl restart xray
    log "BRIDGE xray: ${BRIDGE_PATH} (127.0.0.1:${BRIDGE_PORT}) → ${EXIT_NET} ${EXIT_HOST}:${EXIT_PORT:-443}"
fi

# Случайный сегмент URI-пути (буквы+цифры, 16 символов) для путей подписки.
gen_rand_path() {
    local s
    s=$(openssl rand -base64 18 2>/dev/null | tr -dc 'a-zA-Z0-9' | head -c 16)
    [ -z "$s" ] && s=$(head -c 64 /dev/urandom 2>/dev/null | tr -dc 'a-zA-Z0-9' | head -c 16)
    [ -z "$s" ] && s="sub$(date +%s)"
    echo "$s"
}

# Предпочтительные настройки подписки 3x-ui.
# Пути по умолчанию РАНДОМНЫЕ — на каждой ноде свои, так труднее нащупать
# подписку сканером (пути не обязаны совпадать между серверами: клиент
# получает полную ссылку с доменом и путём от самой панели).
# Можно зафиксировать свой путь через env XUI_SUB_PATH / XUI_SUB_JSON_PATH.
XUI_SUB_PATH="${XUI_SUB_PATH:-/$(gen_rand_path)/}"
XUI_SUB_JSON_PATH="${XUI_SUB_JSON_PATH:-/$(gen_rand_path)/}"
XUI_REMARK_TEMPLATE="${XUI_REMARK_TEMPLATE:-{{INBOUND}}|📊{{TRAFFIC_LEFT}}|⏳{{DAYS_LEFT}}D}"

# Применяет наши настройки подписки к БД панели 3x-ui.
# УСТОЙЧИВОСТЬ К БУДУЩИМ ВЕРСИЯМ: шаг сугубо best-effort — при любой смене
# схемы (переименование таблицы `settings`/ключей, другой тип БД) он тихо
# пропускается и НИКОГДА не роняет установку. Обновляются только уже
# существующие ключи (UPDATE ... WHERE key=...), новые не создаются.
apply_xui_sub_settings() {
    local dbtype
    dbtype=$(xui_result_get XUI_DB_TYPE 2>/dev/null)
    [ -z "$dbtype" ] && dbtype=$(grep -oP 'XUI_DB_TYPE=\K\S+' /etc/default/x-ui 2>/dev/null || echo sqlite)

    # db_exec <sql> — выполняет SQL, печатает результат; ошибки/несовместимость → пусто.
    local db_exec
    if [ "$dbtype" = "postgres" ]; then
        command -v psql >/dev/null 2>&1 || { warn "psql не найден — пропускаю донастройку подписки (настрой вручную в панели)"; return 0; }
        db_exec() { sudo -u postgres psql -d xui -tAc "$1" 2>/dev/null; }
    else
        local dbfile=/etc/x-ui/x-ui.db
        command -v sqlite3 >/dev/null 2>&1 || { warn "sqlite3 не найден — пропускаю донастройку подписки (настрой вручную в панели)"; return 0; }
        [ -f "$dbfile" ] || { warn "БД $dbfile не найдена — пропускаю донастройку подписки"; return 0; }
        db_exec() { sqlite3 "$dbfile" "$1" 2>/dev/null; }
    fi

    # Пробуем таблицу/ключ. Если схема изменилась в новой версии 3x-ui — тихо выходим.
    local probe
    probe=$(db_exec "SELECT count(*) FROM settings WHERE key='subEnable';" || true)
    if ! [[ "$probe" =~ ^[0-9]+$ ]]; then
        warn "Схема настроек 3x-ui не распознана (возможно, новая версия) — пропускаю донастройку подписки."
        warn "Настрой вручную в панели: Subscription → включить JSON, задать URI-пути и шаблон примечания."
        return 0
    fi

    # Обновляем только существующие ключи. Отсутствующий ключ = 0 строк, не ошибка.
    db_exec "UPDATE settings SET value='true'                 WHERE key='subEnable';"     >/dev/null || true
    db_exec "UPDATE settings SET value='true'                 WHERE key='subJsonEnable';" >/dev/null || true
    db_exec "UPDATE settings SET value='$XUI_SUB_PATH'        WHERE key='subPath';"       >/dev/null || true
    db_exec "UPDATE settings SET value='$XUI_SUB_JSON_PATH'   WHERE key='subJsonPath';"   >/dev/null || true
    db_exec "UPDATE settings SET value='$XUI_REMARK_TEMPLATE' WHERE key='remarkTemplate';" >/dev/null || true

    systemctl restart x-ui 2>/dev/null || true
    log "Настройки подписки 3x-ui применены (JSON on, subPath=$XUI_SUB_PATH, subJsonPath=$XUI_SUB_JSON_PATH, remarkTemplate обновлён)"
}

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 5: 3x-ui панель
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_XUI" = "1" ]; then
    step "Установка 3x-ui (официальный установщик)"
    if [ -d "/usr/local/x-ui" ]; then
        warn "3x-ui уже установлен в /usr/local/x-ui, пропускаем"
    else
        # Запускаем ОФИЦИАЛЬНЫЙ установщик ИНТЕРАКТИВНО — чтобы его родной вопрос
        # выбора БД (SQLite / PostgreSQL) видел ты и отвечал сам.
        # Почему не через env XUI_DB_TYPE=postgres: в неинтерактивном режиме эта
        # переменная наследуется бинарником x-ui, которого установщик вызывает для
        # чтения настроек ещё ДО создания DSN → "Database initialization failed".
        # В интерактиве БД ставится в правильном порядке, проблемы нет.
        echo
        warn "Сейчас запустится интерактивный установщик 3x-ui. Ответь на его вопросы:"
        warn "  • Database Selection: для большого числа клиентов (тысячи) выбирай 2) PostgreSQL,"
        warn "    для небольшого — 1) SQLite. PostgreSQL: далее выбери 1) Install locally."
        warn "  • Panel Port: можно оставить случайный (Enter) или задать свой."
        warn "  • SSL Certificate Setup: выбирай 3) Custom SSL Certificate."
        warn "    nginx проксирует панель по https (proxy_pass https://127.0.0.1), поэтому"
        warn "    ей нужен серт — его уже выпустил шаг nginx выше. Введи пути:"
        warn "      сертификат:     /etc/ssl/private/cert.crt"
        warn "      приватный ключ: /etc/ssl/private/private.key"
        warn "    НЕ выбирай 4) Skip SSL — панель тогда отдаёт http, а nginx ждёт https → 502."
        echo
        if [ -e /dev/tty ]; then
            bash <(curl -Ls https://raw.githubusercontent.com/mhsanaei/3x-ui/master/install.sh) </dev/tty
        else
            # Нет терминала (--auto / CI): установщик уйдёт в NONINTERACTIVE и поставит
            # SQLite. Для PostgreSQL в этом режиме задай XUI_DB_TYPE=postgres и XUI_DB_DSN
            # заранее (см. docs), иначе панель ставится на SQLite по умолчанию.
            warn "Нет /dev/tty — установщик 3x-ui пойдёт неинтерактивно (по умолчанию SQLite)."
            bash <(curl -Ls https://raw.githubusercontent.com/mhsanaei/3x-ui/master/install.sh) <<< $'\n\n\n\n\n\n'
        fi
        log "3x-ui установлен. Доступ: x-ui (CLI) или https://SERVER:RANDOM_PORT/PATH"
        warn "ВНИМАНИЕ: запиши логин/пароль/порт/путь из вывода установщика выше!"
    fi
    systemctl enable x-ui 2>/dev/null || true
    systemctl status x-ui --no-pager | head -5 || true

    # Донастройка подписки (best-effort; не роняет установку при смене схемы БД).
    apply_xui_sub_settings || true
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 6: 3proxy (сборка из исходников + конфиг + systemd)
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_3PROXY" = "1" ]; then
    step "Сборка 3proxy из исходников"
    if [ -x "/usr/local/bin/3proxy" ]; then
        warn "3proxy уже собран в /usr/local/bin/3proxy"
    else
        TMP_DIR=$(mktemp -d)
        cd "$TMP_DIR"
        git clone -q https://github.com/3proxy/3proxy.git
        cd 3proxy
        ln -sf Makefile.Linux Makefile
        make -j$(nproc) >/dev/null 2>&1
        if [ ! -f bin/3proxy ]; then err "Сборка 3proxy упала"; exit 1; fi
        cp bin/3proxy /usr/local/bin/3proxy
        chmod +x /usr/local/bin/3proxy
        cd /
        rm -rf "$TMP_DIR"
        log "3proxy скомпилирован → /usr/local/bin/3proxy"
    fi

    step "Конфиг 3proxy"
    id proxy >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d /var/lib/3proxy proxy
    mkdir -p /etc/3proxy /var/log/3proxy /var/lib/3proxy
    chown proxy:proxy /var/log/3proxy /var/lib/3proxy

    sed -e "s|PROXY_USER|$PROXY_USER|g" \
        -e "s|PROXY_PASSWORD|$PROXY_PASS|g" \
        -e "s|ALLOWED_IP|$PROXY_ALLOWED_IP|g" \
        "$REPO_ROOT/proxy/3proxy.cfg.template" > /etc/3proxy/3proxy.cfg
    chmod 600 /etc/3proxy/3proxy.cfg
    chown root:proxy /etc/3proxy/3proxy.cfg
    log "Конфиг создан: /etc/3proxy/3proxy.cfg (логин $PROXY_USER, whitelist $PROXY_ALLOWED_IP)"

    step "systemd-unit для 3proxy"
    cp -v "$REPO_ROOT/proxy/3proxy.service" /etc/systemd/system/3proxy.service
    systemctl daemon-reload
    systemctl enable 3proxy
    systemctl restart 3proxy
    sleep 2
    if systemctl is-active --quiet 3proxy; then
        log "3proxy запущен на 8888/tcp. URL: http://$PROXY_USER:***@$(curl -s4 ifconfig.me):8888"
    else
        err "3proxy не запустился. journalctl -u 3proxy"
        journalctl -u 3proxy -n 20 --no-pager
    fi
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 7: fail2ban + наши nginx-фильтры
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_FAIL2BAN" = "1" ]; then
    step "Установка fail2ban + nginx-фильтров"
    apt-get install -y -qq fail2ban

    cp -v "$REPO_ROOT/security/fail2ban-jail.local"      /etc/fail2ban/jail.local
    cp -v "$REPO_ROOT/security/nginx-badbots.conf"       /etc/fail2ban/filter.d/nginx-badbots.conf
    cp -v "$REPO_ROOT/security/nginx-tlsjunk.conf"       /etc/fail2ban/filter.d/nginx-tlsjunk.conf
    cp -v "$REPO_ROOT/security/nginx-authabuse.conf"     /etc/fail2ban/filter.d/nginx-authabuse.conf

    systemctl enable fail2ban
    systemctl restart fail2ban
    sleep 2
    fail2ban-client status 2>/dev/null || warn "fail2ban-client недоступен, проверь руками"
    log "fail2ban активен с 4 jail'ами"
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 8: Security & Routing Optimization (post-install, опционально)
# Всё интерактивно и по умолчанию ВЫКЛЮЧЕНО — при отказе скрипт идёт дальше,
# как и раньше. Ничего из базовой установки эти функции не меняют.
# ═════════════════════════════════════════════════════════════════════════════

# Изоляция панели 3x-ui за nginx (панель слушает только 127.0.0.1).
# Поддержаны обе БД панели (PostgreSQL/SQLite) — тип определяется автоматически.
isolate_panel_behind_nginx() {
    local NGINX_SITE=/etc/nginx/sites-available/appaz
    [ -f "$NGINX_SITE" ] || { warn "Конфиг nginx $NGINX_SITE не найден — пропускаю"; return 1; }

    # Определяем, как обращаться к БД панели.
    local dbtype
    dbtype=$(xui_result_get XUI_DB_TYPE 2>/dev/null)
    [ -z "$dbtype" ] && dbtype=$(grep -oP 'XUI_DB_TYPE=\K\S+' /etc/default/x-ui 2>/dev/null || echo sqlite)
    if [ "$dbtype" = "postgres" ]; then
        command -v psql >/dev/null 2>&1 || { warn "psql не найден — пропускаю изоляцию"; return 1; }
        db_exec() { sudo -u postgres psql -d xui -tAc "$1" 2>/dev/null; }
    else
        [ -f /etc/x-ui/x-ui.db ] || { warn "БД /etc/x-ui/x-ui.db не найдена — пропускаю изоляцию"; return 1; }
        command -v sqlite3 >/dev/null 2>&1 || apt-get install -y -qq sqlite3 >/dev/null 2>&1 || { warn "sqlite3 недоступен — пропускаю изоляцию"; return 1; }
        db_exec() { sqlite3 /etc/x-ui/x-ui.db "$1" 2>/dev/null; }
    fi

    # Динамически читаем секретный путь и порт панели.
    local PANEL_PATH PANEL_PORT
    PANEL_PATH=$(db_exec "SELECT value FROM settings WHERE key='webBasePath';")
    PANEL_PORT=$(db_exec "SELECT value FROM settings WHERE key='webPort';")
    [ -z "$PANEL_PORT" ] && PANEL_PORT=2083
    if [ -z "$PANEL_PATH" ] || [[ "$PANEL_PATH" != /* ]]; then
        warn "Не удалось прочитать webBasePath из БД панели — пропускаю изоляцию (настрой вручную)"
        return 1
    fi
    [[ "$PANEL_PATH" != */ ]] && PANEL_PATH="${PANEL_PATH}/"

    # 1) Панель слушает только localhost + рестарт.
    db_exec "UPDATE settings SET value='127.0.0.1' WHERE key='webListen';" >/dev/null || true
    db_exec "UPDATE settings SET value='127.0.0.1' WHERE key='subListen';" >/dev/null || true
    systemctl restart x-ui 2>/dev/null || true
    log "Панель 3x-ui изолирована на 127.0.0.1 (webListen/subListen обновлены)"

    # 2) Инъекция location панели в nginx (с бэкапом и откатом при провале).
    cp -a "$NGINX_SITE" "${NGINX_SITE}.bak.$(date +%s)"
    if ! grep -q "location \^~ ${PANEL_PATH}" "$NGINX_SITE"; then
        local tmpblock; tmpblock=$(mktemp)
        cat > "$tmpblock" <<NGINXBLOCK
    # 3x-ui панель за реверс-прокси (изолирована на 127.0.0.1:${PANEL_PORT})
    location ^~ ${PANEL_PATH} {
        proxy_pass https://127.0.0.1:${PANEL_PORT}${PANEL_PATH};
        proxy_ssl_verify off;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }

NGINXBLOCK
        awk -v f="$tmpblock" '/location \/ \{/ && !ins {while((getline l < f)>0) print l; ins=1} {print}' \
            "$NGINX_SITE" > "${NGINX_SITE}.new" && mv "${NGINX_SITE}.new" "$NGINX_SITE"
        rm -f "$tmpblock"
        log "location ^~ ${PANEL_PATH} добавлен в nginx-конфиг"
    else
        warn "location для панели уже есть — пропускаю инъекцию"
    fi

    # 3) grpc_buffer_size 0; в блок /chri-grpc.
    if ! grep -q "grpc_buffer_size" "$NGINX_SITE"; then
        sed -i '/grpc_pass grpc:\/\/127.0.0.1:2053;/a\        grpc_buffer_size 0;' "$NGINX_SITE"
        log "grpc_buffer_size 0; добавлен в location /chri-grpc"
    fi

    # 4) Проверка и reload; при провале — откат из бэкапа.
    if nginx -t 2>/dev/null; then
        systemctl reload nginx
        log "nginx перезагружен. Панель теперь: https://${DOMAIN}${PANEL_PATH}"
    else
        warn "nginx -t не прошёл — откатываю конфиг из бэкапа"
        local lastbak; lastbak=$(ls -t ${NGINX_SITE}.bak.* 2>/dev/null | head -1)
        [ -n "$lastbak" ] && cp -a "$lastbak" "$NGINX_SITE"
        nginx -t 2>/dev/null && systemctl reload nginx 2>/dev/null || true
        return 1
    fi
    return 0
}

# NAT + UFW для Hysteria2 Port Hopping (udp 20000-30000 → 443).
setup_port_hopping() {
    local BR=/etc/ufw/before.rules
    [ -f "$BR" ] || { warn "$BR не найден — пропускаю port hopping"; return 1; }

    ufw allow 20000:30000/udp comment 'Hysteria2 port hopping' >/dev/null 2>&1 || true
    log "ufw: открыт диапазон 20000:30000/udp"

    if grep -q "dport 20000:30000" "$BR"; then
        warn "NAT-правило port hopping уже есть в $BR — пропускаю вставку"
    else
        cp -a "$BR" "${BR}.bak.$(date +%s)"
        awk '/^\*filter/ && !ins {
                print "*nat";
                print ":PREROUTING ACCEPT [0:0]";
                print "-A PREROUTING -p udp --dport 20000:30000 -j REDIRECT --to-ports 443";
                print "COMMIT";
                print "";
                ins=1
             } {print}' "$BR" > "${BR}.new" && mv "${BR}.new" "$BR"
        log "NAT-блок вставлен в $BR (udp 20000:30000 → 443)"
    fi

    if ufw reload >/dev/null 2>&1; then
        log "Port hopping активен: udp 20000-30000 → Hysteria2 (443)"
    else
        warn "ufw reload не прошёл — проверь /etc/ufw/before.rules вручную"
        return 1
    fi
    return 0
}

# ── Интерактивные вопросы (пропускаются в --auto и без терминала) ────────────
if [ "$AUTO" != "1" ]; then
    step "Оптимизация безопасности и маршрутизации (опционально)"

    # 8.1 Изоляция панели — только если ставились и nginx, и 3x-ui.
    if [ "$INSTALL_XUI" = "1" ] && [ "$INSTALL_NGINX" = "1" ] && [ -d /usr/local/x-ui ]; then
        read -p "Спрятать панель 3x-ui за nginx (изолировать на 127.0.0.1)? [y/N] " ANS_ISO || ANS_ISO=""
        if [[ "${ANS_ISO:-N}" =~ ^[Yy] ]]; then
            # PANEL_ISOLATED=1 → enroll ниже пошлёт в карточку порт 443 (панель теперь
            # доступна ТОЛЬКО через nginx:443 + base_path; raw webPort слушает 127.0.0.1).
            if isolate_panel_behind_nginx; then PANEL_ISOLATED=1; else warn "Изоляция панели не завершилась — проверь вручную"; fi
        else
            log "Изоляция панели пропущена (панель осталась как есть)"
        fi
    fi

    # 8.2 NAT + Port Hopping — только если ставился ufw и это НЕ мост
    # (мосту Hysteria/хоппинг не нужен — только 80/443).
    if [ "$INSTALL_UFW" = "1" ] && [ "$ROLE" != "bridge" ]; then
        read -p "Настроить UFW + Port Hopping (20000-30000/udp → Hysteria2 443)? [y/N] " ANS_HOP || ANS_HOP=""
        if [[ "${ANS_HOP:-N}" =~ ^[Yy] ]]; then
            setup_port_hopping || warn "Настройка port hopping не завершилась — проверь вручную"
        else
            log "Port hopping пропущен"
        fi
    fi
fi

# ═════════════════════════════════════════════════════════════════════════════
# Backend forced-command SSH-ключ (M4) — авто-установка, если передан
# ═════════════════════════════════════════════════════════════════════════════
# Ставим ИМЕННО нод-ограниченный ключ бэкенда (command="node-agent.sh",no-pty,
# no-*-forwarding) через install-backend-key.sh — least-privilege, только наш агент.
# $REPO_ROOT релокатабелен → AGENT_PATH указывает на node-agent.sh текущей раскладки
# (/opt/appaz-vpn мастер-путь или git-путь). Личный SSH-ключ мастера сюда не попадает.
if [ -n "$BACKEND_NODE_PUBKEY" ]; then
    step "Backend SSH-доступ (forced-command node-agent.sh)"
    if AGENT_PATH="$REPO_ROOT/deploy/node-agent.sh" \
         bash "$REPO_ROOT/deploy/install-backend-key.sh" "$BACKEND_NODE_PUBKEY"; then
        log "backend-ключ установлен — бэкенд сможет подключиться к ноде по SSH"
    else
        warn "install-backend-key.sh не отработал — поставь ключ вручную (docs/11)"
    fi
fi

# ═════════════════════════════════════════════════════════════════════════════
# Финальный summary
# ═════════════════════════════════════════════════════════════════════════════
step "Установка завершена"

cat <<SUMMARY

╔══════════════════════════════════════════════════════════════════════╗
║  Что установлено и работает                                          ║
╠══════════════════════════════════════════════════════════════════════╣
$([ "$INSTALL_BASE" = "1" ]     && echo "║  ✓ Базовые пакеты                                                    ║")
$([ "$INSTALL_SYSCTL" = "1" ]   && echo "║  ✓ sysctl-hardening активен                                          ║")
$([ "$INSTALL_UFW" = "1" ]      && echo "║  ✓ ufw настроен и активен                                            ║")
$([ "$INSTALL_NGINX" = "1" ]    && echo "║  ✓ nginx + сертификат для $DOMAIN                                    ║")
$([ "$INSTALL_XUI" = "1" ]      && echo "║  ✓ 3x-ui панель                                                       ║")
$([ "$INSTALL_3PROXY" = "1" ]   && echo "║  ✓ 3proxy на 8888/tcp                                                ║")
$([ "$INSTALL_FAIL2BAN" = "1" ] && echo "║  ✓ fail2ban + 4 jail                                                  ║")
╚══════════════════════════════════════════════════════════════════════╝

Что нужно сделать руками после установки:

1. Если ставили 3x-ui — открой панель и создай инбаунды:
   • NL WS:        port=10000  listen=127.0.0.1  protocol=vless  network=ws  path=/api/render/stream
   • NL WS 2:      port=10005  listen=127.0.0.1  protocol=vless  network=ws  path=/ws-vpn-2
   • NL HYSTERIA:  port=443    protocol=hysteria2 (UDP, основной)
   • NL HYSTERIA 4G: port=1443 protocol=hysteria2 (UDP, бэкап)
   • NL VLESS Reality: port=8443  protocol=vless  security=reality  donor=www.sony.com
   • NL GRPC:      port=2053  protocol=vless  network=grpc

2. Закрой SSH-вход по паролю:
   • Скопируй свой публичный SSH-ключ в /root/.ssh/authorized_keys
   • В /etc/ssh/sshd_config: PasswordAuthentication no
   • systemctl restart ssh

3. Проверь работу:
   • curl -ksI https://$DOMAIN/         # должен быть HTTP/2 200
   • systemctl status nginx fail2ban 3proxy x-ui
   • ss -tlnp ; ss -ulnp

4. Подробнее в docs/01-quickstart.md

SUMMARY

if [ "$ROLE" = "bridge" ] && [ "${BRIDGE_STANDALONE:-0}" = "1" ]; then
cat <<BRIDGESUM
╔══════════════════════════════════════════════════════════════════════╗
║  CDN-МОСТ (bridge) поднят — standalone-xray                          ║
╚══════════════════════════════════════════════════════════════════════╝
  exit:            ${EXIT_HOST}:${EXIT_PORT:-443}  (транспорт: ${EXIT_NET})
  xHTTP-путь:      ${BRIDGE_PATH}
  UUID клиента:    ${BRIDGE_CLIENT_UUID}
  локальный порт:  127.0.0.1:${BRIDGE_PORT}

  На exit '${EXIT_HOST}' должен быть инбаунд под транспорт '${EXIT_NET}'
  (${EXIT_NET} = reality → Reality-инбаунд на :${EXIT_PORT:-443};
   tcptls → VLESS TCP+TLS; ws → WS-путь ${EXIT_WS_PATH:-/api/render/stream})
  с добавленным клиентом-UUID ${EXIT_UUID} — иначе тоннель не встанет.

  Клиентский профиль (VLESS xHTTP), address/SNI/Host = <CDN-домен, напр. cdn.siha.one>:
    port=443  network=xhttp  path=${BRIDGE_PATH}  TLS=on  id=${BRIDGE_CLIENT_UUID}
    XHTTP extra: mode=packet-up, uplinkHTTPMethod=OPTIONS, xPaddingObfsMode=on,
      xPaddingKey=dc, xPaddingHeader=X-Cache, xPaddingMethod=tokenish,
      xPaddingPlacement=queryInHeader

  Гейт A (через CDN): curl -sS -D- -o/dev/null -X OPTIONS --data-binary 'test' \\
    https://<CDN-домен>/cdn-check   → 204 / X-Origin-Method: OPTIONS / Content-Length: 4
  Проверка тоннеля origin→exit (на ноде):
    xray-инбаунд отдаёт трафик на ${EXIT_HOST}; выход = IP exit-ноды.

BRIDGESUM
elif [ "$ROLE" = "bridge" ]; then
cat <<BRIDGEPANELSUM
╔══════════════════════════════════════════════════════════════════════╗
║  CDN-МОСТ (bridge) — инбаунд ведётся в ПАНЕЛИ 3x-ui                  ║
╚══════════════════════════════════════════════════════════════════════╝
  standalone-xray НЕ создавался (установлен 3x-ui — не плодим 2-й xray).
  nginx проксирует ${BRIDGE_PATH} → 127.0.0.1:${BRIDGE_PORT}.

  Заведи мост одним из способов:
   • В ПАНЕЛИ 3x-ui — from-cdn инбаунд на 127.0.0.1:${BRIDGE_PORT}
       vless, network=xhttp, mode=packet-up, path=${BRIDGE_PATH}
       xPadding: key=dc header=X-Cache method=tokenish placement=queryInHeader
     + outbound (VLESS) на exit-ноду; или
   • Через backend — кнопка «link origin» в админке (сама создаст
     from-cdn инбаунды и перепишет nginx на сокеты).

  Гейт A (через CDN): curl -sS -D- -o/dev/null -X OPTIONS --data-binary 'test' \\
    https://<CDN-домен>/cdn-check   → 204 / X-Origin-Method: OPTIONS / Content-Length: 4

BRIDGEPANELSUM
fi

# ── Финальные действия: JSON-отчёт + время + TG ────────────────────────────
SCRIPT_END_TS=$(date +%s)
ELAPSED=$((SCRIPT_END_TS - SCRIPT_START_TS))
ELAPSED_MIN=$((ELAPSED / 60))
ELAPSED_SEC=$((ELAPSED % 60))

if [ "$INSTALL_XUI" = "1" ] && [ -n "${TG_BOT_TOKEN:-}" ]; then
    log "Шлю отчёт для мастер-сервера в Telegram"
    report_panel_to_tg_interactive "${DOMAIN:-appaz.xyz}" || warn "Не удалось отправить отчёт в TG"
fi

tg_notify "✅ deploy.sh finished
Host: $(hostname)
Duration: ${ELAPSED_MIN}m ${ELAPSED_SEC}s"

# ── ФЛАГ сервера (клиентское имя) — спрашиваем ОДИН раз, ДО шаблонов и enroll ────
# Используется и для ПРЕФИКСА имён создаваемых подключений (apply-templates: `🇳🇱 xHTTP`,
# `[flag-tag]`→код страны), и для display_name карточки (enroll-exit). Только ROLE=exit +
# master-путь + есть флаги на мастере. _flag = НОМЕР (для enroll); FLAG_EMOJI/FLAG_CODE
# (эмодзи/код флага, мастер считает их сам) экспортируем для apply-templates.sh.
_flag=""; export FLAG_EMOJI="" FLAG_CODE=""
if [ "$ROLE" != "bridge" ] && command -v enroll_available >/dev/null 2>&1 && enroll_available; then
    _flags_json="$(enroll_fetch_flags 2>/dev/null || true)"
    _flags_n="$(printf '%s' "$_flags_json" | enroll_flag_count 2>/dev/null || echo 0)"
    if [ "${_flags_n:-0}" -gt 0 ] 2>/dev/null; then
        echo "Имя сервера для клиентов (флаг) — выбери номер (Enter — пропустить):"
        printf '%s\n' "$_flags_json" | enroll_flag_menu
        printf 'Номер: '
        read -r _flag </dev/tty 2>/dev/null || read -r _flag || _flag=""
        case "$_flag" in ''|*[!0-9]*) _flag="";; esac
        if [ -n "$_flag" ]; then
            _fidx=$((_flag-1))
            FLAG_EMOJI="$(printf '%s' "$_flags_json" | jq -r ".flags[$_fidx].emoji // \"\"" 2>/dev/null)"
            FLAG_CODE="$(printf '%s' "$_flags_json" | jq -r ".flags[$_fidx].code // \"\"" 2>/dev/null)"
            export FLAG_EMOJI FLAG_CODE
            log "Флаг сервера: ${FLAG_EMOJI:-—} (код ${FLAG_CODE:-—})"
        fi
    fi
fi

# ── Шаблоны подключений: предложить создать инбаунды из шаблонов мастера ────
# Только ROLE=exit с панелью и master-путь (известны NOTIFY_RELAY_*/TEMPLATES_* →
# есть деплой-токен). apply-templates.sh тянет ВКЛючённые шаблоны с мастера и создаёт
# инбаунды через 3x-ui API (идемпотентно по маркеру @tpl/порту), ПЕРЕД именем ставит
# ФЛАГ (FLAG_EMOJI/FLAG_CODE из env выше). git-путь без токена — блок пропускается.
if [ "$INSTALL_XUI" = "1" ] && [ "$ROLE" != "bridge" ] \
   && [ -n "${NOTIFY_RELAY_URL:-}${TEMPLATES_URL:-}" ] \
   && [ -f "$SCRIPT_DIR/apply-templates.sh" ]; then
    if ask_yn "Создать на ноде подключения из шаблонов мастера?" N; then
        # NODE_DOMAIN="$DOMAIN" → apply-templates подставит домен ЭТОЙ ноды в host/SNI полей
        # шаблонов (ws host / xhttp host / tls serverName / externalProxy …); reality спросит.
        NODE_DOMAIN="$DOMAIN" bash "$SCRIPT_DIR/apply-templates.sh" \
          || warn "apply-templates.sh завершился с ошибкой (повтори из админки: карточка ноды → «Применить шаблоны»)"
    else
        log "Шаблоны пропущены (создашь позже из админки: карточка ноды → «Применить шаблоны»)."
    fi
fi

# ── Саморегистрация EXIT-ноды на мастере (enroll-exit) ──────────────────────
# ROLE=exit с панелью и master-путь. Создать НОВУЮ карточку или ИЗМЕНИТЬ существующую
# (по id) панель-кредами этой ноды. Если у карточки есть бек — мастер перезаведёт туннель.
# Гейт на мастере — NODE_ENROLL_ENABLED (деф. off → 404; тогда просто предупредим).
if [ "$INSTALL_XUI" = "1" ] && [ "$ROLE" != "bridge" ] \
   && command -v enroll_available >/dev/null 2>&1 && enroll_available; then
    if ask_yn "Добавить/обновить карточку этой ноды на мастере?" N; then
        _mode=new; _cid=""
        if ask_yn "Изменить СУЩЕСТВУЮЩУЮ карточку (а не создавать новую)?" N; then
            _mode=edit
            printf 'ID существующей карточки на мастере: '
            read -r _cid </dev/tty 2>/dev/null || read -r _cid || _cid=""
        fi
        _eip=$(enroll_public_ip); _esport=$(enroll_sshd_port)
        _epport=$(xui_result_get XUI_PANEL_PORT 2>/dev/null)
        _eppath=$(xui_result_get XUI_WEB_BASE_PATH 2>/dev/null)
        _eptok=$(xui_result_get XUI_API_TOKEN 2>/dev/null)
        _eplogin=$(xui_result_get XUI_USERNAME 2>/dev/null)
        # Панель за nginx (изолирована) → raw webPort слушает 127.0.0.1, снаружи мёртв;
        # мастер ходит через nginx:443 + base_path → в карточку шлём порт 443.
        [ "${PANEL_ISOLATED:-0}" = "1" ] && { _epport=443; log "Панель за nginx → порт карточки 443."; }
        # Техническое имя карточки — заданное в init-server (SIHA_SERVER_NAME), иначе hostname.
        # client_host=$DOMAIN (домен для клиентов). extra_ips=все IP ноды (мастер отфильтрует
        # публичные и заменит ими доп-IP карточки). Клиентское имя (флаг) — _flag (номер).
        _epl=$(enroll_exit_payload "$NOTIFY_RELAY_TOKEN" "$_mode" "$_cid" "${SIHA_SERVER_NAME:-$(hostname)}" \
               "$_eip" "$_epport" "$_eppath" "$_eplogin" "$_eptok" "$_esport" "$_flag" \
               "${DOMAIN:-}" "$(hostname -I 2>/dev/null)")
        # enroll — BEST-EFFORT: curl -f отдаёт 22 на 404 (NODE_ENROLL_ENABLED off) /
        # 403 (пароль токена без тикета); под set -e это РОНЯЛО весь deploy.sh на шаге
        # регистрации (боевой exit 22). Глушим → просто предупреждаем ниже.
        _eresp=$(enroll_post enroll-exit "$_epl") || _eresp=""
        if enroll_ok "$_eresp"; then
            log "✓ Карточка на мастере обновлена ($_mode): $_eresp"
            log "  Дозаполни в Админке пулы/тариф и включи ноду (новая создаётся выключенной)."
        else
            warn "Не удалось зарегистрировать ноду автоматически: ${_eresp:-нет ответа}."
            warn "  disabled → включи NODE_ENROLL_ENABLED (+рестарт sihaweb); token_locked →"
            warn "  у токена пароль, подними ноду через bootstrap со вводом пароля; card_not_found →"
            warn "  нет карточки с таким id. Либо заведи карточку вручную в Админке."
        fi
    fi
fi

log "Готово за ${ELAPSED_MIN}m ${ELAPSED_SEC}s. Удачи."
