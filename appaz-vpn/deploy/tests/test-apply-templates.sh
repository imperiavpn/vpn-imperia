#!/bin/bash
# ============================================================================
# test-apply-templates.sh — offline-тест deploy/apply-templates.sh без мастера и
# без реальной панели 3x-ui. Фейковый curl в PATH эмулирует:
#   • мастер  GET .../conn-templates  → {"templates":[{id,name,inbound_json}]}
#   • панель  GET .../inbounds/list   → {"obj":[...]} (уже существующие инбаунды)
#   • панель  POST .../inbounds/add   → {"success":true}, payload пишем в adds.log
# Проверяем: создание с маркером @tpl + stringified settings(clients=[])/stream;
# идемпотентность по маркеру и по занятому порту; dry-run без записи; провал add.
# Запуск:  bash deploy/tests/test-apply-templates.sh   (0 = PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/../apply-templates.sh"
[ -f "$SCRIPT" ] || { echo "нет $SCRIPT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"

cat > "$BIN/curl" <<'FAKE'
#!/bin/bash
url=""; data=""
while [ $# -gt 0 ]; do
  case "$1" in
    --data) data="$2"; shift 2;;
    -H|-X|-o) shift 2;;
    http://*|https://*) url="$1"; shift;;
    *) shift;;
  esac
done
case "$url" in
  *conn-templates*) printf '%s' "${FAKE_TEMPLATES:-}";;
  *inbounds/list*)  printf '%s' "${FAKE_LIST:-{\"obj\":[]}}";;
  *inbounds/add*)   printf '%s\n' "$data" >> "$FAKE_STATE/adds.log"
     if [ "${FAKE_ADD_FAIL:-0}" = 1 ]; then printf '{"success":false,"msg":"boom"}'
     else printf '{"success":true}'; fi;;
esac
FAKE
chmod +x "$BIN/curl"

# Фейковый install-result.env (панель: порт/путь/API-токен).
RESULT="$STATE/install-result.env"
cat > "$RESULT" <<EOF
XUI_PANEL_PORT=2053
XUI_WEB_BASE_PATH=secretpath
XUI_API_TOKEN=tok123
EOF

export PATH="$BIN:$PATH" FAKE_STATE="$STATE"
export XUI_RESULT="$RESULT" PANEL_BASE="https://panel.test/secretpath"
export TEMPLATES_URL="https://master.test/api/node/conn-templates" TEMPLATES_TOKEN="deadbeef12345678"

BLOB='{"protocol":"vless","port":10006,"streamSettings":{"network":"xhttp"},"sniffing":{"enabled":true}}'
BLOB2='{"protocol":"vmess","port":10007,"streamSettings":{"network":"ws"}}'

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
reset(){ : > "$STATE/adds.log"; unset FAKE_LIST FAKE_ADD_FAIL; }

echo "== создание: 2 шаблона, панель пуста → оба создаются с маркером @tpl =="
reset
export FAKE_TEMPLATES="$(jq -nc --arg b "$BLOB" --arg b2 "$BLOB2" \
  '{templates:[{id:5,name:"FI xHTTP",inbound_json:$b},{id:7,name:"DE WS",inbound_json:$b2}]}')"
export FAKE_LIST='{"obj":[]}'
out="$(bash "$SCRIPT" 2>&1)"; rc=$?
[ "$rc" = 0 ] && ok "rc=0" || bad "rc=$rc ($out)"
[ "$(wc -l < "$STATE/adds.log")" = 2 ] && ok "2 add-запроса" || bad "add-запросов: $(wc -l < "$STATE/adds.log")"
grep -q '"remark":"FI xHTTP | @tpl5"' "$STATE/adds.log" && ok "remark с маркером @tpl5" || bad "нет маркера @tpl5: $(cat "$STATE/adds.log")"
# settings — СТРОКА (JSON внутри строки), clients=[], decryption none для vless
p5="$(grep '@tpl5' "$STATE/adds.log")"
echo "$p5" | jq -e '.settings | type=="string"' >/dev/null && ok "settings — строка" || bad "settings не строка"
echo "$p5" | jq -e '(.settings|fromjson).clients==[]' >/dev/null && ok "clients=[]" || bad "clients не пусты"
echo "$p5" | jq -e '(.settings|fromjson).decryption=="none"' >/dev/null && ok "vless decryption=none" || bad "нет decryption none"
echo "$p5" | jq -e '(.streamSettings|fromjson).network=="xhttp"' >/dev/null && ok "streamSettings строка с network" || bad "stream неверен"

