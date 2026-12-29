#!/bin/bash
# ============================================================================
# appaz-vpn deploy.sh
# Универсальный установщик для Ubuntu 22.04/24.04
# Ставит: nginx + LE + 3x-ui + 3proxy + fail2ban + sysctl + ufw
# ----------------------------------------------------------------------------
# Использование:
#   sudo bash deploy.sh                       # интерактивный режим
#   sudo bash deploy.sh --auto                # неинтерактивный, всё ставим
#   sudo DOMAIN=node.invalid bash deploy.sh --auto
# ============================================================================

set -e
set -o pipefail

# ── Цвета и хелперы ─────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log()  { echo -e "${GREEN}[+]${NC} $*"; }
warn() {
    local status=$? reason=$1
    shift
    echo -e "${YELLOW}[!]${NC} $*"
    [[ "$status" != 0 ]] || status=""
    journal_report warning "${JOURNAL_PHASE:-deploy}" "$reason" "$status" "${BASH_LINENO[0]}"
}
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
    [ -z "${!var:-}" ] || return 0
    if [ "$AUTO" = 1 ]; then value=$default
    else read -r -p "$prompt [$default]: " value; fi
    printf -v "$var" '%s' "${value:-$default}"
}

ask_secret() {
    local prompt="$1" var="$2" value
    [ -z "${!var:-}" ] || return 0
    [ "$AUTO" != 1 ] || { err "Не задан $var"; exit 1; }
    read -rs -p "$prompt: " value
    echo
    printf -v "$var" '%s' "$value"
}

# ── Подключение библиотек уведомлений (notify.sh + report.sh) ───────────────
SCRIPT_DIR_BOOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR_BOOT/lib/presets.sh"
source "$SCRIPT_DIR_BOOT/lib/xui-tls.sh"
JOURNAL_PHASE=deploy
journal_guard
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
        JOURNAL_LINE=$line_no
        # The trap sees the command, but only a fixed executable name can leave this shell.
        local executable=${BASH_COMMAND%% *}
        JOURNAL_COMMAND=${executable##*/}
        tg_notify_error "deploy.sh failed (exit $exit_code) at line $line_no" "Host: $(hostname)"
    fi
}
trap 'on_error $LINENO' ERR

