#!/bin/bash
# Session data lives only in a private tmpfs directory, including across exec.
managed() { [[ -n "${INSTALL_STATE:-}" && -s "$INSTALL_STATE/preset" ]]; }
preset() { jq -er "$1" "$INSTALL_STATE/preset"; }
install_call() {
    local action=$1 url reply
    url="${NOTIFY_RELAY_URL%/api/node-notify}/api/node/install/$action"
    [[ "$url" == https://* ]] || return 1
    reply=$(jq -sc '.[0]+.[1]' "$INSTALL_STATE/auth" - |
        curl -q -4 --noproxy '*' -sS --max-time 100 -H 'Content-Type: application/json' \
        --data-binary @- "$url") || return 1
    if ! jq -e 'type=="object" and (has("error")|not)' >/dev/null <<<"$reply"; then
        jq -r '.error // "Ошибка API мастера"' <<<"$reply" >&2 2>/dev/null || true
        return 1
    fi
    printf '%s' "$reply"
}
install_event() {
    managed || return 0
    local reply journal=false
    if [[ -z "${INSTALL_ROLE:-}" ]]; then
        if preset .telegram >/dev/null; then printf '%s\n' "$1" >>"$INSTALL_STATE/pending"; fi
        journal=true
    elif [[ "${DIRECT_READY:-0}" == 1 || "${DIRECT_OFF:-0}" == 1 ]] || ! preset .telegram >/dev/null; then
        journal=true
    fi
    reply=$(printf '{"event":"%s","role":"%s","journal_only":%s}' "$1" "${INSTALL_ROLE:-}" "$journal" |
        install_call event) || { echo "Не удалось записать этап на мастере. Установка продолжается." >&2; reply='{}'; }
    if [[ "${DIRECT_READY:-0}" == 1 ]]; then
        direct_event "$1" || echo "Нода не смогла отправить уведомление. Установка продолжается." >&2
        return 0
    fi
    [[ "$journal" == false ]] || return 0
    if jq -e '.fallback == true' >/dev/null <<<"$reply"; then
        echo "Telegram недоступен с мастера. Повторяю отправку с ноды." >&2
        if direct_credentials; then
            DIRECT_READY=1
            direct_event "$1" || echo "Telegram недоступен и с ноды. Установка продолжается." >&2
        else
            DIRECT_OFF=1
            echo "Профиль логирования недоступен. Установка продолжается." >&2
        fi
        return 0
    fi
    jq -r '.warning // empty' <<<"$reply" >&2
}
install_notifications() {
    managed || return 0
    INSTALL_ROLE="$1"
    preset .telegram >/dev/null || return 0
    if [[ "$1" == exit ]] && preset .telegram_direct >/dev/null; then
        if direct_credentials; then
            DIRECT_READY=1
        else
            echo "Не удалось получить профиль Telegram. Установка продолжится без уведомлений." >&2
            DIRECT_OFF=1
        fi
    fi
    if [[ -f "$INSTALL_STATE/pending" ]]; then
        local event
        while read -r event; do install_event "$event"; done <"$INSTALL_STATE/pending"
        rm -f "$INSTALL_STATE/pending"
    fi
}
install_start() {
    local code session grant=""
    unset INSTALL_STATE INSTALL_ROLE DIRECT_READY DIRECT_OFF DIRECT_BOT DIRECT_CHAT
    if [[ -n "${IMPERIA_AUTH_FILE:-}" ]]; then
        [[ "$IMPERIA_AUTH_FILE" =~ ^/run/imperia-auth\.[[:alnum:]]{8}\.ctx$ && -f "$IMPERIA_AUTH_FILE" && ! -L "$IMPERIA_AUTH_FILE" ]] || exit 1
        NOTIFY_RELAY_URL=$(jq -er .url "$IMPERIA_AUTH_FILE") || exit 1
        NOTIFY_RELAY_TOKEN=$(jq -er .token "$IMPERIA_AUTH_FILE") || exit 1
        NODE_TOKEN_TICKET=$(jq -r .ticket "$IMPERIA_AUTH_FILE") || exit 1
        grant=$(jq -r .grant "$IMPERIA_AUTH_FILE") || exit 1
        rm -f "$IMPERIA_AUTH_FILE"
        unset IMPERIA_AUTH_FILE
        export NOTIFY_RELAY_URL NOTIFY_RELAY_TOKEN NODE_TOKEN_TICKET
    fi
    [[ -n "${NOTIFY_RELAY_TOKEN:-}" ]] || return 0
    if [[ -n "$grant" ]]; then
        log "Вход по паролю токена. Открываю сессию установки."
    else
        [[ -t 0 ]] || return 0
        IFS= read -r -p "Пароль не задан. Код установки из «Токены нод» (20 символов, Enter — вручную): " code
        [[ -n "$code" ]] || return 0
        [[ "$code" =~ ^[0-9a-f]{20}$ ]] || { err "Проверьте длину кода и пробелы по краям."; exit 1; }
    fi
    INSTALL_STATE=$(mktemp -d /run/imperia-install.XXXXXXXX) || exit 1
    export INSTALL_STATE
    trap install_cleanup EXIT
    printf '%s\n%s\n%s\n' "$NOTIFY_RELAY_TOKEN" "${code:-}" "$grant" | jq -Rn '{token:input,code:input,grant:input}' >"$INSTALL_STATE/auth"
    unset grant
    unset code
    session=$(install_call start <<<'{}' | jq -er '.session|select(length>30)') || exit 1
    printf '%s\n%s\n' "$NOTIFY_RELAY_TOKEN" "$session" | jq -Rn '{token:input,session:input}' >"$INSTALL_STATE/auth"
    unset session
    install_call preset <<<'{}' >"$INSTALL_STATE/preset" || exit 1
    preset .ssh >/dev/null || exit 1
    log "Сессия установки открыта, пресет получен."
    install_event start
}
install_cleanup() {
    if [[ ${INSTALL_STATE:-} =~ ^/run/imperia-install\.[a-zA-Z0-9]{8}$ ]]; then
        rm -f "$INSTALL_STATE"/{preset,auth,key,wrapped,pending,tg-key}
        rmdir "$INSTALL_STATE" || true
    fi
}
install_finish() {
    managed || return 0
    install_event done
    unset DIRECT_BOT DIRECT_CHAT
    install_call finish <<<'{}' >/dev/null || warn "Не удалось закрыть сессию на мастере"
}
select_country() {
    _flag=""; export FLAG_CODE="" FLAG_EMOJI=""
    [[ "$ROLE" != bridge || -n "${INSTALL_STATE:-}" ]] || return 0
    local list
    if managed; then list=$(preset '.flags')
    elif enroll_available; then list=$(enroll_fetch_flags | jq -c .flags) || return 0
    else return 0; fi
    [[ $(jq length <<<"$list") -gt 0 ]] || return 0
    echo "Страна сервера:"
    jq -r '.[] | "\(.label)  \(.code)"' <<<"$list" | nl -w2 -s') '
    read -r -p "Номер страны (Enter — без флага, домен вручную): " _flag || _flag=""
    if [[ -z "$_flag" ]]; then return 0; fi
    [[ "$_flag" =~ ^[1-9][0-9]{0,4}$ && $_flag -le $(jq length <<<"$list") ]] || { err "Неверный номер"; exit 1; }
    FLAG_ID=$(jq -r ".[$((_flag-1))].id" <<<"$list")
    FLAG_CODE=$(jq -r ".[$((_flag-1))].code" <<<"$list")
    FLAG_EMOJI=$(jq -r ".[$((_flag-1))].emoji" <<<"$list")
}
select_zone() {
    ZONE=""
    managed && [[ "$FLAG_CODE" =~ ^[A-Z]{2}$ ]] && preset .cloudflare >/dev/null || return 0
    local list choice
    ask_yn "Создать домен через Cloudflare (нет — ввести вручную)?" Y || return 0
    list=$(install_call zones <<<'{}' | jq -er '.zones[]') || { err "Нет доступных зон Cloudflare"; exit 1; }
    printf '%s\n' "$list" | nl -w2 -s') '
    read -r -p "Номер зоны Cloudflare (Enter — домен вручную): " choice
    [[ -n "$choice" ]] || return 0
    [[ "$choice" =~ ^[1-9][0-9]{0,3}$ ]] || exit 1
    ZONE=$(sed -n "${choice}p" <<<"$list")
    [[ -n "$ZONE" ]] || exit 1
}
install_dns() {
    local ip result
    ip=$(preset .ip)
    ip -o -4 addr show scope global | awk '{split($4,a,"/");print a[1]}' | grep -Fx "$ip" >/dev/null ||
        { err "Исходящий IP не совпадает с адресом интерфейса. Проверьте NAT и домен вручную."; exit 1; }
    until result=$(jq -nc --arg ip "$ip" --arg zone "$ZONE" --arg country "$FLAG_CODE" --argjson flag "$FLAG_ID" \
        '{ip:$ip,zone:$zone,country:$country,flag:$flag}' | install_call dns); do
        ask_yn "Повторить запрос того же имени на мастере?" Y || exit 1
    done
    DOMAIN=$(jq -er .domain <<<"$result")
    log "DNS · $DOMAIN → $ip"
    install_event dns
}
install_rules() {
    local action spec part ip rule
    local -a rules
    mapfile -t rules < <(jq -r --arg role "$ROLE" '.[$role][]|join(" ")' "$INSTALL_STATE/preset")
    [[ ${#rules[@]} -ge 6 ]] || exit 1
    [[ "$SSH_PORT" =~ ^[0-9]{1,5}$ ]] || exit 1
    for rule in "${rules[@]}"; do
        read -r action spec part <<<"$rule"
        if [[ "$action" != default && "$spec" == */tcp && "$rule" != "${rules[3]}" ]]; then
            local ports=${spec%/tcp}
            if (( SSH_PORT >= ${ports%:*} && SSH_PORT <= ${ports##*:} )); then
                err "Правило конфликтует с фактическим SSH-портом"; exit 1
            fi
        fi
    done
    ufw --force reset >/dev/null
    for rule in "${rules[@]}"; do
        read -r action spec part <<<"$rule"
        if [[ "$action" == default ]]; then ufw default "$spec" "$part"; continue; fi
        if [[ "$ROLE" == bridge && "$INSTALL_XUI" == 0 && "$spec" =~ ^(2083|2096)/tcp$ ]]; then continue; fi
        if [[ "$rule" == "${rules[3]}" ]]; then spec="$SSH_PORT/tcp"; fi
        ufw "$action" "$spec"
    done
    if [[ "$INSTALL_3PROXY" == 1 ]]; then
        for ip in ${PROXY_ALLOWED_IP//,/ }; do ufw allow from "$ip" to any port 8888 proto tcp; done
    fi
    ufw --force enable
    install_event ufw
}
proxy_password() {
    if ! managed; then printf '%s' "$PROXY_PASS"; return; fi
    local key="$INSTALL_STATE/key"
    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$key" 2>/dev/null || return 1
    openssl pkey -in "$key" -pubout | jq -Rs '{key:.}' | install_call proxy |
        jq -er '.wrapped' | base64 -d >"$INSTALL_STATE/wrapped" || return 1
    openssl pkeyutl -decrypt -inkey "$key" -in "$INSTALL_STATE/wrapped" \
        -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 -pkeyopt rsa_mgf1_md:sha256
}