echo "== выбор шаблонов до обращений к панели =="
for choice in all '' '1' '2' '1 2' '2 2' '0' 'n' $'9\n2'; do
  reset
  output=$(CHOOSE_TEMPLATES=1 bash "$SCRIPT" <<<"$choice" 2>&1); rc=$?
  case "$choice" in
    0|n) [[ $rc == 20 && ! -s "$STATE/adds.log" ]] || bad "выход без изменений"; continue ;;
    ''|all|'1 2') expected=2 ;;
    *) expected=1 ;;
  esac
  [[ $rc == 0 && $(wc -l <"$STATE/adds.log") == "$expected" ]] || bad "выбор $choice"
  if [[ "$choice" == *2 ]]; then grep -q '@tpl7' "$STATE/adds.log" || bad "пропал второй шаблон"; fi
  if [[ "$choice" == 1 ]]; then grep -q '@tpl5' "$STATE/adds.log" || bad "пропал первый шаблон"; fi
done

echo "== идемпотентность по маркеру: @tpl5 уже на панели → пропуск, создаётся только @tpl7 =="
reset
export FAKE_LIST='{"obj":[{"port":9999,"remark":"ранее | @tpl5"}]}'
out="$(bash "$SCRIPT" 2>&1)"
[ "$(wc -l < "$STATE/adds.log")" = 1 ] && ok "1 add (только @tpl7)" || bad "add-запросов: $(wc -l < "$STATE/adds.log")"
grep -q '@tpl7' "$STATE/adds.log" && ! grep -q '@tpl5' "$STATE/adds.log" && ok "создан только @tpl7" || bad "не тот набор: $(cat "$STATE/adds.log")"

echo "== идемпотентность по порту: порт 10006 занят → @tpl5 пропущен =="
reset
export FAKE_LIST='{"obj":[{"port":10006,"remark":"чужой инбаунд без маркера"}]}'
out="$(bash "$SCRIPT" 2>&1)"
grep -q '@tpl7' "$STATE/adds.log" && ! grep -q '@tpl5' "$STATE/adds.log" && ok "порт занят → @tpl5 пропущен, @tpl7 создан" || bad "порт-идемпотентность сломана: $(cat "$STATE/adds.log")"

echo "== dry-run: ничего не создаётся =="
reset
export FAKE_LIST='{"obj":[]}'
DRY_RUN=1 bash "$SCRIPT" >/dev/null 2>&1
[ ! -s "$STATE/adds.log" ] && ok "adds.log пуст (dry-run)" || bad "dry-run писал add: $(cat "$STATE/adds.log")"

echo "== провал add → rc!=0, ошибка посчитана =="
reset
export FAKE_LIST='{"obj":[]}' FAKE_ADD_FAIL=1
bash "$SCRIPT" >/dev/null 2>&1; rc=$?
[ "$rc" != 0 ] && ok "rc!=0 при провале add" || bad "rc=0 хотя add упал"

echo "== нет источника шаблонов (нет TEMPLATES_*) → die =="
( unset TEMPLATES_URL TEMPLATES_TOKEN NOTIFY_RELAY_URL NOTIFY_RELAY_TOKEN
  bash "$SCRIPT" >/dev/null 2>&1; [ $? != 0 ] ) && ok "без TEMPLATES_* падаем" || bad "без источника не упали"

