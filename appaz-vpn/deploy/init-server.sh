#!/bin/bash
# ============================================================================
# init-server.sh — интерактивная НАЧАЛЬНАЯ настройка сервера ПЕРЕД deploy.sh.
#
# Запускается из bootstrap ВНУТРИ tmux (сессия appaz-deploy), чтобы пережить
# обрыв SSH при смене порта/отключении пароля. Все вопросы на русском, ответы
# латиницей (y/n). На "n" (или если начальная настройка не нужна) сразу
# передаёт управление deploy.sh — обычная установка не ломается.
#
# Шаги (каждый — отдельный вопрос):
#   1. Имя сервера → цветной bash-промпт.
#   2. nano (+UTF-8 локали для кириллицы), если не установлен.
#   3. apt update && apt upgrade (неинтерактивно).
#   4. Смена порта SSH + отключение входа по паролю (preset или вручную),
#      с проверкой наличия ключа (иначе НЕ отключает пароль) и sshd -t.
# ============================================================================
set -uo pipefail   # без -e: интерактив, ошибки обрабатываем сами

# UTF-8 для корректного отображения кириллицы в вопросах (C.UTF-8 встроена).
# Экспортируется → deploy.sh наследует.
case "${LANG:-}" in *[Uu][Tt][Ff]*) : ;; *) export LANG=C.UTF-8 LC_ALL=C.UTF-8 ;; esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY="$SCRIPT_DIR/deploy.sh"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log()  { echo -e "${GREEN}[+]${NC} $*"; }
warn() {
    local status=$? reason=$1
    shift
    echo -e "${YELLOW}[!]${NC} $*"
    [[ "$status" != 0 ]] || status=""
    journal_report warning "${JOURNAL_PHASE:-init}" "$reason" "$status" "${BASH_LINENO[0]}"
}
err()  { echo -e "${RED}[✗]${NC} $*" >&2; }
step() { echo -e "\n${BLUE}═══ $* ═══${NC}\n"; }

# ask_yn "вопрос" [Y|N] → 0/1. Ответы: y/n (Enter = дефолт).
ask_yn() {
    local q="$1" d="${2:-Y}" a
    if [ "$d" = "Y" ]; then printf '%s [Y/n] ' "$q"; else printf '%s [y/N] ' "$q"; fi
    read -r a || a=""
    a="${a:-$d}"
    [[ "$a" =~ ^[Yy] ]]
}

