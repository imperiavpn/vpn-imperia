#!/bin/bash
# Keep the interactive DB/port choices. Only automate known SSL prompts in the
# downloaded installer; fall back to post-install configuration if they change.
xui_prepare_installer() {
    local src=$1 out=$2 field
    for field in ssl_choice custom_domain custom_cert custom_key; do
        [[ $(grep -Ec "^[[:space:]]*read -rp .* $field[[:space:]]*$" "$src") == 1 ]] || return 1
    done
    sed -E \
        -e 's/^[[:space:]]*read -rp .* ssl_choice[[:space:]]*$/        ssl_choice=3/' \
        -e 's/^[[:space:]]*read -rp .* custom_domain[[:space:]]*$/        custom_domain="$IMPERIA_CERT_DOMAIN"/' \
        -e 's|^[[:space:]]*read -rp .* custom_cert[[:space:]]*$|        custom_cert=/etc/ssl/private/cert.crt|' \
        -e 's|^[[:space:]]*read -rp .* custom_key[[:space:]]*$|        custom_key=/etc/ssl/private/private.key|' \
        "$src" >"$out" && bash -n "$out"
}

xui_settings_db() {
    local type
    type=$(xui_result_get XUI_DB_TYPE 2>/dev/null) || type=""
    case "$type" in
        postgres) runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d xui -qAt -c "$1" ;;
        sqlite|sqlite3|"")
            [[ -f /etc/x-ui/x-ui.db ]] || return 1
            sqlite3 -bail -cmd '.timeout 5000' /etc/x-ui/x-ui.db "$1" ;;
        *) return 1 ;;
    esac
}

xui_set() {
    local sql="BEGIN;" key value
    while (( $# )); do
        key=$1; value=$2; shift 2
        case "$key" in
            webCertFile|subCertFile|webKeyFile|subKeyFile|webDomain|webListen)
                [[ "$value" =~ ^[a-zA-Z0-9/.-]+$ ]] || return 1 ;;
            subDomain|subEnable|subJsonEnable|subEncrypt|subPort|subUpdates|subClashEnable|\
            subHwidRejectWithConfig|subHwidManualImportOnPage|subJsonAlwaysArray|subRateLimitEnable|\
            subRateLimit|subJsonRoutingRules|subJsonDns|subTitle|subSupportUrl|subAnnounce|\
            subJsonMux|subJsonFinalMask|subJsonRules)
                # PostgreSQL (standard_conforming_strings) and SQLite use doubled quotes.
                value=${value//\'/\'\'} ;;
            *) return 1 ;;
        esac
        sql+="UPDATE settings SET value='$value' WHERE key='$key';
              INSERT INTO settings(key,value) SELECT '$key','$value'
                WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key='$key');"
    done
    xui_settings_db "$sql COMMIT;" >/dev/null
}

xui_enable_subscriptions() {
    # On a clean install 3x-ui uses in-memory defaults and these rows may not exist.
    xui_set subEnable true subJsonEnable true || return 1
    [[ $(xui_settings_db "SELECT count(DISTINCT key) FROM settings WHERE key IN ('subEnable','subJsonEnable') AND value='true';") == 2 ]]
}

