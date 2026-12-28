#!/bin/bash
set -euo pipefail
source "$(dirname "$0")/../lib/presets.sh"
INSTALL_STATE=$(mktemp -d)
trap 'rm -rf "$INSTALL_STATE"' EXIT
NOTIFY_RELAY_URL=https://test.klac.website/api/node-notify
printf '%s\n%s\n' fake opaque | jq -Rn '{token:input,session:input}' >"$INSTALL_STATE/auth"
curl() {
    jq -e '.token=="fake" and .session=="opaque"' >/dev/null
    printf '%s' '{"zones":["example.invalid"]}'
}
ask_yn(){ return 0; }
ufw(){ echo "$*" >>"$INSTALL_STATE/calls"; }
ROLE=exit SSH_PORT=2922 INSTALL_3PROXY=1 INSTALL_XUI=1 PROXY_ALLOWED_IP=109.172.47.69,8.8.8.8
cat >"$INSTALL_STATE/preset" <<'JSON'
{"flags":[{"id":5,"label":"🇩🇪 Германия","code":"DE","emoji":"🇩🇪"}],"cloudflare":true,"telegram":false,
"exit":[["default","deny","incoming"],["default","allow","outgoing"],["default","deny","routed"],["limit","2922/tcp"],["allow","80/tcp"],["allow","443/tcp"]]}
JSON
select_country <<<1
select_zone <<<1
[[ "$FLAG_CODE" == DE && "$FLAG_ID" == 5 && "$ZONE" == example.invalid ]]
install_rules
grep -qx 'limit 2922/tcp' "$INSTALL_STATE/calls"
[[ $(grep -c 'port 8888' "$INSTALL_STATE/calls") == 2 ]]
echo "PASS: flags, zone, session, SSH, UFW and 3proxy"

source "$(dirname "$0")/../lib/notify.sh"
printf '%s' '{"ip":"8.8.8.8","telegram":true,"telegram_direct":true}' >"$INSTALL_STATE/preset"
install_event start
install_event ssh
[[ $(wc -l <"$INSTALL_STATE/pending") == 2 ]]
fake_secret="0:$(openssl rand -hex 18)"
curl() {
    if [[ "${!#}" == */install/event ]]; then
        jq -e '.journal_only==true and (.event=="start" or .event=="ssh" or .event=="panel")' >/dev/null || return 1
        printf j >>"$INSTALL_STATE/journal"
        echo '{"ok":true}'
    elif [[ "${!#}" == */install/telegram ]]; then
        local pub
        pub=$(jq -er 'select(.role=="exit" and .session=="opaque")|.key')
        printf '{"token":"%s","chat":"-42"}' "$fake_secret" |
            openssl pkeyutl -encrypt -pubin -inkey <(printf '%s\n' "$pub") \
                -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 -pkeyopt rsa_mgf1_md:sha256 |
            base64 -w0 | jq -Rs '{wrapped:.}'
    else
        local config
        config=$(cat)
        [[ "$*" != *"$fake_secret"* && "$*" == *"--noproxy *"* && "$config" == *"https://api.telegram.org/bot$fake_secret/sendMessage"* ]] || return 1
        [[ "$config" == *"chat_id=-42"* && "$config" != *"panel-secret"* ]] || return 1
        printf x >>"$INSTALL_STATE/sent"
        echo '{"ok":true}'
    fi
}
XUI_API_TOKEN=panel-secret
install_notifications exit
install_event panel
[[ $(cat "$INSTALL_STATE/sent") == xxx && ! -e "$INSTALL_STATE/tg-key" ]]
[[ $(cat "$INSTALL_STATE/journal") == jjj ]]
! direct_event "$XUI_API_TOKEN"
if env | grep -q '^DIRECT_BOT='; then exit 1; fi
echo 'PASS: encrypted EXIT credentials, fixed events and direct transport'

unset DIRECT_READY DIRECT_OFF INSTALL_ROLE DIRECT_CHAT DIRECT_BOT
printf '%s' '{"ip":"8.8.8.8","telegram":true,"telegram_direct":false}' >"$INSTALL_STATE/preset"
install_call(){
    if [[ $1 == event ]]; then
        local payload
        payload=$(cat)
        if jq -e '.journal_only' <<<"$payload" >/dev/null; then
            echo '{"ok":true}'
            return 0
        fi
        jq -e '.event=="start" and .role=="exit"' <<<"$payload" >/dev/null || return 1
        printf r >>"$INSTALL_STATE/relay"
        echo '{"ok":true,"fallback":true}'
    else
        jq -c '.+{token:"fake",session:"opaque"}' | curl "fake/install/telegram"
    fi
}
install_event start
install_notifications exit
install_event panel
[[ $(cat "$INSTALL_STATE/relay") == r && $(cat "$INSTALL_STATE/sent") == xxxxx ]]
echo 'PASS: relay failure, direct retry, no repeated credential request'

printf '%s' '{"telegram":false}' >"$INSTALL_STATE/preset"
unset DIRECT_READY DIRECT_OFF INSTALL_ROLE
install_call(){
    jq -e '.event=="done" and .journal_only==true and .role=="exit"' >/dev/null || return 1
    printf j >>"$INSTALL_STATE/journal"
    echo '{"ok":true}'
}
install_notifications exit
install_event done
[[ $(cat "$INSTALL_STATE/journal") == jjjj ]]
echo 'PASS: journal without Telegram'

# Execute only the post-validation snippet with stubbed system commands.
init="$(dirname "$0")/../init-server.sh"
[[ $(grep -c 'ask_yn .*проверен' "$init") == 1 ]]
snippet=$(sed -n '/^    SSH_RESTART_ATTEMPTED=1/,/^}/p' "$init" | sed '$d')
[[ "$snippet" == *'ask_yn '* ]]
PORT=2922 auth=no TARGET=/dev/null
systemctl(){ echo "$*" >>"$INSTALL_STATE/ssh-calls"; }
ss(){ echo listener >>"$INSTALL_STATE/ssh-calls"; echo 'users:(("sshd",pid=70,fd=5))'; }
ssh_effective_pwauth(){ echo no; }
log(){ :; }
warn(){ :; }
ask_yn(){ echo question >>"$INSTALL_STATE/ssh-calls"; }
( source /dev/stdin <<<"$snippet" )
[[ $(grep -E 'restart|listener|question' "$INSTALL_STATE/ssh-calls") == $'restart ssh\nlistener\nquestion' ]]
echo 'PASS: single SSH confirmation after restart and port check'