echo "== ФЛАГ сервера: префикс эмодзи у КАЖДОГО подключения + [flag-tag]→код =="
reset
export FAKE_LIST='{"obj":[]}'
export FAKE_TEMPLATES="$(jq -nc --arg b "$BLOB" --arg b2 "$BLOB2" \
  '{templates:[{id:5,name:"[flag-tag] xHTTP",inbound_json:$b},{id:7,name:"xHTTP",inbound_json:$b2}]}')"
( export FLAG_EMOJI="🇳🇱" FLAG_CODE="NL"; bash "$SCRIPT" >/dev/null 2>&1 )
grep -q '"remark":"🇳🇱 NL xHTTP | @tpl5"' "$STATE/adds.log" && ok "[flag-tag] → «🇳🇱 NL xHTTP»" || bad "flag-tag remark: $(cat "$STATE/adds.log")"
grep -q '"remark":"🇳🇱 xHTTP | @tpl7"' "$STATE/adds.log" && ok "без тега → «🇳🇱 xHTTP»" || bad "flag remark: $(cat "$STATE/adds.log")"
# без FLAG_EMOJI (env снят) — как раньше, без префикса
reset
( bash "$SCRIPT" >/dev/null 2>&1 )
grep -q '"remark":"xHTTP | @tpl7"' "$STATE/adds.log" && ok "нет флага → без префикса" || bad "без флага неверно: $(cat "$STATE/adds.log")"
unset FAKE_TEMPLATES

echo "== unix-сокеты: шаблон с listen /run/xray/*.sock → каталог + drop-in + рестарт x-ui =="
reset
RUN="$STATE/run/xray"; SYSD="$STATE/systemd"; SCTL_LOG="$STATE/sctl.log"; : > "$SCTL_LOG"
cat > "$BIN/fsystemctl" <<FS
#!/bin/bash
echo "\$*" >> "$SCTL_LOG"
case "\$1 \$2" in
  "list-unit-files x-ui.service") exit 0;;   # x-ui есть
  "list-unit-files xray.service") exit 1;;   # xray НЕТ (проверяем пропуск)
  *) exit 0;;
esac
FS
chmod +x "$BIN/fsystemctl"
export FAKE_LIST='{"obj":[]}'
_sockblob='{"protocol":"vless","port":10006,"listen":"/run/xray/xhttp.sock,0666","streamSettings":{"network":"xhttp"}}'
export FAKE_TEMPLATES="$(jq -nc --arg b "$_sockblob" '{templates:[{id:9,name:"sock",inbound_json:$b}]}')"
( export XRAY_RUN_DIR="$RUN" APPLY_SYSTEMD_DIR="$SYSD" APPLY_SYSTEMCTL="$BIN/fsystemctl"; bash "$SCRIPT" >/dev/null 2>&1 )
[ -d "$RUN" ] && ok "каталог /run/xray создан" || bad "нет каталога $RUN"
_drop="$SYSD/x-ui.service.d/10-xray-runtime-dir.conf"
grep -q 'RuntimeDirectory=xray' "$_drop" 2>/dev/null && ok "drop-in x-ui с RuntimeDirectory=xray" || bad "нет drop-in x-ui"
[ ! -e "$SYSD/xray.service.d/10-xray-runtime-dir.conf" ] && ok "xray.service отсутствует → drop-in пропущен" || bad "drop-in создан для несуществующего xray"
grep -q 'daemon-reload' "$SCTL_LOG" && ok "daemon-reload вызван" || bad "нет daemon-reload"
grep -q 'restart x-ui' "$SCTL_LOG" && ok "рестарт x-ui (каталог создан впервые)" || bad "нет рестарта x-ui"

echo "== без сокет-шаблонов: /run/xray НЕ трогаем =="
reset
RUN2="$STATE/run2/xray"; SYSD2="$STATE/systemd2"
export FAKE_LIST='{"obj":[]}'
export FAKE_TEMPLATES="$(jq -nc --arg b "$BLOB" '{templates:[{id:5,name:"x",inbound_json:$b}]}')"
( export XRAY_RUN_DIR="$RUN2" APPLY_SYSTEMD_DIR="$SYSD2" APPLY_SYSTEMCTL="$BIN/fsystemctl"; bash "$SCRIPT" >/dev/null 2>&1 )
[ ! -d "$RUN2" ] && ok "нет сокетов → каталог не создаём" || bad "каталог создан зря: $RUN2"
unset FAKE_TEMPLATES