xui_apply_subscription_preset() {
    local file=$1 domain=$2 lines key encoded value
    local -a settings=()
    # Read only these settings. URI paths are deliberately outside the preset.
    lines=$(jq -er --arg domain "$domain" '
        .subDomain |= (if . == "" then $domain else . end) |
        . as $p | ["subEnable","subJsonEnable","subEncrypt","subPort","subUpdates","subDomain",
            "subClashEnable","subHwidRejectWithConfig","subHwidManualImportOnPage","subJsonAlwaysArray",
            "subRateLimitEnable","subRateLimit","subJsonRoutingRules","subJsonDns","subTitle","subSupportUrl",
            "subAnnounce"][] as $key |
        if $p[$key] == null then error("Неполный пресет подписки") else
            [$key, ($p[$key]|tostring|@base64)] | @tsv end' "$file") || return 1
    while IFS=$'\t' read -r key encoded; do
        value=$(base64 -d <<<"$encoded") || return 1
        settings+=("$key" "$value")
    done <<<"$lines"
    # The 3x-ui direct switch looks for an outboundTag=direct rule.
    xui_set "${settings[@]}" subJsonMux "" subJsonFinalMask "" subJsonRules "[]"
}

xui_wait_tls() {
    local port=$1 i
    [[ "$port" =~ ^[0-9]{1,5}$ ]] || return 1
    for i in {1..20}; do
        curl -q --noproxy '*' --resolve "$DOMAIN:$port:127.0.0.1" -s --max-time 2 \
            "https://$DOMAIN:$port/" -o /dev/null && return 0
        sleep 1
    done
    return 1
}

xui_apply_tls() {
    local port cert=/etc/ssl/private/cert.crt key=/etc/ssl/private/private.key
    [[ -s "$cert" && -s "$key" ]] || return 1
    if [[ -f /etc/x-ui/x-ui.db ]] && ! command -v sqlite3 >/dev/null; then
        if [[ $(xui_result_get XUI_DB_TYPE) != postgres ]]; then apt-get install -y -qq sqlite3 || return 1; fi
    fi
    port=$(xui_settings_db "SELECT value FROM settings WHERE key='webPort';") || return 1
    xui_set webCertFile "$cert" webKeyFile "$key" subCertFile "$cert" subKeyFile "$key" || return 1
    if ! managed; then xui_set subDomain "$DOMAIN" || return 1; fi
    systemctl restart x-ui && xui_wait_tls "$port"
}

# A dedicated anchor inside TLS prevents matching the HTTP-01 redirect.
xui_render_site() {
    local src=$1 dest=$2 path=$3 port=$4 domain=$5
    [[ "$path" =~ ^/[a-zA-Z0-9._-]+/$ && "$path" != /../ && "$path" != /./ ]] || return 1
    [[ "$port" =~ ^[0-9]{1,5}$ && "$domain" =~ ^[a-zA-Z0-9.-]+$ ]] || return 1
    awk -v path="$path" -v port="$port" -v host="$domain" '
        /^server[[:space:]]*\{/ {tls=0}
        /^[[:space:]]*listen 443 ssl/ {tls=1}
        /^[[:space:]]*# IMPERIA_PANEL_HTTPS$/ {
            if (!tls || ++anchors>1) exit 1
            print "    location ^~ " path " {"
            print "        proxy_pass https://127.0.0.1:" port ";"
            print "        proxy_ssl_server_name on;"
            print "        proxy_ssl_name " host ";"
            print "        proxy_http_version 1.1;"
            print "        proxy_set_header Upgrade $http_upgrade;"
            print "        proxy_set_header Connection \"upgrade\";"
            print "        proxy_set_header Host " host ";"
            print "        proxy_set_header X-Real-IP $remote_addr;"
            print "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;"
            print "        proxy_set_header X-Forwarded-Proto https;"
            print "    }"
            next
        }
        {print}
        END {if (anchors!=1) exit 1}
    ' "$src" >"$dest"
}

xui_check_api() {
    local path=$1 token
    token=$(xui_result_get XUI_API_TOKEN) || return 1
    [[ -n "$token" && "$token" != *[[:space:]]* && "$token" != *'"'* && "$token" != *'\'* ]] || return 1
    printf 'header = "Authorization: Bearer %s"\n' "$token" |
        curl -q -fs --max-time 8 --noproxy '*' --resolve "$DOMAIN:443:127.0.0.1" \
            --config - -H 'Accept: application/json' "https://$DOMAIN${path}panel/api/inbounds/list" |
        jq -e '.success == true' >/dev/null 2>&1
}
