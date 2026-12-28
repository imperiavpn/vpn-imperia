#!/bin/bash
# Manual-only, in-memory notifications. Managed deployments send event codes instead.
_tg_send() {
    local text="$1" parse_mode="${2:-}"
    [[ -z "${INSTALL_STATE:-}" && -n "${TG_BOT_TOKEN:-}" && -n "${TG_CHAT_ID:-}" ]] || return 0
    [[ "$TG_BOT_TOKEN" =~ ^[0-9]+:[a-zA-Z0-9_-]+$ && "$TG_CHAT_ID" =~ ^-?[0-9]+$ ]] || return 1
    [[ "${NOTIFY_PROXY:-}" =~ ^[a-zA-Z0-9./:@%_+~-]*$ ]] || return 1
    local args=(-q -s -m 15 --config - --data-urlencode "chat_id=$TG_CHAT_ID" --data-urlencode "text=$text")
    [[ -z "$parse_mode" ]] || args+=(--data-urlencode "parse_mode=$parse_mode")
    {
        printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TG_BOT_TOKEN"
        printf 'proxy = "%s"\n' "${NOTIFY_PROXY:-}"
    } | curl "${args[@]}" >/dev/null 2>&1 || true
}

tg_notify() {
    _tg_send "$1"
}

# Сообщение в Markdown
tg_notify_md() {
    _tg_send "$1" "MarkdownV2"
}

# Сообщение об ошибке с заголовком и деталями
tg_notify_error() {
    local title="$1"; local details="${2:-}"
    local msg="❌ ERROR: ${title}"
    [ -n "$details" ] && msg="${msg}

Details:
${details}"
    _tg_send "$msg"
}

# Сообщение об успехе
tg_notify_ok() {
    _tg_send "✅ $1"
}

# Only for direct EXIT or master-confirmed relay failure. Keep the decrypted values in
# non-exported shell variables. The private key is temporary and lives in /run.
direct_credentials() {
    local key="$INSTALL_STATE/tg-key" value
    unset DIRECT_BOT DIRECT_CHAT
    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$key" 2>/dev/null || return 1
    value=$(openssl pkey -in "$key" -pubout |
        jq -Rs --arg role "$INSTALL_ROLE" '{role:$role,key:.}' | install_call telegram |
        jq -er .wrapped | base64 -d |
        openssl pkeyutl -decrypt -inkey "$key" -pkeyopt rsa_padding_mode:oaep \
            -pkeyopt rsa_oaep_md:sha256 -pkeyopt rsa_mgf1_md:sha256 2>/dev/null) || value=""
    rm -f "$key"
    [[ -n "$value" ]] || return 1
    DIRECT_BOT=$(printf '%s' "$value" | jq -er .token) || return 1
    DIRECT_CHAT=$(printf '%s' "$value" | jq -er .chat) || return 1
    [[ "$DIRECT_BOT" =~ ^[0-9]+:[a-zA-Z0-9_-]{25,}$ && "$DIRECT_CHAT" =~ ^-?[0-9]+$ ]]
}

direct_event() {
    [[ "${DIRECT_OFF:-}" != 1 ]] || return 0
    local label ip
    case "$1" in
        start) label="Начата установка" ;;
        ssh) label="SSH настроен" ;;
        dns) label="DNS создан" ;;
        ufw) label="UFW настроен" ;;
        ssl) label="Сертификат выпущен" ;;
        nginx) label="nginx запущен" ;;
        panel) label="Панель установлена" ;;
        proxy) label="3proxy запущен" ;;
        templates) label="Шаблоны применены" ;;
        enroll) label="Нода зарегистрирована" ;;
        done) label="Установка завершена" ;;
        error) label="Ошибка установки" ;;
        *) return 1 ;;
    esac
    ip=$(preset .ip) || return 1
    [[ "$ip" =~ ^[0-9.]+$ ]] || return 1
    {
        printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$DIRECT_BOT"
        printf 'data-urlencode = "chat_id=%s"\n' "$DIRECT_CHAT"
        printf 'data-urlencode = "text=VPN Imperia · %s · %s · %s"\n' "$INSTALL_ROLE" "$ip" "$label"
    } | curl -q --noproxy '*' --proto '=https' -fs --max-time 8 --config - 2>/dev/null |
        jq -e '.ok == true' >/dev/null 2>&1
}
