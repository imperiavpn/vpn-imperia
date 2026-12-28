#!/bin/bash
# ============================================================================
# test-enroll.sh — offline-тест deploy/lib/enroll.sh (саморегистрация ноды).
# jq реальный; curl фейковый (ENROLL_CURL) — проверяем базу URL, доступность,
# JSON-payload (валидность + поля + эскейп), POST на нужный путь, enroll_ok.
# Запуск:  bash deploy/tests/test-enroll.sh   (0 = PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="$HERE/../lib/enroll.sh"
[ -f "$LIB" ] || { echo "нет $LIB"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq"; exit 1; }
# shellcheck source=/dev/null
. "$LIB"

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
# Фейковый curl: пишет аргументы в файл, печатает заданный ответ.
cat > "$TMP/fakecurl" <<'FAKE'
#!/bin/bash
url=""; data=""; wfmt=""
while [ $# -gt 0 ]; do
  case "$1" in
    --data-binary) [ "$2" = @- ] || exit 1; data=$(cat); shift 2;;
    -w) wfmt="$2"; shift 2;;
    -H|-X) shift 2;;
    http://*|https://*) url="$1"; shift;;
    *) shift;;
  esac
done
printf '%s\n' "$url" > "$FAKE_OUT/url"
printf '%s'   "$data" > "$FAKE_OUT/data"
printf '%s' "${FAKE_RESP:-{\"status\":\"ok\"}}"
# эмуляция -w '%{http_code}': enroll_post берёт код из последней строки вывода
case "$wfmt" in *'%{http_code}'*) printf '\n%s' "${FAKE_CODE:-200}";; esac
FAKE
chmod +x "$TMP/fakecurl"
export ENROLL_CURL="$TMP/fakecurl" FAKE_OUT="$TMP"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }

echo "== enroll_base / enroll_available =="
( unset NOTIFY_RELAY_URL ENROLL_BASE; enroll_base >/dev/null 2>&1 ) && bad "без URL база есть" || ok "без URL базы нет"
export NOTIFY_RELAY_URL="https://m.example/api/node-notify" NOTIFY_RELAY_TOKEN="deadbeef"
[ "$(enroll_base)" = "https://m.example/api/node" ] && ok "база из NOTIFY_RELAY_URL" || bad "база=$(enroll_base)"
enroll_available && ok "available (URL+токен)" || bad "available=false при URL+токене"
( export NOTIFY_RELAY_TOKEN=""; enroll_available ) && bad "available без токена" || ok "не available без токена"

echo "== enroll_bek_payload: валидный JSON + поля (вкл. bek_name) =="
p=$(enroll_bek_payload "tok" "5" "9.9.9.9" "1922" "bek-fin-1")
echo "$p" | jq -e . >/dev/null 2>&1 && ok "bek payload — валидный JSON" || bad "bek payload не JSON: $p"
[ "$(echo "$p" | jq -r '.card_id')" = "5" ] && [ "$(echo "$p" | jq -r '.bek_host')" = "9.9.9.9" ] \
  && [ "$(echo "$p" | jq -r '.bek_name')" = "bek-fin-1" ] \
  && ok "bek поля на месте (+bek_name)" || bad "bek поля неверны: $p"

echo "== enroll_exit_payload: валидный JSON + эскейп кавычек + flag_choice + client_host/extra_ips =="
p=$(enroll_exit_payload "tok" "edit" "7" "host-1" "203.0.113.5" "443" "secret" "admin" 'to"ken\x' "1922" "3" "nl.node.xyz" "203.0.113.5 5.6.7.8")
echo "$p" | jq -e . >/dev/null 2>&1 && ok "exit payload — валидный JSON (эскейп ок)" || bad "exit payload не JSON: $p"
[ "$(echo "$p" | jq -r '.mode')" = "edit" ] && [ "$(echo "$p" | jq -r '.card_id')" = "7" ] \
  && [ "$(echo "$p" | jq -r '.api_token')" = 'to"ken\x' ] \
  && [ "$(echo "$p" | jq -r '.flag_choice')" = "3" ] \
  && [ "$(echo "$p" | jq -r '.client_host')" = "nl.node.xyz" ] \
  && [ "$(echo "$p" | jq -r '.extra_ips')" = "203.0.113.5 5.6.7.8" ] \
  && [ "$(echo "$p" | jq -r '.port')" = "443" ] \
  && ok "exit поля + client_host + extra_ips + порт 443 целы" || bad "exit поля неверны: $p"

