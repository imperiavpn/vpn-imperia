#!/bin/bash
# ============================================================================
# enroll.sh — саморегистрация ноды на мастере (общая либа для init-server/deploy.sh).
#
# Нода в конце своего поднятия может САМА зарегистрироваться на мастере:
#   • БЕК   → POST /api/node/enroll-bek  (прикрепить бек к карточке exit по id);
#   • EXIT  → POST /api/node/enroll-exit (создать новую карточку / изменить по id).
# Авторизация — ДЕПЛОЙ-ТОКЕН ноды (NOTIFY_RELAY_TOKEN); адрес мастера — из
# NOTIFY_RELAY_URL (их выставляет bootstrap из BASE_URL). Нет их (git-путь без токена)
# → enroll недоступен (enroll_available → 1).
#
# Чистые (тестируемые) хелперы: enroll_base/_available/_bek_payload/_exit_payload.
# ENV для теста: ENROLL_BASE (переопределить базу), ENROLL_CURL (фейковый curl).
# ============================================================================

# База enroll-эндпоинтов: .../api/node-notify → .../api/node
enroll_base() {
    [ -n "${ENROLL_BASE:-}" ] && { printf '%s' "$ENROLL_BASE"; return 0; }
    [ -n "${NOTIFY_RELAY_URL:-}" ] || return 1
    printf '%s' "${NOTIFY_RELAY_URL%/api/node-notify}/api/node"
}

# Доступна ли саморегистрация (есть база + деплой-токен).
enroll_available() { enroll_base >/dev/null 2>&1 && [ -n "${NOTIFY_RELAY_TOKEN:-}" ]; }

# Публичный IPv4 этого сервера (host/bek_host). Фолбэк — первый из hostname -I.
enroll_public_ip() {
    local ip
    if [ -n "${INSTALL_STATE:-}" ]; then jq -er .ip "$INSTALL_STATE/preset"; return; fi
    ip=$(curl -s4 -m 5 ifconfig.me 2>/dev/null)
    [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    printf '%s' "$ip"
}

# Эффективный порт sshd (мастер по нему SSH-ит на ноду/бек). Фолбэк — $SSH_PORT, затем 22.
enroll_sshd_port() {
    local p
    p=$(sshd -T 2>/dev/null | awk '/^port /{print $2; exit}')
    printf '%s' "${p:-${SSH_PORT:-22}}"
}

# JSON payload для enroll-bek: token card_id bek_host bek_ssh_port bek_name (jq-эскейп).
enroll_bek_payload() {
    jq -nc --arg token "$1" --arg card_id "$2" --arg bek_host "$3" --arg bek_ssh_port "$4" \
        --arg bek_name "$5" \
        '{token:$token,card_id:$card_id,bek_host:$bek_host,bek_ssh_port:$bek_ssh_port,bek_name:$bek_name}'
}

# JSON payload для enroll-exit. flag_choice — НОМЕР выбранного флага (клиентского имени);
# мастер резолвит его в display_name из своего списка. Пусто → имя не трогаем.
# client_host (${12}) — ДОМЕН для клиентов ($DOMAIN) → карточка `client_host`.
# extra_ips (${13}) — сырой `hostname -I` ноды → мастер заменит доп-IP карточки реальными.
enroll_exit_payload() {
    # Do not expose the token or password in the command line of jq.
    jq -nc --rawfile token <(printf '%s' "$1") --arg mode "$2" --arg card_id "$3" --arg name "$4" --arg host "$5" \
        --arg port "$6" --arg base_path "$7" --rawfile login <(printf '%s' "$8") \
        --rawfile api_token <(printf '%s' "$9") --rawfile panel_password <(printf '%s' "${14:-}") \
        --arg ssh_port "${10}" --arg flag_choice "${11:-}" --arg client_host "${12:-}" --arg extra_ips "${13:-}" \
        '{token:$token,mode:$mode,card_id:$card_id,name:$name,host:$host,port:$port,
          base_path:$base_path,login:$login,api_token:$api_token,ssh_port:$ssh_port,
          flag_choice:$flag_choice,client_host:$client_host,extra_ips:$extra_ips}
          + (if $panel_password=="" then {} else {panel_password:$panel_password} end)'
}

# ── Флаги (клиентские имена карточек) с мастера ──────────────────────────────
# URL списка флагов: enroll_base (.../api/node) + /server-flags.
enroll_flags_url() { local b; b=$(enroll_base) || return 1; printf '%s' "$b/server-flags"; }
# Тянет JSON {flags:[{id,label}]} с мастера (деплой-токен). Пусто/сбой → пусто.
enroll_fetch_flags() {
    local url; url=$(enroll_flags_url) || return 1
    ${ENROLL_CURL:-curl} -fsSL "${url}?token=${NOTIFY_RELAY_TOKEN:-}" 2>/dev/null
}
# Число флагов в JSON (stdin). Чистая (jq).
enroll_flag_count() { jq -r '(.flags // []) | length' 2>/dev/null; }
# Нумерованное меню «1) label» из JSON (stdin), 1-based В ПОРЯДКЕ мастера (= pick_flag).
# Чистая (jq+nl).
enroll_flag_menu() { jq -r '(.flags // [])[] | .label' 2>/dev/null | nl -ba -w1 -s') '; }