is_ipv4_simple() { [[ "${1:-}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; }

hand_off() {
    log "Перехожу к основной установке (deploy.sh)…"
    exec bash "$DEPLOY" "$@"
}

# (Фронт удалён — фича не доработана. Был run_front() → setup-front.sh.)

# Бек (egress-шлюз): полной ноды (deploy.sh) не нужно — интернет-трафик клиентов exit-ноды
# выходит через него (IPIP+SNAT), а сам IPIP/NAT мастер поднимет по SSH (глагол egress-gw при
# «Привязать бек»). Здесь только ставим backend-ключ (deploy.sh его обычно ставит, но мы его
# пропускаем) — без ключа мастер не достучится до бека.
# БЕК: закрыть лишние порты (ufw deny incoming + allow SSH). Полный lockdown (allow от exit
# по IPIP proto4) добавит setup-egress.sh ROLE=gw, когда exit настроит бек («Привязать бек»).
bek_firewall_lockdown() {
    command -v ufw >/dev/null 2>&1 || apt-get install -y ufw >/dev/null 2>&1 || true
    command -v ufw >/dev/null 2>&1 || { warn partial "ufw недоступен — лишние порты не закрыл (сделай вручную)."; return 0; }
    local p="${PORT:-${SSH_PORT:-22}}"
    ufw allow "${p}/tcp" >/dev/null 2>&1 || journal_report warning ufw partial "$?"          # SSH ПЕРВЫМ (анти-локаут)
    ufw default deny incoming >/dev/null 2>&1 || journal_report warning ufw partial "$?"
    ufw default allow outgoing >/dev/null 2>&1 || journal_report warning ufw partial "$?"
    yes | ufw enable >/dev/null 2>&1 || ufw --force enable >/dev/null 2>&1 || journal_report warning ufw partial "$?"
    log "✓ ufw: вход закрыт (allow только SSH :$p). Egress-правило от exit добавит «Привязать бек»."
}

# БЕК: поставить egress-ПУБЛИЧНЫЙ ключ в authorized_keys (forced-command → node-agent), чтобы
# EXIT мог настраивать бек (мастер напрямую не ходит — IP бека заблокирован). Строку тянем С
# МАСТЕРА (GET /api/node/egress-pubkey, деплой-токен) — БЕЗ ручной вставки. Путь агента —
# реальный на этой ноде ($SCRIPT_DIR). Нет мастера/токена → фолбэк: подсказать кнопку в админке.
install_egress_pubkey() {
    local ak=/root/.ssh/authorized_keys url line
    command -v curl >/dev/null 2>&1 && command -v jq >/dev/null 2>&1 \
        || { warn key "нет curl/jq — egress-ключ авто не поставить (Админка → «Egress: ключ для бека»)."; return 1; }
    { [ -n "${NOTIFY_RELAY_URL:-}" ] && [ -n "${NOTIFY_RELAY_TOKEN:-}" ]; } \
        || { warn key "бек поднят не через мастер — egress-ключ поставь из Админки → «Egress: ключ для бека» в $ak."; return 1; }
    url="${NOTIFY_RELAY_URL%/api/node-notify}/api/node/egress-pubkey"
    line=$(curl -fsSL "$url?token=$NOTIFY_RELAY_TOKEN" 2>/dev/null | jq -r '.bek_line // empty' 2>/dev/null)
    [ -n "$line" ] || { warn key "egress-ключ не получен ($url) — включён ли NODE_ENROLL_ENABLED? Иначе Админка → «Egress: ключ для бека»."; return 1; }
    line="${line//\/opt\/vpn-billing\/appaz-vpn\/deploy\/node-agent.sh/$SCRIPT_DIR/node-agent.sh}"
    mkdir -p /root/.ssh; chmod 700 /root/.ssh; touch "$ak"; chmod 600 "$ak"
    if grep -qF "$line" "$ak"; then log "✓ egress-ключ уже стоит в $ak."
    else printf '%s\n' "$line" >> "$ak"; log "✓ egress-ключ установлен в $ak (exit настраивает бек, мастер напрямую не ходит)."; fi
}

# БЕК: минимальные зависимости (curl+jq). deploy.sh их ставит, но у бека его пропускаем —
# а они нужны СРАЗУ: curl тянет egress-ключ с мастера, jq собирает enroll-JSON И нужен
# САМОМУ node-agent.sh на беке (глагол egress-gw парсит b64-json через jq). Без них бек
# не прикрепится и egress не поднимется (боевой кейс ноя-2026: «jq: command not found»).
bek_ensure_deps() {
    command -v curl >/dev/null 2>&1 && command -v jq >/dev/null 2>&1 && return 0
    step "Бек: ставлю зависимости (curl, jq)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq </dev/null >/dev/null 2>&1 || true
    apt-get install -y -qq curl jq </dev/null >/dev/null 2>&1 || true
    if command -v curl >/dev/null 2>&1 && command -v jq >/dev/null 2>&1; then
        log "✓ curl+jq установлены."
    else
        warn deps "curl/jq не установились (проверь сеть/apt) — egress-ключ, привязка и egress-gw их требуют."
    fi
}

run_back() {
    local IBK="$SCRIPT_DIR/install-backend-key.sh" rc=0
    JOURNAL_PHASE=bek
    step "Бек (egress-шлюз): egress-ключ + закрытие портов + агент (deploy.sh пропускаю)"
    # 0) Зависимости (curl+jq) — ДО всего: без них нет ни ключа, ни enroll-JSON, ни egress-gw.
    bek_ensure_deps
    # 1) Закрыть лишние порты (allow только SSH).
    JOURNAL_PHASE=ufw
    bek_firewall_lockdown
    JOURNAL_PHASE=bek
    # 2) egress-ПУБЛИЧНЫЙ ключ (АВТО с мастера) — exit рулит беком; без ручной вставки.
    install_egress_pubkey || { rc=1; JOURNAL_FAILURE=key; }
    # 3) backend-ключ (ЛЕГАСИ путь мастер→бек, если EGRESS_VIA_EXIT_ENABLED выключен) — опционально.
    if [ -n "${BACKEND_NODE_PUBKEY:-}" ] && [ -f "$IBK" ]; then
        AGENT_PATH="$SCRIPT_DIR/node-agent.sh" bash "$IBK" "$BACKEND_NODE_PUBKEY" \
            && log "✓ backend-ключ тоже установлен (легаси прямой путь мастер→бек)." \
            || warn agent_key "backend-ключ не поставился (не критично при egress-via-exit)."
    fi
    log "✓ Бек готов (агент + egress-ключ + ufw). deploy.sh НЕ нужен — пропускаю."
    JOURNAL_PHASE=egress
    # Саморегистрация: прикрепить бек к карточке exit на мастере по её id (enroll-bek).
    # shellcheck source=/dev/null
    [ -f "$SCRIPT_DIR/lib/enroll.sh" ] && . "$SCRIPT_DIR/lib/enroll.sh"
    if command -v enroll_available >/dev/null 2>&1 && enroll_available; then
        if ask_yn "Прикрепить этот бек к карточке EXIT-ноды на мастере сейчас?" N; then
            local _cid
            _cid=$(enroll_choose_card bek) || { err "EXIT не выбран. Привязка отменена."; JOURNAL_FAILURE=selection; return 1; }
            local _bip _bport _pl _resp _egst
            _bip=$(enroll_public_ip); _bport=$(enroll_sshd_port)
            _pl=$(enroll_bek_payload "$NOTIFY_RELAY_TOKEN" "$_cid" "$_bip" "$_bport" "${SIHA_SERVER_NAME:-$(hostname)}")
            _resp=$(enroll_post enroll-bek "$_pl")
            if enroll_ok "$_resp"; then
                log "✓ Бек прикреплён к карточке #$_cid (бек=$_bip:$_bport)."
                # Разобрать результат egress из ответа мастера: живьём / dry-run / пропущен / ошибка.
                # fail: показываем именно УПАВШУЮ сторону (exit/бек), а не success-текст
                # другой стороны — иначе «бек настроен…» маскировало реальную ошибку egress-via.
                _egst=$(printf '%s' "$_resp" | jq -r '
                    (.egress // {}) as $e
                    | if   ($e.skipped // false) then "skipped:" + ($e.error // "NODE_SSH_ENABLED=false")
                      elif ($e.dry_run // false) then "dry"
                      elif ($e.ok      // false) then "live"
                      else "fail:" + (
                             if   ($e.gw.ok  == false) then "бек: "  + ($e.gw.msg  // "?")
                             elif ($e.via.ok == false) then "exit: " + ($e.via.msg // "?")
                             else ($e.error // $e.gw.msg // $e.via.msg // "см. логи мастера") end
                           ) end' 2>/dev/null)
                journal_report info egress attached
                journal_egress "$_egst"
                case "$_egst" in
                    live) log "✓ egress ПОДНЯТ ВЖИВУЮ — клиентский трафик exit выходит через бек." ;;
                    dry)  echo "[!]   egress в DRY-RUN: флаг EGRESS_BACK_ENABLED выключен → туннель НЕ поднят."
                          log "  Включи в business_settings: EGRESS_BACK_ENABLED=true (+ EGRESS_VIA_EXIT_ENABLED=true), затем «Привязать бек (живьём)» ИЛИ перезапусти этот bootstrap — поднимется авто." ;;
                    skipped:*) echo "[!]   egress ПРОПУЩЕН: ${_egst#skipped:}. Включи NODE_SSH_ENABLED (Админка → Файлы → business_settings.json, hot), затем перепривяжи." ;;
                    fail:*)    echo "[!]   egress НЕ поднялся: ${_egst#fail:}. Проверь EGRESS_VIA_EXIT_ENABLED и доступность exit по SSH с мастера." ;;
                    *)         log "  egress: статус в карточке EXIT-ноды (Админка)." ;;
                esac
            else
                warn attach "Не удалось прикрепить бек автоматически: ${_resp:-нет ответа}."
                log "  Привяжи вручную: Админка → карточка EXIT-ноды → ⋮ → «Бек»: host=$_bip, SSH-порт=$_bport."
            fi
        fi
    else
        log "  Привязка бека — в Админке: карточка EXIT-ноды → ⋮ → «Бек» (host=IP бека, SSH-порт)."
    fi
    install_notifications bek
    if [[ "$rc" == 0 ]]; then install_finish; else JOURNAL_PHASE=bek; fi
    exit "$rc"
}

[ "$EUID" -eq 0 ] || { err "Запусти от root"; exit 1; }
[ -f "$DEPLOY" ]  || { err "Не найден $DEPLOY рядом — запусти через bootstrap"; exit 1; }

. "$SCRIPT_DIR/lib/presets.sh"
. "$SCRIPT_DIR/lib/notify.sh"
install_start
JOURNAL_PHASE=init
step "Начальная настройка сервера"
if ! ask_yn "Произвести начальную настройку сервера (имя, обновления, SSH)?" N; then
    log "Начальную настройку пропускаю."
    hand_off "$@"
fi

# ── 0. Durable UTF-8 локали (кириллица в системе и новых сессиях) ────────────
# На отображение в ТЕКУЩЕМ tmux влияет флаг -u клиента (см. bootstrap); здесь —
# полноценные системные локали, как в ручной рутине.
if ! locale -a 2>/dev/null | grep -qiE 'ru_RU\.utf-?8'; then
    step "UTF-8 локали (en_US, ru_RU)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get install -y -qq locales </dev/null || true
    locale-gen en_US.UTF-8 ru_RU.UTF-8 >/dev/null 2>&1 || true
    update-locale LANG=en_US.UTF-8 >/dev/null 2>&1 || true
    log "Локали en_US.UTF-8 / ru_RU.UTF-8 готовы, системный LANG=en_US.UTF-8 (для новых сессий)."
fi

# ── 1. Имя сервера + цветной промпт ─────────────────────────────────────────
write_prompt() {   # $1=файл $2=имя-сервера
    # Внимание: ${srv} подставляется, а \033 \u \w \[ \] остаются литералами
    # (heredoc без кавычек сохраняет обратные слэши перед не-спецсимволами).
    cat > "$1" <<EOF
# Ярко-зелёное приглашение (appaz init-server)
PROMPT_COMMAND='echo -ne "\033]0;$2\007"'
PS1='\[\033[1;92m\]\u@$2:\[\033[1;94m\]\w\[\033[1;92m\]#\[\033[0m\] '
EOF
}

printf 'Название сервера (напр. P2G-Finland-1), пусто = пропустить: '
read -r SRV || SRV=""
if [ -n "${SRV:-}" ]; then
    write_prompt /etc/bash.bashrc "$SRV"
    write_prompt /etc/skel/.bashrc "$SRV"
    for h in /home/*; do
        [ -d "$h" ] || continue
        cp /etc/skel/.bashrc "$h/.bashrc"
        chown "$(basename "$h"):$(basename "$h")" "$h/.bashrc" 2>/dev/null || true
    done
    cp /etc/skel/.bashrc /root/.bashrc
    # Имя сервера → карточка на мастере (enroll шлёт его как техническое имя). Раньше имя
    # жило ТОЛЬКО в PS1 → enroll брал $(hostname) = дефолт VDS (server-tfk9). Теперь:
    #  1) export SIHA_SERVER_NAME=РОВНО как ввёл владелец — deploy.sh/enroll берут его;
    #  2) системный hostname = sanitized (A-Za-z0-9-), чтобы $(hostname) был тоже верным
    #     и durable (на будущий re-enroll без init-server). "P2G-Finland-1" проходит как есть.
    export SIHA_SERVER_NAME="$SRV"
    _hn="$(printf '%s' "$SRV" | tr ' _' '--' | tr -cd 'A-Za-z0-9-' | sed -E 's/^-+//; s/-+$//' | cut -c1-63)"
    if [ -n "$_hn" ]; then
        hostnamectl set-hostname "$_hn" 2>/dev/null && log "hostname = $_hn" \
            || log "hostname сменить не удалось (не критично) — карточка возьмёт SIHA_SERVER_NAME."
    fi
    log "Имя сервера '$SRV' задано (промпт + карточка на мастере)."
else
    log "Имя не задано — промпт/hostname не меняю."
fi

# ── 1b. Тип сервера: БЕК (egress-шлюз) или обычная нода ──────────────────────
# (Фронт удалён.) БЕК — без xray/панели, только агент; IPIP/NAT мастер поднимет сам.
IS_BACK=0
step "Тип сервера: бек (egress) или обычная нода"
echo "  • БЕК — egress-шлюз: интернет-трафик клиентов exit-ноды выходит через него (IPIP+SNAT)."
echo "    Без xray/панели — только агент; IPIP/NAT/ufw-lockdown мастер поднимет сам («Привязать бек»)."
echo "  • Обычная нода — полная установка (deploy.sh: nginx/xray/3x-ui/cert)."
if ask_yn "Это БЕК (egress-шлюз)?" N; then
    IS_BACK=1
    JOURNAL_ROLE=bek
    journal_report info bek role
    log "Режим БЕК → подготовлю агент+ключ после базовой настройки; deploy.sh пропущу."
else
    JOURNAL_ROLE=exit
fi

# ── 2. nano + кириллица ─────────────────────────────────────────────────────
if ! command -v nano >/dev/null 2>&1; then
    if ask_yn "nano не установлен. Установить (с поддержкой кириллицы)?" Y; then
        step "Установка nano + UTF-8 локали"
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq </dev/null || true
        apt-get install -y -qq nano locales </dev/null || true
        locale-gen en_US.UTF-8 ru_RU.UTF-8 >/dev/null 2>&1 || true
        log "nano установлен, UTF-8 локали (en_US, ru_RU) сгенерированы."
    fi
else
    log "nano уже установлен."
fi

# ── 3. Обновление системы ───────────────────────────────────────────────────
if ask_yn "Обновить систему (apt update && apt upgrade)?" Y; then
    JOURNAL_PHASE=packages
    step "Обновление системы (неинтерактивно)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update </dev/null || warn update "apt update завершился с ошибкой"
    apt-get upgrade -y \
        -o Dpkg::Options::="--force-confdef" \
        -o Dpkg::Options::="--force-confold" </dev/null || warn upgrade "apt upgrade завершился с ошибкой"
    log "Система обновлена (конфиги оставлены как есть)."
fi

# ── 4. SSH: порт + отключение пароля ────────────────────────────────────────
restore_ssh_config() {
    local save="$INSTALL_STATE/ssh-backup" f
    [[ -d "$save/etc/ssh" ]] || return 0
    for f in /etc/ssh/sshd_config.d/99-custom.conf /etc/cloud/cloud.cfg.d/99-siha-ssh-pwauth.cfg; do
        [[ -e "$save$f" ]] || rm -f "$f"
    done
    for f in "$save"/etc/ssh/sshd_config "$save"/etc/ssh/sshd_config.d/*.conf "$save"/etc/cloud/cloud.cfg.d/99-siha-ssh-pwauth.cfg; do
        if [[ -f "$f" ]]; then
            cp -a "$f" "${f#"$save"}" || { err "Восстановите конфигурацию из $save"; return 1; }
        fi
    done
    rm -rf -- "$save"
    if [[ "${SSH_RESTART_ATTEMPTED:-0}" == 1 ]]; then
        systemctl restart ssh >/dev/null 2>&1 || systemctl restart sshd >/dev/null 2>&1 ||
            { err "Не удалось перезапустить SSH после восстановления конфига."; return 1; }
    fi
    warn ssh_restore "Возвращены предыдущие настройки SSH."
}

harden_ssh() {
    step "Настройка SSH (порт + отключение входа по паролю)"

    # Общие функции: нейтрализация конкурирующего PasswordAuthentication yes
    # (sshd first-wins, напр. 50-cloud-init.conf) + проверка через sshd -T.
    . "$SCRIPT_DIR/lib/ssh-harden.sh" 2>/dev/null || true

    if managed; then
        # Keep the original configuration until a second login has been confirmed.
        local save="$INSTALL_STATE/ssh-backup"
        mkdir -m700 "$save" || exit 1
        local f
        for f in /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf /etc/cloud/cloud.cfg.d/99-siha-ssh-pwauth.cfg; do
            if [[ -f "$f" ]]; then cp --parents -a "$f" "$save/" || exit 1; fi
        done
        trap 'journal_status=$?; restore_ssh_config; journal_exit "$journal_status" "$LINENO"' EXIT
    fi

    # куда пишем: drop-in читается только если в sshd_config есть Include
    local TARGET=/etc/ssh/sshd_config.d/99-custom.conf
    mkdir -p /etc/ssh/sshd_config.d
    if ! grep -qiE '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/\*\.conf' /etc/ssh/sshd_config; then
        warn ssh_include "В /etc/ssh/sshd_config нет 'Include …/sshd_config.d/*.conf' — добавляю (иначе drop-in не читается)."
        printf '\nInclude /etc/ssh/sshd_config.d/*.conf\n' >> /etc/ssh/sshd_config
    fi

    echo "  Режим настройки SSH:"
    local preset_port=1922 auth=no
    if managed; then
        preset_port=$(preset .ssh)
        if ! preset .keys >/dev/null; then auth=yes; fi
        echo "    1) Пресет мастера (порт $preset_port, вход по паролю: $auth)"
    else
        echo "    1) Предустановка (порт 1922, только ключи)"
    fi
    echo "    2) Вручную (открыть nano и вписать самому)"
    printf 'Выбор [1/2, по умолч. 1]: '
    read -r MODE || MODE=""; MODE="${MODE:-1}"

    local PORT
    if [ "$MODE" = "2" ]; then
        command -v nano >/dev/null 2>&1 || { export DEBIAN_FRONTEND=noninteractive; apt-get install -y -qq nano </dev/null || true; }
        [ -f "$TARGET" ] || cat > "$TARGET" <<'EOF'
Port 1922
PasswordAuthentication no
PermitEmptyPasswords no
PubkeyAuthentication yes
ClientAliveInterval 50
ClientAliveCountMax 10
EOF
        log "Открываю $TARGET в nano. Впиши нужное, сохрани (Ctrl+O, Enter) и выйди (Ctrl+X)."
        nano "$TARGET"
    else
        if managed; then
            PORT=$preset_port
        else
            read -r -p 'Порт SSH [1922]: ' PORT || PORT=""
            PORT="${PORT:-1922}"
        fi
        [[ "$PORT" =~ ^[1-9][0-9]{0,4}$ && $PORT -le 65535 ]] || exit 1
        cat > "$TARGET" <<EOF
Port $PORT
PasswordAuthentication $auth
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PubkeyAuthentication yes
ClientAliveInterval 50
ClientAliveCountMax 10
EOF
        log "Записан $TARGET (порт $PORT, PasswordAuthentication $auth)."
    fi

    PORT="$(grep -Po '^[[:space:]]*Port[[:space:]]+\K[0-9]+' "$TARGET" 2>/dev/null | tail -1 || true)"
    PORT="${PORT:-22}"

    # ── ЗАЩИТА ОТ БЛОКИРОВКИ: нет ключа → не отключаем пароль ──
    local KEYS=/root/.ssh/authorized_keys
    admin_key_exists() {
        grep -E '^(ssh-|ecdsa-|sk-)' "$KEYS" 2>/dev/null | ssh-keygen -lf - >/dev/null 2>&1
    }
    if ! admin_key_exists && grep -qiE '^[[:space:]]*PasswordAuthentication[[:space:]]+no' "$TARGET"; then
        journal_report warning ssh ssh_key
        err "⚠ В $KEYS нет ни одного SSH-ключа, а ты отключаешь вход по паролю = БЛОКИРОВКА доступа!"
        if ask_yn "Вставить публичный ключ сейчас?" Y; then
            mkdir -p /root/.ssh; chmod 700 /root/.ssh
            echo "Вставь ПУБЛИЧНЫЙ ключ одной строкой (ssh-ed25519 AAAA… / ssh-rsa AAAA…), затем Enter:"
            read -r PUBKEY || PUBKEY=""
            if [ -n "$PUBKEY" ]; then echo "$PUBKEY" >> "$KEYS"; chmod 600 "$KEYS"; log "Ключ добавлен в $KEYS."; fi
        fi
    fi
    if ! admin_key_exists && grep -qiE '^[[:space:]]*PasswordAuthentication[[:space:]]+no' "$TARGET"; then
        JOURNAL_FAILURE=ssh_key; err "Не найден ключ администратора. Установка остановлена."
        exit 1
    fi

    # ── Нейтрализуем конкурирующий 'PasswordAuthentication yes' (sshd FIRST-WINS) ──
    # Наш 99-custom.conf с `no` НЕ применится, если файл, прочитанный РАНЬШЕ
    # (напр. 50-cloud-init.conf), ставит `yes`: sshd берёт ПЕРВОЕ значение ключа.
    # Комментим такие `yes` во всех файлах кроме нашего + запрещаем cloud-init
    # вернуть `yes` после ребута. ТОЛЬКО когда реально отключаем (в TARGET остался
    # `no` после проверки ключа) — иначе (нет ключа) оставляем пароль включённым.
    if grep -qiE '^[[:space:]]*PasswordAuthentication[[:space:]]+no' "$TARGET" \
       && command -v ssh_neutralize_pwauth >/dev/null 2>&1; then
        NEUTRAL="$(ssh_neutralize_pwauth "$TARGET" | tr '\n' ' ')"
        [ -n "${NEUTRAL// /}" ] && warn ssh_override "Нейтрализован конкурирующий 'PasswordAuthentication yes' в: $NEUTRAL"
        ssh_cloudinit_pwauth_off
    fi

    # ── валидация до рестарта ──
    # /run/sshd (privilege-separation dir) создаёт юнит ssh при старте; на свежей ноде
    # его может не быть → sshd -t ложно падает «Missing privilege separation directory».
    command -v ssh_ensure_runtime_dir >/dev/null 2>&1 && ssh_ensure_runtime_dir \
        || mkdir -p /run/sshd 2>/dev/null || true
    if ! sshd -t; then
        JOURNAL_FAILURE=ssh_config; err "sshd -t: конфиг невалиден — НЕ перезапускаю ssh, чтобы не потерять доступ:"
        log "Поправь $TARGET и запусти установку заново, либо продолжай без смены SSH."
        return 1
    fi

    if managed && [ "$MODE" != 2 ]; then
        local effective
        effective=$(sshd -T) || exit 1
        grep -qx "port $PORT" <<<"$effective" || exit 1
        if [ "$auth" = no ]; then
            grep -qx "passwordauthentication no" <<<"$effective" && grep -qx "kbdinteractiveauthentication no" <<<"$effective" &&
                grep -qx "pubkeyauthentication yes" <<<"$effective" || { JOURNAL_FAILURE=ssh_config; err "Проверьте sshd -T"; exit 1; }
        fi
        if command -v ufw >/dev/null; then ufw allow "$PORT/tcp" || exit 1; fi
    fi
    # Confirm the real service only. Until confirmation the EXIT trap restores the old config.
    SSH_RESTART_ATTEMPTED=1
    systemctl disable --now ssh.socket >/dev/null 2>&1 || true
    systemctl restart ssh >/dev/null 2>&1 || systemctl restart sshd >/dev/null 2>&1 ||
        { JOURNAL_FAILURE=ssh_restart; err "Не удалось перезапустить SSH."; exit 1; }
    systemctl enable ssh >/dev/null 2>&1 || systemctl enable sshd >/dev/null 2>&1 || true
    ss -H -ltnp "sport = :$PORT" | grep -q '"sshd"' || { JOURNAL_FAILURE=ssh_restart; err "sshd не слушает порт $PORT"; exit 1; }
    log "SSH перезапущен, слушает порт $PORT."

    # deploy.sh прочитает это из env → ufw откроет правильный порт без вопроса
    export SSH_PORT="$PORT"

    # Истина — ЭФФЕКТИВНЫЙ конфиг (sshd -T), а не то, что мы записали в файл
    # (файл может проигрывать first-wins). Если пароль НЕ отключился — кричим.
    EFF_PW=""; command -v ssh_effective_pwauth >/dev/null 2>&1 && EFF_PW="$(ssh_effective_pwauth)"
    log "════════════════════════════════════════════════════════════════"
    if [ "$EFF_PW" = no ]; then
        log " SSH на порту $PORT. Вход по паролю: ОТКЛЮЧЁН (только ключи) — проверено sshd -T."
    elif [[ "$auth" == yes && "$EFF_PW" == yes ]]; then
        log "Вход по паролю разрешён пресетом."
    elif [ -n "$EFF_PW" ]; then
        journal_report warning ssh ssh_password
        err  " ⚠ SSH на порту $PORT, но sshd -T показывает PasswordAuthentication=$EFF_PW — пароль НЕ отключился!"
        err  "   Проверь конкурирующие файлы: grep -rniE 'passwordauthentication' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/"
    else
        journal_report warning ssh ssh_password
        log " SSH на порту $PORT. Вход по паролю: $(grep -qiE 'PasswordAuthentication[[:space:]]+no' "$TARGET" && echo 'в конфиге off' || echo 'оставлен включённым') (sshd -T недоступен для сверки)."
    fi
    log " Прежде чем продолжать — ПРОВЕРЬ доступ из НОВОГО окна:"
    log "     ssh -p $PORT root@<IP этого сервера>"
    log " Если сессия оборвётся — переподключись и вернись сюда:"
    log "     tmux -u attach -t appaz-deploy"
    log "════════════════════════════════════════════════════════════════"
    ask_yn "Вход через SSH на порту $PORT проверен в новом окне?" N ||
        { JOURNAL_FAILURE=ssh_confirm; err "Вход не подтверждён, установка остановлена."; exit 1; }
}

if ask_yn "Настроить SSH (порт и вход по ключам)?" N; then
    JOURNAL_PHASE=ssh
    harden_ssh || exit 1
    if managed; then
        journal_guard
        rm -rf -- "$INSTALL_STATE/ssh-backup"
    fi
    install_event ssh
fi

# Стабилизация сети против «шумных соседей» хостера — для ВСЕХ ролей (идемпотентно, авто-детект
# шлюза+MAC; IPv6 НЕ трогаем). Пин MAC шлюза permanent + neigh-лимиты v4/v6 + persist boot +
# swap-если-нет + ufw-логи off. Без флуда у хостера — просто no-op (всё уже ок).
if [ -f "$SCRIPT_DIR/net-stabilize.sh" ]; then
    JOURNAL_PHASE=network
    step "Стабилизация сети (пин MAC шлюза + neigh-лимиты v4/v6 + swap-если-нет)"
    bash "$SCRIPT_DIR/net-stabilize.sh" | journal_network
    net_status=${PIPESTATUS[0]}
    if (( net_status )); then
        echo "net-stabilize завершился с ошибкой — не критично, продолжаю."
        journal_report warning network stabilize "$net_status"
    else
        journal_report info network stabilized 0
    fi
fi

# БЕК → только агент+ключ (минует deploy.sh). Обычная нода → полная установка (deploy.sh).
if [ "$IS_BACK" = "1" ]; then
    run_back
else
    hand_off "$@"
fi