echo "== sync_socket_nginx: сокет-шаблон → nginx upstream 127.0.0.1:port переводится на сокет =="
reset
NGXSITE="$STATE/appaz.conf"; NGXLOG="$STATE/nginx.log"; : > "$NGXLOG"
cat > "$BIN/fnginx" <<FN
#!/bin/bash
echo "\$*" >> "$NGXLOG"
case "\$1" in -t) exit \${FAKE_NGINX_T_RC:-0};; esac
exit 0
FN
chmod +x "$BIN/fnginx"
cat > "$NGXSITE" <<'NGX'
location ^~ /api/sync/state/ {
    proxy_pass http://127.0.0.1:10006;
    proxy_http_version 1.1;
}
location ^~ /chri-grpc {
    grpc_pass grpc://127.0.0.1:2053;
}
NGX
export FAKE_LIST='{"obj":[]}'
_sock1='{"protocol":"vless","port":10006,"listen":"/run/xray/xhttp.sock,0666","streamSettings":{"network":"xhttp"}}'
_sock2='{"protocol":"vless","port":2053,"listen":"/run/xray/grpc.sock,0666","streamSettings":{"network":"grpc"}}'
export FAKE_TEMPLATES="$(jq -nc --arg a "$_sock1" --arg b "$_sock2" '{templates:[{id:1,name:"xh",inbound_json:$a},{id:2,name:"gr",inbound_json:$b}]}')"
( export XRAY_RUN_DIR="$STATE/run3" APPLY_SYSTEMD_DIR="$STATE/sysd3" APPLY_SYSTEMCTL="$BIN/fsystemctl" \
    APPLY_NGINX_SITE="$NGXSITE" APPLY_NGINX_BIN="$BIN/fnginx"; bash "$SCRIPT" >/dev/null 2>&1 )
grep -q 'proxy_pass http://unix:/run/xray/xhttp.sock:;' "$NGXSITE" && ok "xhttp: 127.0.0.1:10006 → unix сокет" || bad "xhttp upstream не переведён: $(cat "$NGXSITE")"
grep -q 'grpc_pass grpc://unix:/run/xray/grpc.sock:;' "$NGXSITE" && ok "grpc: 127.0.0.1:2053 → unix сокет" || bad "grpc upstream не переведён"
! grep -q '127.0.0.1:10006' "$NGXSITE" && ok "старый TCP-upstream убран" || bad "остался 127.0.0.1:10006"
grep -q 'reload' "$NGXLOG" && ok "nginx reload вызван" || bad "reload не вызван"