# POST JSON на enroll-эндпоинт. $1=path (enroll-bek|enroll-exit), $2=json. Печатает ответ.
# Если задан NODE_TOKEN_TICKET (пароль токена подтверждён в bootstrap) — шлём его
# заголовком X-Token-Ticket: мастер требует его, когда у токена установлен пароль.
# ⚠️ БЕЗ `curl -f`: на 4xx/5xx `-f` ГЛУШИЛ тело → нода писала «нет ответа», а реальная
# причина (disabled=NODE_ENROLL_ENABLED off / token_locked=нужен пароль-тикет /
# card_not_found / revoked) терялась. Теперь берём HTTP-код через -w и на ошибке
# печатаем «HTTP <код> <тело>» — видно, что чинить. Успех (2xx) → сырой JSON (enroll_ok).
enroll_post() {
    local path="$1" json="$2" base out code body
    base=$(enroll_base) || return 1
    local hdr=()
    [ -n "${NODE_TOKEN_TICKET:-}" ] && hdr=(-H "X-Token-Ticket: ${NODE_TOKEN_TICKET}")
    [[ "$base" == https://* ]] || return 1
    out=$(${ENROLL_CURL:-curl} -q --proto '=https' -sS -w $'\n%{http_code}' -X POST -H 'Content-Type: application/json' \
        "${hdr[@]}" --data-binary @- "$base/$path" 2>/dev/null < <(printf '%s' "$json")) || out=""
    code="${out##*$'\n'}"; body="${out%$'\n'*}"
    [ "$body" = "$out" ] && body=""                 # нет перевода строки → сеть упала, тело пусто
    case "$code" in
        2*) printf '%s' "$body";;                    # успех — JSON как есть (enroll_ok распарсит)
        ''|*[!0-9]*) printf 'сеть недоступна (нет ответа мастера)';;
        *)  printf 'HTTP %s %s' "$code" "$(printf '%s' "$body" | head -c 200)";;
    esac
}

# Ответ мастера = успех? (грубо, без jq-парса — для сообщений).
enroll_ok() { case "$1" in *'"status":"ok"'*) return 0;; *) return 1;; esac; }

# Keep a single ordered snapshot so a background health check cannot renumber choices.
enroll_choose_card() {
    local cards count start=0 choice row name id bek prompt payload='{}'
    if [[ "${1:-}" == bek ]]; then payload='{"picker":"bek"}'; fi
    if ! managed; then
        read -r -p "ID существующей карточки на мастере: " id || return 1
        [[ "$id" =~ ^[1-9][0-9]{0,9}$ ]] || return 1
        printf '%s\n' "$id"
        return
    fi
    cards=$(install_call servers <<<"$payload" | jq -ce '.servers | select(type=="array")') || return 1
    count=$(jq length <<<"$cards")
    ((count)) || { echo "На мастере нет карточек." >&2; return 1; }
    while :; do
        printf '\nКарточки · страница %d из %d · всего %d\n' "$((start/20+1))" "$(((count+19)/20))" "$count" >&2
        jq -r --argjson start "$start" '
            to_entries[$start:$start+20][] | (.key+1) as $n | .value |
            (if .error then "ОШИБКА" elif .active then "ВКЛ" else "ВЫКЛ" end) as $state |
            (if has("bek") then (if .bek=="" then " [без бека]" else " [бек: "+.bek+"]" end) else "" end) as $bek |
            "\($n). ID:\(.id) | \(.name) | \(.display_name) | \(.address) | [\($state)]\($bek)"
        ' <<<"$cards" >&2 || return 1
        read -r -p "Номер строки или #ID (например #2), n — далее, p — назад: " choice || return 1
        case "$choice" in
            n|N) if ((start+20<count)); then start=$((start+20)); fi; continue ;;
            p|P) if ((start>=20)); then start=$((start-20)); fi; continue ;;
        esac
        row=""
        if [[ "$choice" =~ ^(#|[Ii][Dd]:?)([1-9][0-9]{0,9})$ ]]; then
            row=$(jq -c --argjson id "${BASH_REMATCH[2]}" '.[]|select(.id==$id)' <<<"$cards")
        elif [[ "$choice" =~ ^[1-9][0-9]{0,9}$ ]]; then
            row=$(jq -c --argjson i "$choice" '.[$i-1] // empty' <<<"$cards")
        fi
        if [[ -z "$row" ]]; then echo "Карточка не найдена. Повторите выбор." >&2; continue; fi
        id=$(jq -er .id <<<"$row") || return 1
        name=$(jq -er .name <<<"$row") || return 1
        [[ "$id" =~ ^[1-9][0-9]{0,9}$ ]] || return 1
        prompt="Обновить карточку #$id · $name?"
        if [[ "${1:-}" == bek ]]; then
            bek=$(jq -er '.bek | strings' <<<"$row") || return 1
            prompt="Прикрепить этот бек к EXIT #$id · $name${bek:+ (текущий бек: $bek)}?"
        fi
        if ask_yn "$prompt" N >&2; then
            printf '%s\n' "$id"
            return 0
        fi
    done
}