# Спрашиваем про TG-уведомления (если ещё не настроены)
setup_tg_notifications() {
    if managed; then unset TG_BOT_TOKEN TG_CHAT_ID NOTIFY_PROXY; return; fi
    if ask_yn "Включить Telegram-уведомления о ходе установки (личный бот, ручной режим)?" N; then
        ask_secret "Telegram bot token" TG_BOT_TOKEN
        ask_str    "Telegram chat ID"   TG_CHAT_ID
        # Прокси для Telegram: если у ноды нет прямого доступа к api.telegram.org
        # (РФ-блок), слать через прокси (напр. прокси на мастере). Пусто = напрямую.
        echo "Зарубежная нода — оставьте поле пустым (Enter), соединение напрямую."
        echo "Только для РФ-нод — укажите прокси мастера или зарубежного релея."
        if [ "$AUTO" != 1 ]; then ask_secret "Прокси для Telegram (host:port или http://user:pass@host:port)" NOTIFY_PROXY; fi
        log "Уведомления включены на время установки."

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
  DOMAIN          основной домен (например node.invalid)
  EMAIL           email для Let's Encrypt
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
    EXIT_HOST         хост exit-ноды (напр. nl.node.invalid)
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
install_notifications "$ROLE"
journal_report info deploy role
select_country
ZONE=""
DOMAIN=${DOMAIN:-}
SSH_PORT=${SSH_PORT:-}
if managed; then
    SSH_PORT=$(enroll_sshd_port)
    [[ "$SSH_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || exit 1
    EMAIL=$(jq -r .email "$INSTALL_STATE/preset")
    JOURNAL_PHASE=dns
    select_zone
fi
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
ask_yn "[6/7] 3proxy (HTTPS с whitelist и паролем)"           N && INSTALL_3PROXY=1 || INSTALL_3PROXY=0
ask_yn "[7/7] fail2ban + наши nginx-фильтры"                    Y && INSTALL_FAIL2BAN=1 || INSTALL_FAIL2BAN=0

# Мост (bridge) не нуждается в 3proxy — принудительно выключаем.
[ "$ROLE" = "bridge" ] && INSTALL_3PROXY=0

# ── Параметры ufw (SSH-порт) ─────────────────────────────────────────────────
if [ "$INSTALL_UFW" = "1" ]; then
    JOURNAL_PHASE=ufw
    step "Параметры ufw"
    # `|| true` обязателен: при дефолтном sshd_config (строка `Port` закомментирована)
    # grep ничего не находит и возвращает 1, что под `set -e`+`pipefail` уронило бы скрипт.
    SSHD_CURRENT_PORT=$(grep -Po '^\s*Port\s+\K[0-9]+' /etc/ssh/sshd_config 2>/dev/null | tail -1 || true)
    ask_str "SSH порт (на котором реально слушает sshd)" SSH_PORT "${SSHD_CURRENT_PORT:-22}"
    if [ -n "$SSHD_CURRENT_PORT" ] && [ "$SSHD_CURRENT_PORT" != "$SSH_PORT" ]; then
        warn ssh_port "sshd сейчас слушает на $SSHD_CURRENT_PORT, а не на $SSH_PORT — проверь, не отрежет ли ufw доступ!"
    fi
fi

# ── Параметры (если nginx или 3proxy будут ставиться) ───────────────────────
if [ "$INSTALL_NGINX" = "1" ]; then
    JOURNAL_PHASE=nginx
    step "Параметры nginx + SSL"
    if [[ -z "$ZONE" ]]; then
        ask_str "Основной домен (без www)" DOMAIN ""
    else
        DOMAIN="$FLAG_CODE · $ZONE (автоматически)"
    fi
    ask_str "Email для Let's Encrypt" EMAIL ""
    [[ "$EMAIL" =~ ^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,63}$ ]] || { JOURNAL_FAILURE=email; err "Проверьте email"; exit 1; }
    SSL_METHOD=http-01
fi

# ── Параметры CDN-моста (bridge) ────────────────────────────────────────────
if [ "$ROLE" = "bridge" ]; then
    JOURNAL_PHASE=xray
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
        ask_str "Хост exit-ноды (куда мост шлёт трафик, напр. nl.node.invalid)"  EXIT_HOST ""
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
            *) warn transport "Неизвестный выбор '$EXIT_TRANSPORT' — беру Reality"; EXIT_NET=reality ;;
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
    JOURNAL_PHASE=proxy
    step "Параметры 3proxy"
    [[ "$INSTALL_NGINX" == 1 || ( -n "$DOMAIN" && -s /etc/ssl/private/cert.crt && -s /etc/ssl/private/private.key ) ]] ||
        { JOURNAL_FAILURE=cert; err "Для HTTPS-прокси выберите установку nginx с сертификатом или укажите домен уже установленного сертификата"; exit 1; }
    if managed; then
        command -v systemd-creds >/dev/null && systemd-creds --help | grep -q 'encrypt' ||
            { JOURNAL_FAILURE=proxy_presets; err "Для 3proxy нужен systemd-creds с поддержкой encrypt"; exit 1; }
        preset .proxy >/dev/null || { JOURNAL_FAILURE=proxy_presets; err "Подключите 3proxy в пресете мастера"; exit 1; }
        PROXY_USER=$(preset .login)
        PROXY_ALLOWED_IP=$(preset '([.master]+.extra)|unique|join(",")')
    else
        ask_str "Логин для прокси" PROXY_USER ""
        ask_secret "Пароль для прокси (12–120 знаков)" PROXY_PASS
        ask_str "Whitelist IPv4 (через запятую)" PROXY_ALLOWED_IP ""
        [[ "$PROXY_PASS" =~ ^[a-zA-Z0-9_!@%+=.,~-]{12,120}$ ]] || { JOURNAL_FAILURE=proxy_creds; err "Недопустимый пароль"; exit 1; }
    fi
    [[ "$PROXY_USER" =~ ^[a-zA-Z0-9_.-]{1,48}$ ]] || exit 1
    [[ "$PROXY_ALLOWED_IP" =~ ^[0-9.,]+$ ]] || exit 1
    for addr in ${PROXY_ALLOWED_IP//,/ }; do
        [[ "$addr" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ && "$addr" != 0.0.0.0 ]] || exit 1
    done

fi

# ── Резюме ──────────────────────────────────────────────────────────────────
JOURNAL_PHASE=deploy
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
if [ "$INSTALL_3PROXY" = "1" ]; then echo "  3proxy:            HTTPS, 8888 (whitelist=$PROXY_ALLOWED_IP)"; else echo "  3proxy:            нет"; fi
echo "  fail2ban:          $([ "$INSTALL_FAIL2BAN" = "1" ] && echo ДА || echo нет)"
ask_yn "Продолжить установку?" Y || { JOURNAL_FAILURE=cancel; echo "[!] Отмена пользователем"; journal_report error deploy cancel 0; exit 0; }
if [[ "$INSTALL_NGINX" == 1 ]]; then
    JOURNAL_PHASE=dns
    if [[ -n "$ZONE" ]]; then install_dns; fi
    [[ "$DOMAIN" =~ ^([A-Za-z0-9][A-Za-z0-9-]{0,62}\.)+[A-Za-z]{2,63}$ ]] || { JOURNAL_FAILURE=dns_domain; err "Недопустимый домен"; exit 1; }
fi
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
    JOURNAL_PHASE=packages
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
    JOURNAL_PHASE=sysctl
    step "Применение sysctl-hardening"
    cp -v "$REPO_ROOT/security/99-appaz-hardening.conf" /etc/sysctl.d/99-appaz-hardening.conf
    sysctl -p /etc/sysctl.d/99-appaz-hardening.conf >/dev/null
    log "sysctl-hardening применён. tcp_syncookies=$(sysctl -n net.ipv4.tcp_syncookies)"
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 3: ufw + правила
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_UFW" = "1" ]; then
    JOURNAL_PHASE=ufw
    step "Настройка ufw"
    if managed; then
        ss -H -ltn "sport = :$SSH_PORT" | grep . >/dev/null ||
            { JOURNAL_FAILURE=ufw_ssh; err "SSH-порт не слушается. UFW оставлен без изменений."; exit 1; }
    fi
    if managed; then install_rules; else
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
        for addr in ${PROXY_ALLOWED_IP//,/ }; do ufw allow from "$addr" to any port 8888 proto tcp; done
    fi
    ufw --force enable
    fi
    log "ufw активен"
    ufw status verbose | grep -E '^[0-9]|^\s+[0-9]|Status:' | head -20
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 4: nginx + acme.sh + Let's Encrypt
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_NGINX" = "1" ]; then
    JOURNAL_PHASE=nginx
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

    JOURNAL_PHASE=dns
    step "Проверка DNS и выпуск сертификата для $DOMAIN"
    if managed; then
        expected=$(preset .ip)
        for attempt in {1..60}; do
            actual=$(getent ahostsv4 "$DOMAIN" | awk '{print $1}' | sort -u) || actual=""
            [[ "$actual" == "$expected" ]] && break
            sleep 5
        done
        [[ "$actual" == "$expected" ]] || { JOURNAL_FAILURE=dns_mismatch; err "DNS не указывает на $expected. Проверьте мастер."; exit 1; }
    fi
    mkdir -p /var/www/acme/.well-known/acme-challenge /etc/nginx/conf.d
    cat >/etc/nginx/conf.d/imperia-acme.conf <<ACME
server {
    listen 80;
    server_name $DOMAIN;
    location ^~ /.well-known/acme-challenge/ { root /var/www/acme; }
}
ACME
    nginx -t
    systemctl reload-or-restart nginx
    JOURNAL_PHASE=nginx
    systemctl is-active --quiet nginx || { JOURNAL_FAILURE=nginx_down; err "nginx не запустился, выпуск сертификата отменён"; exit 1; }
    JOURNAL_PHASE=ssl
    if [ ! -d "/root/.acme.sh" ]; then
        curl -fsSL https://get.acme.sh | sh -s email="$EMAIL" >/dev/null
    fi
    export PATH="/root/.acme.sh:$PATH"
    /root/.acme.sh/acme.sh --set-default-ca --server letsencrypt >/dev/null

    rc=0
    /root/.acme.sh/acme.sh --issue -d "$DOMAIN" --webroot /var/www/acme || rc=$?
    [[ $rc == 0 || $rc == 2 ]] || { JOURNAL_FAILURE=acme; JOURNAL_RC=$rc; err "Не удалось выпустить сертификат"; exit 1; }
    rm -f /etc/nginx/conf.d/imperia-acme.conf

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
        --reloadcmd      "systemctl reload nginx 2>/dev/null || true; systemctl try-restart x-ui 2>/dev/null || true; systemctl reload imperia-proxy-tls.service 2>/dev/null || true"
    chmod 600 /etc/ssl/private/private.key
    openssl verify -verify_hostname "$DOMAIN" -untrusted /etc/ssl/private/cert.crt /etc/ssl/private/cert.crt || { JOURNAL_FAILURE=cert; err "Сертификат не соответствует домену"; exit 1; }
    install_event ssl
    log "Сертификат установлен в /etc/ssl/private/ (reloadcmd: nginx reload + x-ui restart)"

    JOURNAL_PHASE=nginx
    step "Установка конфига nginx + сайта"
    # nginx из репозитория nginx.org не создаёт sites-available/sites-enabled
    # (это дебиановская конвенция) — создаём сами до копирования конфига.
    mkdir -p /etc/nginx/sites-available /etc/nginx/sites-enabled /etc/nginx/conf.d
    cp -v "$REPO_ROOT/nginx/nginx.conf" /etc/nginx/nginx.conf
    cp -v "$REPO_ROOT/nginx/appaz.conf" /etc/nginx/sites-available/appaz
    sed -i "s/@NODE_DOMAIN@/$DOMAIN/g" /etc/nginx/sites-available/appaz
    ln -sf /etc/nginx/sites-available/appaz /etc/nginx/sites-enabled/appaz
    rm -f /etc/nginx/conf.d/default.conf 2>/dev/null

    mkdir -p /var/www/appaz
    # Заглушка: по умолчанию website/index.html (appaz cloud-gaming). Через env
    # SITE=<subdir> ставим другой лендинг — напр. SITE=siha → website/siha/index.html
    # (бренд Siha для example.invalid-нод, чтобы не палиться appaz-гeймингом на example.invalid).
    # Fallback на дефолт, если подпапки/файла нет.
    _SITE_SRC="$REPO_ROOT/website/index.html"
    if [ -n "${SITE:-}" ] && [ -f "$REPO_ROOT/website/${SITE}/index.html" ]; then
        _SITE_SRC="$REPO_ROOT/website/${SITE}/index.html"
        log "Заглушка: SITE=${SITE} → website/${SITE}/index.html"
    fi
    cp -v "$_SITE_SRC" /var/www/appaz/index.html
    chown -R www-data:www-data /var/www/appaz 2>/dev/null || true

    # ── BRIDGE: OPTIONS→POST + буферы под padding + /cdn-check + xHTTP-локейшн ──
    # (проверенный рецепт с origin.example.invalid: CDN пропускает OPTIONS, xray ждёт POST)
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
    install_event nginx
    log "nginx запущен. Test: curl -ksI https://$DOMAIN/ | head -3"
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 4b: BRIDGE — standalone xray (xHTTP-инбаунд → WS-outbound на exit)
# Проверенный рецепт: клиент → CDN → nginx(OPTIONS→POST) → xray xHTTP(packet-up,
# padding) → VLESS+WS+TLS на СУЩЕСТВУЮЩИЙ WS-канал exit'а (bridge-UUID) → инет.
# ═════════════════════════════════════════════════════════════════════════════
if [ "$ROLE" = "bridge" ] && [ "${BRIDGE_STANDALONE:-0}" = "1" ]; then
    JOURNAL_PHASE=xray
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

# При ручной установке сохраняем прежнее включение обоих форматов.
apply_xui_sub_settings() {
    if [[ -f /etc/x-ui/x-ui.db ]] && ! command -v sqlite3 >/dev/null; then
        if [[ $(xui_result_get XUI_DB_TYPE) != postgres ]]; then apt-get install -y -qq sqlite3 || return 1; fi
    fi
    if managed; then
        xui_apply_subscription_preset "$INSTALL_STATE/preset" "${DOMAIN:-}" || return 1
    else
        xui_enable_subscriptions || return 1
    fi
    xui_settings_db "UPDATE settings SET value='$XUI_SUB_PATH'        WHERE key='subPath';"       >/dev/null || true
    xui_settings_db "UPDATE settings SET value='$XUI_SUB_JSON_PATH'   WHERE key='subJsonPath';"   >/dev/null || true
    xui_settings_db "UPDATE settings SET value='$XUI_REMARK_TEMPLATE' WHERE key='remarkTemplate';" >/dev/null || true

    # With nginx, xui_apply_tls restarts and verifies the panel after the settings change.
    if [[ "$INSTALL_NGINX" != 1 ]]; then systemctl restart x-ui || return 1; fi
    log "Настройки подписки 3x-ui применены."
}

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 5: 3x-ui панель
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_XUI" = "1" ]; then
    JOURNAL_PHASE=panel
    step "Установка 3x-ui (официальный установщик)"
    if [ -d "/usr/local/x-ui" ]; then
        log "3x-ui уже установлен в /usr/local/x-ui, пропускаем"
    else
        # Запускаем ОФИЦИАЛЬНЫЙ установщик ИНТЕРАКТИВНО — чтобы его родной вопрос
        # выбора БД (SQLite / PostgreSQL) видел ты и отвечал сам.
        # Почему не через env XUI_DB_TYPE=postgres: в неинтерактивном режиме эта
        # переменная наследуется бинарником x-ui, которого установщик вызывает для
        # чтения настроек ещё ДО создания DSN → "Database initialization failed".
        # В интерактиве БД ставится в правильном порядке, проблемы нет.
        echo
        log "Сейчас запустится интерактивный установщик 3x-ui. Ответь на его вопросы:"
        log "  • Database Selection: для большого числа клиентов (тысячи) выбирай 2) PostgreSQL,"
        log "    для небольшого — 1) SQLite. PostgreSQL: далее выбери 1) Install locally."
        log "  • Panel Port: можно оставить случайный (Enter) или задать свой."
        installer_dir=$(mktemp -d)
        installer="$installer_dir/install.sh"
        curl -qfsSL https://raw.githubusercontent.com/mhsanaei/3x-ui/master/install.sh -o "$installer"
        if [[ "$INSTALL_NGINX" == 1 ]]; then
            if xui_prepare_installer "$installer" "$installer_dir/auto-ssl.sh"; then
                installer="$installer_dir/auto-ssl.sh"
                log "Сертификат и домен $DOMAIN будут подставлены автоматически."
            else
                warn panel_version "Версия установщика изменилась. Выберите 4) Skip SSL — сертификат применится после установки."
            fi
        fi
        if [ -e /dev/tty ]; then
            IMPERIA_CERT_DOMAIN="$DOMAIN" bash "$installer" </dev/tty
        else
            XUI_SSL_MODE=none IMPERIA_CERT_DOMAIN="$DOMAIN" bash "$installer" </dev/null
        fi
        rm -f "$installer_dir/install.sh" "$installer_dir/auto-ssl.sh"
        rmdir "$installer_dir"
        install_event panel
        log "3x-ui установлен. Доступ: x-ui (CLI) или https://SERVER:RANDOM_PORT/PATH"
        log "ВНИМАНИЕ: запиши логин/пароль/порт/путь из вывода установщика выше!"
    fi
    systemctl enable x-ui 2>/dev/null || true
    systemctl status x-ui --no-pager | head -5 || true

    apply_xui_sub_settings || { JOURNAL_FAILURE=panel_sub; err "Не удалось применить настройки подписки 3x-ui."; exit 1; }
    if [[ "$INSTALL_NGINX" == 1 ]]; then
        xui_apply_tls || { JOURNAL_FAILURE=panel_tls; err "Не удалось настроить HTTPS панели. Проверьте 3x-ui и сертификат."; exit 1; }
        log "3x-ui · HTTPS панели проверен на $DOMAIN"
    fi
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 6: 3proxy (сборка из исходников + конфиг + systemd)
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_3PROXY" = "1" ]; then
    JOURNAL_PHASE=proxy
    step "Сборка 3proxy из исходников"
    if [ -x "/usr/local/bin/3proxy" ]; then
        log "3proxy уже собран в /usr/local/bin/3proxy"
    else
        TMP_DIR=$(mktemp -d)
        cd "$TMP_DIR"
        git clone -q https://github.com/3proxy/3proxy.git
        cd 3proxy
        ln -sf Makefile.Linux Makefile
        make -j$(nproc) >/dev/null 2>&1
        if [ ! -f bin/3proxy ]; then JOURNAL_FAILURE=proxy_build; err "Сборка 3proxy упала"; exit 1; fi
        cp bin/3proxy /usr/local/bin/3proxy
        chmod +x /usr/local/bin/3proxy
        cd /
        rm -rf "$TMP_DIR"
        log "3proxy скомпилирован → /usr/local/bin/3proxy"
    fi

    JOURNAL_PHASE=proxy
    step "Конфиг 3proxy"
    [[ -s /etc/ssl/private/cert.crt && -s /etc/ssl/private/private.key ]] &&
        openssl x509 -in /etc/ssl/private/cert.crt -noout -checkhost "$DOMAIN" | grep -q 'does match' ||
        { JOURNAL_FAILURE=cert; err "Для HTTPS-прокси нужен сертификат домена ноды"; exit 1; }
    python3 -IB -c 'import ipaddress,sys; assert all(ipaddress.IPv4Network(s).prefixlen for s in sys.argv[1].split(","))' "$PROXY_ALLOWED_IP" || exit 1
    id proxy >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d /var/lib/3proxy proxy
    mkdir -p /etc/3proxy /var/log/3proxy /var/lib/3proxy
    chown proxy:proxy /var/log/3proxy /var/lib/3proxy

    install -d -m700 /etc/credstore.encrypted
    cred=$(mktemp /etc/credstore.encrypted/.proxy-pass.XXXXXXXX)
    proxy_password | systemd-creds encrypt --with-key=host --name=proxy-pass - - >"$cred"
    mv "$cred" /etc/credstore.encrypted/imperia-proxy
    unset PROXY_PASS
    install -m 0700 "$REPO_ROOT/proxy/render-3proxy.sh" /etc/3proxy/render.sh
    sed -e "s|PROXY_USER|$PROXY_USER|g" -e "s|ALLOWED_IP|$PROXY_ALLOWED_IP|g" \
        "$REPO_ROOT/proxy/3proxy.cfg.template" > /etc/3proxy/3proxy.cfg
    chmod 600 /etc/3proxy/3proxy.cfg
    chown root:proxy /etc/3proxy/3proxy.cfg
    log "Конфиг 3proxy создан"

    JOURNAL_PHASE=proxy
    step "systemd-unit для 3proxy"
    cp -v "$REPO_ROOT/proxy/3proxy.service" /etc/systemd/system/3proxy.service
    install -m 0600 "$REPO_ROOT/proxy/tls.py" /etc/3proxy/tls.py
    install -m 0644 "$REPO_ROOT/proxy/imperia-proxy-tls.service" /etc/systemd/system/
    printf '%s\n' "$PROXY_ALLOWED_IP" >/etc/3proxy/allowed
    chmod 600 /etc/3proxy/allowed
    systemctl daemon-reload
    systemctl enable imperia-proxy-tls 3proxy
    systemctl restart 3proxy
    systemctl restart imperia-proxy-tls
    sleep 2
    if systemctl is-active --quiet 3proxy && systemctl is-active --quiet imperia-proxy-tls; then
        install_event proxy
        log "3proxy запущен через TLS на 8888/tcp"
    else
        journal_report warning proxy proxy_down "$?"
        err "3proxy не запустился. journalctl -u 3proxy"
        err "Проверьте службу 3proxy локально."
    fi
fi

# ═════════════════════════════════════════════════════════════════════════════
# ШАГ 7: fail2ban + наши nginx-фильтры
# ═════════════════════════════════════════════════════════════════════════════
if [ "$INSTALL_FAIL2BAN" = "1" ]; then
    JOURNAL_PHASE=fail2ban
    step "Установка fail2ban + nginx-фильтров"
    apt-get install -y -qq fail2ban

    cp -v "$REPO_ROOT/security/fail2ban-jail.local"      /etc/fail2ban/jail.local
    cp -v "$REPO_ROOT/security/nginx-badbots.conf"       /etc/fail2ban/filter.d/nginx-badbots.conf
    cp -v "$REPO_ROOT/security/nginx-tlsjunk.conf"       /etc/fail2ban/filter.d/nginx-tlsjunk.conf
    cp -v "$REPO_ROOT/security/nginx-authabuse.conf"     /etc/fail2ban/filter.d/nginx-authabuse.conf

    sed -i -E "s/^port[[:space:]]*=[[:space:]]*ssh$/port = $(enroll_sshd_port)/" /etc/fail2ban/jail.local
    systemctl enable fail2ban
    systemctl restart fail2ban
    sleep 2
    fail2ban-client status 2>/dev/null || warn fail2ban_status "fail2ban-client недоступен, проверь руками"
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
    [ -f "$NGINX_SITE" ] || { warn nginx_check "Конфиг nginx $NGINX_SITE не найден — пропускаю"; return 1; }

    local path port backup tmp
    path=$(xui_settings_db "SELECT value FROM settings WHERE key='webBasePath';") || return 1
    port=$(xui_settings_db "SELECT value FROM settings WHERE key='webPort';") || return 1
    path="/${path#/}"; path="${path%/}/"
    xui_wait_tls "$port" || { err "Панель не отвечает по HTTPS"; return 1; }
    backup=$(mktemp /etc/nginx/sites-available/appaz.bak.XXXXXXXX) || return 1
    cp -a "$NGINX_SITE" "$backup" || return 1
    tmp=$(mktemp /etc/nginx/sites-available/appaz.new.XXXXXXXX) || return 1
    if ! xui_render_site "$NGINX_SITE" "$tmp" "$path" "$port" "$DOMAIN"; then
        rm -f "$tmp"; err "В конфигурации не найден единственный маркер панели на 443"; return 1
    fi
    if ! grep -q "grpc_buffer_size" "$tmp"; then
        sed -i '/grpc_pass grpc:\/\/127.0.0.1:2053;/a\        grpc_buffer_size 0;' "$tmp" || return 1
    fi
    chmod --reference="$NGINX_SITE" "$tmp" && mv "$tmp" "$NGINX_SITE" || return 1
    if ! nginx -t || ! systemctl reload nginx; then
        cp -a "$backup" "$NGINX_SITE"; nginx -t && systemctl reload nginx
        return 1
    fi
    sleep 1
    if ! xui_check_api "$path"; then
        cp -a "$backup" "$NGINX_SITE"; nginx -t && systemctl reload nginx
        err "API через 443 не вернул success. Сохранена прямая панель."
        return 1
    fi
    # Bind locally only once the authenticated HTTPS route works. Host forwarded
    # by nginx matches webDomain even if the master connects by IP.
    xui_set webListen 127.0.0.1 webDomain "$DOMAIN" || exit 1
    systemctl restart x-ui && xui_wait_tls "$port" && xui_check_api "$path" ||
        { JOURNAL_FAILURE=panel_tls; err "Ошибка проверки 3x-ui после изоляции. Регистрация остановлена."; exit 1; }
    log "3x-ui доступна через HTTPS на 443, API проверен."
}

# NAT + UFW для Hysteria2 Port Hopping (udp 20000-30000 → 443).
setup_port_hopping() {
    local BR=/etc/ufw/before.rules
    [ -f "$BR" ] || { warn hopping "$BR не найден — пропускаю port hopping"; return 1; }

    ufw allow 20000:30000/udp comment 'Hysteria2 port hopping' >/dev/null 2>&1 || true
    log "ufw: открыт диапазон 20000:30000/udp"

    if grep -q "dport 20000:30000" "$BR"; then
        log "NAT-правило port hopping уже есть в $BR — пропускаю вставку"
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
        warn hopping "ufw reload не прошёл — проверь /etc/ufw/before.rules вручную"
        return 1
    fi
    return 0
}

# ── Интерактивные вопросы (пропускаются в --auto и без терминала) ────────────
if [ "$AUTO" != "1" ]; then
    JOURNAL_PHASE=panel
    step "Оптимизация безопасности и маршрутизации (опционально)"

    # 8.1 Изоляция панели — только если ставились и nginx, и 3x-ui.
    if [ "$INSTALL_XUI" = "1" ] && [ "$INSTALL_NGINX" = "1" ] && [ -d /usr/local/x-ui ]; then
        read -p "Спрятать панель 3x-ui за nginx (изолировать на 127.0.0.1)? [y/N] " ANS_ISO || ANS_ISO=""
        if [[ "${ANS_ISO:-N}" =~ ^[Yy] ]]; then
            # PANEL_ISOLATED=1 → enroll ниже пошлёт в карточку порт 443 (панель теперь
            # доступна ТОЛЬКО через nginx:443 + base_path; raw webPort слушает 127.0.0.1).
            if isolate_panel_behind_nginx; then PANEL_ISOLATED=1; else warn panel_tls "Изоляция панели не завершилась — проверь вручную"; fi
        else
            log "Изоляция панели пропущена (панель осталась как есть)"
        fi
    fi

    # 8.2 NAT + Port Hopping — только если ставился ufw и это НЕ мост
    # (мосту Hysteria/хоппинг не нужен — только 80/443).
    if [ "$INSTALL_UFW" = "1" ] && [ "$ROLE" != "bridge" ]; then
        if managed; then
            ANS_HOP=n
            if preset .hopping >/dev/null; then ANS_HOP=y; fi
        else
        read -p "Настроить UFW + Port Hopping (20000-30000/udp → Hysteria2 443)? [y/N] " ANS_HOP || ANS_HOP=""
        fi
        if [[ "${ANS_HOP:-N}" =~ ^[Yy] ]]; then
            setup_port_hopping || warn hopping "Настройка port hopping не завершилась — проверь вручную"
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
    JOURNAL_PHASE=agent
    step "Backend SSH-доступ (forced-command node-agent.sh)"
    if AGENT_PATH="$REPO_ROOT/deploy/node-agent.sh" \
         bash "$REPO_ROOT/deploy/install-backend-key.sh" "$BACKEND_NODE_PUBKEY"; then
        log "backend-ключ установлен — бэкенд сможет подключиться к ноде по SSH"
    else
        warn agent_key "install-backend-key.sh не отработал — поставь ключ вручную (docs/11)"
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

  Клиентский профиль (VLESS xHTTP), address/SNI/Host = <CDN-домен, напр. cdn.example.invalid>:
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

# ── Шаблоны подключений: предложить создать инбаунды из шаблонов мастера ────
# Только ROLE=exit с панелью и master-путь (известны NOTIFY_RELAY_*/TEMPLATES_* →
# есть деплой-токен). apply-templates.sh тянет ВКЛючённые шаблоны с мастера и создаёт
# инбаунды через 3x-ui API (идемпотентно по маркеру @tpl/порту), ПЕРЕД именем ставит
# ФЛАГ (FLAG_EMOJI/FLAG_CODE из env выше). git-путь без токена — блок пропускается.
if [ "$INSTALL_XUI" = "1" ] && [ "$ROLE" != "bridge" ] \
   && [ -n "${NOTIFY_RELAY_URL:-}${TEMPLATES_URL:-}" ] \
   && [ -f "$SCRIPT_DIR/apply-templates.sh" ]; then
    if [[ "$AUTO" != 1 ]]; then
        rc=0
        JOURNAL_PHASE=templates
        CHOOSE_TEMPLATES=1 NODE_DOMAIN="$DOMAIN" bash "$SCRIPT_DIR/apply-templates.sh" || rc=$?
        if managed && [[ -s "$INSTALL_STATE/tpl-events" ]]; then
            while read -r reason tid http; do
                case "$reason" in
                    empty) journal_report info templates empty ;;
                    tpl_invalid|tpl_exists|tpl_port|tpl_api|tpl_restart|tpl_list|nginx_check)
                        journal_report warning templates "$reason" "" "" "$tid" "$http" ;;
                esac
            done <"$INSTALL_STATE/tpl-events"
        fi
        case "$rc" in
            0) [[ -s "${INSTALL_STATE:-}/tpl-events" ]] || install_event templates ;;
            20) journal_report warning templates tpl_skip 20; log "Подключения можно создать позже из админки." ;;
            *) journal_report warning templates tpl_failed "$rc"; echo "[!] Не удалось применить шаблоны" ;;
        esac
    fi