echo "== sync_socket_nginx: nginx -t ПРОВАЛ → откат (конфиг не меняется) =="
reset
cat > "$NGXSITE" <<'NGX'
location ^~ /api/sync/state/ { proxy_pass http://127.0.0.1:10006; }
NGX
_orig="$(cat "$NGXSITE")"
export FAKE_TEMPLATES="$(jq -nc --arg a "$_sock1" '{templates:[{id:1,name:"xh",inbound_json:$a}]}')"
( export XRAY_RUN_DIR="$STATE/run4" APPLY_SYSTEMD_DIR="$STATE/sysd4" APPLY_SYSTEMCTL="$BIN/fsystemctl" \
    APPLY_NGINX_SITE="$NGXSITE" APPLY_NGINX_BIN="$BIN/fnginx" FAKE_NGINX_T_RC=1; bash "$SCRIPT" >/dev/null 2>&1 )
[ "$(cat "$NGXSITE")" = "$_orig" ] && ok "nginx -t провал → откат (конфиг исходный)" || bad "конфиг не откатился: $(cat "$NGXSITE")"

echo "== sync_socket_nginx: нет локации для порта → WARN, конфиг не трогаем =="
reset
printf 'location / { return 404; }\n' > "$NGXSITE"; _orig2="$(cat "$NGXSITE")"
export FAKE_TEMPLATES="$(jq -nc --arg a "$_sock1" '{templates:[{id:1,name:"xh",inbound_json:$a}]}')"
_out="$( export XRAY_RUN_DIR="$STATE/run5" APPLY_SYSTEMD_DIR="$STATE/sysd5" APPLY_SYSTEMCTL="$BIN/fsystemctl" \
    APPLY_NGINX_SITE="$NGXSITE" APPLY_NGINX_BIN="$BIN/fnginx"; bash "$SCRIPT" 2>&1 )"
[ "$(cat "$NGXSITE")" = "$_orig2" ] && ok "нет 127.0.0.1:port → конфиг не тронут" || bad "конфиг зря изменён"
printf '%s' "$_out" | grep -q 'нет локации' && ok "WARN о ручной локации" || bad "нет WARN: $_out"
unset FAKE_TEMPLATES FAKE_NGINX_T_RC

echo "== host/SNI: домен ноды в ws host/externalProxy; reality — камуфляж (без REALITY_SNI) =="
reset
export FAKE_LIST='{"obj":[]}'
_wsblob='{"protocol":"vless","port":10006,"streamSettings":{"network":"ws","security":"none","wsSettings":{"path":"/p","host":"www.appaz.xyz","headers":{}},"externalProxy":[{"dest":"www.appaz.xyz","sni":"www.appaz.xyz","port":443}]}}'
_rblob='{"protocol":"vless","port":10007,"streamSettings":{"network":"tcp","security":"reality","realitySettings":{"dest":"www.microsoft.com:443","serverNames":["www.microsoft.com"]}}}'
export FAKE_TEMPLATES="$(jq -nc --arg a "$_wsblob" --arg b "$_rblob" '{templates:[{id:11,name:"WS",inbound_json:$a},{id:12,name:"RE",inbound_json:$b}]}')"
( export NODE_DOMAIN="nl.7cb0.appaz.xyz"; bash "$SCRIPT" >/dev/null 2>&1 )
_p11="$(grep '@tpl11' "$STATE/adds.log")"
[ "$(printf '%s' "$_p11" | jq -r '.streamSettings|fromjson|.wsSettings.host')" = "nl.7cb0.appaz.xyz" ] && ok "ws host → домен ноды" || bad "ws host не подставлен: $_p11"
[ "$(printf '%s' "$_p11" | jq -r '.streamSettings|fromjson|.externalProxy[0].sni')" = "nl.7cb0.appaz.xyz" ] && ok "externalProxy sni → домен ноды" || bad "externalProxy sni не подставлен"
_p12="$(grep '@tpl12' "$STATE/adds.log")"
[ "$(printf '%s' "$_p12" | jq -r '.streamSettings|fromjson|.realitySettings.serverNames[0]')" = "www.microsoft.com" ] && ok "reality SNI сохранён (камуфляж)" || bad "reality SNI затёрт!"

echo "== reality: REALITY_SNI (вручную) переопределяет serverNames/dest =="
reset
export FAKE_LIST='{"obj":[]}'
export FAKE_TEMPLATES="$(jq -nc --arg b "$_rblob" '{templates:[{id:12,name:"RE",inbound_json:$b}]}')"
( export NODE_DOMAIN="n.xyz" REALITY_SNI="store.steampowered.com"; bash "$SCRIPT" >/dev/null 2>&1 )
_pr="$(grep '@tpl12' "$STATE/adds.log")"
[ "$(printf '%s' "$_pr" | jq -r '.streamSettings|fromjson|.realitySettings.serverNames[0]')" = "store.steampowered.com" ] && ok "REALITY_SNI → serverNames" || bad "REALITY_SNI не применён: $_pr"
[ "$(printf '%s' "$_pr" | jq -r '.streamSettings|fromjson|.realitySettings.dest')" = "store.steampowered.com:443" ] && ok "REALITY_SNI → dest:443" || bad "dest не обновлён"

echo "== externalProxy[].remark = ЧИСТОЕ имя подключения ([flag-tag]→код, без эмодзи/маркера) =="
reset
export FAKE_LIST='{"obj":[]}'
_epblob='{"protocol":"vless","port":10006,"streamSettings":{"network":"ws","security":"none","externalProxy":[{"dest":"x","sni":"x","remark":"US-xHTTP"}]}}'
export FAKE_TEMPLATES="$(jq -nc --arg a "$_epblob" '{templates:[{id:2,name:"[flag-tag] xHTTP",inbound_json:$a}]}')"
( export NODE_DOMAIN="nl.node.xyz" FLAG_CODE="NL"; bash "$SCRIPT" >/dev/null 2>&1 )
_pe="$(grep '@tpl2' "$STATE/adds.log")"
[ "$(printf '%s' "$_pe" | jq -r '.streamSettings|fromjson|.externalProxy[0].remark')" = "NL xHTTP" ] && ok "externalProxy remark → «NL xHTTP» (перетёрт US-xHTTP)" || bad "remark неверен: $_pe"
unset FAKE_TEMPLATES FLAG_CODE

echo "== без NODE_DOMAIN: host/SNI не трогаем (блоб как есть) =="
reset
export FAKE_LIST='{"obj":[]}'
export FAKE_TEMPLATES="$(jq -nc --arg a "$_wsblob" '{templates:[{id:11,name:"WS",inbound_json:$a}]}')"
( unset NODE_DOMAIN DOMAIN; bash "$SCRIPT" >/dev/null 2>&1 )
_pn="$(grep '@tpl11' "$STATE/adds.log")"
[ "$(printf '%s' "$_pn" | jq -r '.streamSettings|fromjson|.wsSettings.host')" = "www.appaz.xyz" ] && ok "нет NODE_DOMAIN → host как в шаблоне" || bad "host изменён без NODE_DOMAIN: $_pn"
unset FAKE_TEMPLATES

echo "== pass-through доп-полей (сброс трафика) + срез панель-полей (id/clientStats/tag) =="
reset
export FAKE_LIST='{"obj":[]}'
_rsblob='{"protocol":"vless","port":10006,"total":500,"expiryTime":77,"reset":5,"resetDay":1,"id":99,"clientStats":[{"x":1}],"tag":"inbound-10006","streamSettings":{"network":"ws"}}'
export FAKE_TEMPLATES="$(jq -nc --arg a "$_rsblob" '{templates:[{id:4,name:"RS",inbound_json:$a}]}')"
( bash "$SCRIPT" >/dev/null 2>&1 )
_prs="$(grep '@tpl4' "$STATE/adds.log")"
[ "$(printf '%s' "$_prs" | jq -r '.reset')" = "5" ] && [ "$(printf '%s' "$_prs" | jq -r '.resetDay')" = "1" ] && ok "сброс трафика (reset/resetDay) долетел" || bad "сброс не долетел: $_prs"
[ "$(printf '%s' "$_prs" | jq -r '.total')" = "500" ] && [ "$(printf '%s' "$_prs" | jq -r '.expiryTime')" = "77" ] && ok "total/expiryTime из шаблона" || bad "total/expiry неверны"
[ "$(printf '%s' "$_prs" | jq -r '.id // "none"')" = "none" ] && [ "$(printf '%s' "$_prs" | jq -r '.clientStats // "none"')" = "none" ] && [ "$(printf '%s' "$_prs" | jq -r '.tag // "none"')" = "none" ] && ok "id/clientStats/tag срезаны" || bad "панель-поля не срезаны: $_prs"
[ "$(printf '%s' "$_prs" | jq -r '.up')" = "0" ] && [ "$(printf '%s' "$_prs" | jq -r '.streamSettings|fromjson|.network')" = "ws" ] && ok "up=0, streamSettings строка" || bad "up/stream неверны"
unset FAKE_TEMPLATES

echo
[ "$FAILED" = 0 ] && { echo "ВСЕ ТЕСТЫ ПРОЙДЕНЫ"; exit 0; } || { echo "ЕСТЬ ПАДЕНИЯ"; exit 1; }