secret='sample $secret "\\ with spaces'
panel=$(enroll_exit_payload tok new "" host 8.8.8.8 443 path usr tok 2922 "" domain.invalid "" "$secret")
[[ $(jq -r '.panel_password' <<<"$panel") == "$secret" ]] && ok "пароль без обрезки" || bad "пароль"
jq -e 'has("panel_password")|not' <<<"$p" >/dev/null || bad "legacy payload"
( export ENROLL_BASE=http://example.invalid; enroll_post enroll-exit "$panel" ) && bad "HTTP запрещён"

echo "== флаги: меню/счётчик (чистые, jq) =="
_fjson='{"flags":[{"id":2,"label":"🇳🇱 Нидерланды"},{"id":5,"label":"🇫🇮 Финляндия"}]}'
[ "$(printf '%s' "$_fjson" | enroll_flag_count)" = "2" ] && ok "flag_count=2" || bad "flag_count неверен"
_menu="$(printf '%s' "$_fjson" | enroll_flag_menu)"
printf '%s' "$_menu" | grep -q '^1) 🇳🇱 Нидерланды' && printf '%s' "$_menu" | grep -q '^2) 🇫🇮 Финляндия' \
  && ok "меню нумеровано в порядке мастера" || bad "меню неверно: $_menu"
# enroll_fetch_flags через фейковый curl (FAKE_RESP = JSON флагов)
( export FAKE_RESP="$_fjson"
  [ "$(enroll_fetch_flags | enroll_flag_count)" = "2" ] ) && ok "fetch_flags тянет список" || bad "fetch_flags не сработал"

echo "== enroll_post: POST на нужный путь с data =="
enroll_post enroll-exit "$p" >/dev/null
[ "$(cat "$TMP/url")" = "https://m.example/api/node/enroll-exit" ] && ok "URL = .../enroll-exit" || bad "URL=$(cat "$TMP/url")"
[ "$(cat "$TMP/data")" = "$p" ] && ok "data = payload" || bad "data не payload"

echo "== enroll_post: диагностика на ошибке (HTTP-код + msg, НЕ «нет ответа») =="
# token_locked (403) → вывод содержит HTTP 403 и msg; enroll_ok=false
_er=$( FAKE_CODE=403 FAKE_RESP='{"status":"error","msg":"token_locked"}' enroll_post enroll-exit "$p" )
printf '%s' "$_er" | grep -q 'HTTP 403' && printf '%s' "$_er" | grep -q 'token_locked' \
  && ok "ошибка 403 → «HTTP 403 … token_locked»" || bad "диагностика скрыта: $_er"
enroll_ok "$_er" && bad "error-ответ принят за ok" || ok "error-ответ → enroll_ok false"
# успех (200) → сырой JSON (enroll_ok распарсит)
_ok=$( FAKE_CODE=200 FAKE_RESP='{"status":"ok","card_id":7}' enroll_post enroll-exit "$p" )
enroll_ok "$_ok" && ok "200 → JSON как есть, enroll_ok true" || bad "успех потерян: $_ok"

echo "== enroll_ok =="
enroll_ok '{"status":"ok","card_id":7}' && ok "ok → true" || bad "ok не распознан"
enroll_ok '{"status":"error","msg":"disabled"}' && bad "error → true (неверно)" || ok "error → false"

echo
managed(){ return 0; }
ask_yn(){ local answer; echo "$1" >&2; read -r answer && [[ "$answer" == y ]]; }
install_call(){
    [[ "$1" == servers ]] || return 1
    jq -n '{servers:[range(1;44)|{id:(100+.),name:("Card"+tostring),display_name:"Test",address:"192.0.2.1",error:(.==1),active:(.!=2)}]}'
}
pick=$(enroll_choose_card 2>"$TMP/menu" <<<$'n\nn\np\n21\nn\n#143\ny')
[[ $pick == 143 ]] && grep -q 'Обновить карточку #121 · Card21' "$TMP/menu" && grep -q 'Обновить карточку #143 · Card43' "$TMP/menu" &&
    [[ $(awk '/Карточки · страница/{if(n) printf "%s ",n; n=0} /^[0-9]+\. ID:/{n++} END{print n}' "$TMP/menu") == "20 20 3 20 20" ]] &&
    grep -q '1. ID:101 .*ОШИБКА' "$TMP/menu" && grep -q '2. ID:102 .*ВЫКЛ' "$TMP/menu" &&
    grep -q '43. ID:143 .*ВКЛ' "$TMP/menu" && ok "20/20/3, p, повторный выбор и #ID" || bad "пагинация"
[[ $(enroll_choose_card 2>/dev/null <<<$'0\nbad\n99\n21\ny') == 121 ]] && ok "номер строки" || bad "номер"
install_call(){
    [[ "$1" == servers ]] && jq -e '.picker=="bek"' >/dev/null || return 1
    jq -n '{servers:[range(1;44)|{id:(100+.),name:("Card"+tostring),display_name:"Test",address:"192.0.2.1",error:false,active:true,bek:(if .>20 then "192.0.2.55" else "" end)}]}'
}
pick=$(enroll_choose_card bek 2>"$TMP/bek" <<<$'n\nn\np\n21\nn\n#143\ny')
[[ $pick == 143 ]] && grep -q 'Прикрепить этот бек к EXIT #143 · Card43 (текущий бек: 192.0.2.55)' "$TMP/bek" &&
    grep -q '1. ID:101 .*\[без бека\]' "$TMP/bek" && grep -q '21. ID:121 .*\[бек: 192.0.2.55\]' "$TMP/bek" &&
    [[ $(awk '/Карточки · страница/{if(n) printf "%s ",n; n=0} /^[0-9]+\. ID:/{n++} END{print n}' "$TMP/bek") == "20 20 3 20 20" ]] &&
    ok "бек: IP, сортировка, #ID и подтверждение" || bad "бек: меню"
install_call(){ return 1; }
if enroll_choose_card 2>/dev/null <<<2; then bad "нет перехода в ручной режим после отказа"; fi
managed(){ return 1; }
[[ $(enroll_choose_card <<<2) == 2 ]] && ok "ручной ID" || bad "ручной режим"
[ "$FAILED" = 0 ] && { echo "ВСЕ ТЕСТЫ ПРОЙДЕНЫ"; exit 0; } || { echo "ЕСТЬ ПАДЕНИЯ"; exit 1; }