fi

# ── Саморегистрация EXIT-ноды на мастере (enroll-exit) ──────────────────────
# ROLE=exit с панелью и master-путь. Создать НОВУЮ карточку или ИЗМЕНИТЬ существующую
# (по id) панель-кредами этой ноды. Если у карточки есть бек — мастер перезаведёт туннель.
# Гейт на мастере — NODE_ENROLL_ENABLED (деф. off → 404; тогда просто предупредим).
if [ "$INSTALL_XUI" = "1" ] && [ "$ROLE" != "bridge" ] \
   && command -v enroll_available >/dev/null 2>&1 && enroll_available; then
    JOURNAL_PHASE=enroll
    if ask_yn "Добавить/обновить карточку этой ноды на мастере?" N; then
        _mode=new; _cid=""
        if ask_yn "Изменить СУЩЕСТВУЮЩУЮ карточку (а не создавать новую)?" N; then
            _mode=edit
            _cid=$(enroll_choose_card) || { JOURNAL_FAILURE=selection; err "Не удалось выбрать карточку. Регистрация остановлена."; exit 1; }
        fi
        if managed && [[ -n "${FLAG_ID:-}" ]]; then
            # Re-resolve the menu position after a possible reorder on the master.
            _flag=$(install_call preset <<<'{}' | jq -er --argjson id "$FLAG_ID" --arg code "$FLAG_CODE" \
                '.flags | to_entries[] | select(.value.id==$id and .value.code==$code) | .key+1') ||
                { err "Флаг изменился или сессия истекла. Проверьте карточку."; exit 1; }
        fi
        _eip=$(enroll_public_ip); _esport=$(enroll_sshd_port)
        set +x
        _eppass=$(xui_result_get XUI_PASSWORD 2>/dev/null)
        _epport=$(xui_result_get XUI_PANEL_PORT 2>/dev/null)
        _eppath=$(xui_result_get XUI_WEB_BASE_PATH 2>/dev/null)
        _eptok=$(xui_result_get XUI_API_TOKEN 2>/dev/null)
        _eplogin=$(xui_result_get XUI_USERNAME 2>/dev/null)
        if [[ -z "$_eplogin" || -z "$_eppass" ]]; then
            warn panel_login "Доступ к веб-панели не найден в install-result.env. Регистрирую только API."
            _eppass=""
        fi
        # Панель за nginx (изолирована) → raw webPort слушает 127.0.0.1, снаружи мёртв;
        # мастер ходит через nginx:443 + base_path → в карточку шлём порт 443.
        [ "${PANEL_ISOLATED:-0}" = "1" ] && { _epport=443; log "Панель за nginx → порт карточки 443."; }
        # Техническое имя карточки — заданное в init-server (SIHA_SERVER_NAME), иначе hostname.
        # client_host=$DOMAIN (домен для клиентов). extra_ips=все IP ноды (мастер отфильтрует
        # публичные и заменит ими доп-IP карточки). Клиентское имя (флаг) — _flag (номер).
        _epl=$(enroll_exit_payload "$NOTIFY_RELAY_TOKEN" "$_mode" "$_cid" "${SIHA_SERVER_NAME:-$(hostname)}" \
               "$_eip" "$_epport" "$_eppath" "$_eplogin" "$_eptok" "$_esport" "$_flag" \
               "${DOMAIN:-}" "$(hostname -I 2>/dev/null)" "$_eppass")
        unset _eppass _eptok
        # enroll — BEST-EFFORT: curl -f отдаёт 22 на 404 (NODE_ENROLL_ENABLED off) /
        # 403 (пароль токена без тикета); под set -e это РОНЯЛО весь deploy.sh на шаге
        # регистрации (боевой exit 22). Глушим → просто предупреждаем ниже.
        _eresp=$(enroll_post enroll-exit "$_epl") || _eresp=""
        unset _epl
        if enroll_ok "$_eresp"; then
            install_event enroll
            if jq -e '.egress != null' >/dev/null 2>&1 <<<"$_eresp"; then
                journal_egress "$(jq -r '.egress | if .skipped then "skipped:" elif .dry_run then "dry" elif .ok then "live"
                    elif .gw.ok == false then "fail:бек: " + (.gw.msg // "")
                    elif .via.ok == false then "fail:exit: " + (.via.msg // "")
                    else "fail:" + (.error // "") end' <<<"$_eresp")"
            fi
            log "✓ Карточка на мастере обновлена ($_mode): $_eresp"
            log "  Дозаполни в Админке пулы/тариф и включи ноду (новая создаётся выключенной)."
        else
            warn enroll_failed "Не удалось зарегистрировать ноду автоматически: ${_eresp:-нет ответа}."
            log "  disabled → включи NODE_ENROLL_ENABLED (+рестарт sihaweb); token_locked →"
            log "  у токена пароль, подними ноду через bootstrap со вводом пароля; card_not_found →"
            log "  нет карточки с таким id. Либо заведи карточку вручную в Админке."
        fi
    fi
fi

install_finish
tg_notify "Установка завершена"
log "Готово за ${ELAPSED_MIN}m ${ELAPSED_SEC}s. Удачи."
