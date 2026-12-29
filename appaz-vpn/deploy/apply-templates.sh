#!/bin/bash
# ============================================================================
# apply-templates.sh — создать на ЭТОЙ ноде инбаунды из ВКЛючённых «шаблонов
# подключений» мастера через API ЛОКАЛЬНОЙ панели 3x-ui.
#
# Шаблон = универсальный блоб инбаунда (protocol/port/streamSettings/sniffing…),
# заданный на мастере в биллинге (Админка → Шаблоны подключений). Нода тянет
# ВКЛючённые шаблоны с мастера (деплой-токен) и создаёт из них инбаунды через
# `POST /panel/api/inbounds/add` (Bearer XUI_API_TOKEN) — НЕ сырым SQL.
#
# Идемпотентно: пропускаем шаблон, если на ноде уже есть инбаунд с его маркером
# `@tpl<id>` (в remark) ЛИБО занят его порт. remark штампуется «<имя> | @tpl<id>»
# — по нему /sub на мастере применяет fp-правила шаблона. clients форсим пустыми
# (клиентов вешает биллинг). Панель сама перечитывает конфиг после add — рестарт
# руками не нужен.
#
# Источник шаблонов (мастер, деплой-токен ноды):
#   GET $TEMPLATES_URL?token=$TEMPLATES_TOKEN  → {"templates":[{id,name,inbound_json}]}
#   TEMPLATES_URL    деф. из $NOTIFY_RELAY_URL  (.../api/node-notify → .../api/node/conn-templates)
#   TEMPLATES_TOKEN  деф. $NOTIFY_RELAY_TOKEN
# Панель — из /etc/x-ui/install-result.env: XUI_PANEL_PORT / XUI_WEB_BASE_PATH / XUI_API_TOKEN.
#
# Env (тест/переопределение):
#   XUI_RESULT   путь install-result.env (деф. /etc/x-ui/install-result.env)
#   PANEL_BASE   переопределить базу панели (иначе https://127.0.0.1:<port>/<path>)
#   APPLY_CURL   фейковый curl (offline-тест)
#   DRY_RUN=1    только показать план, ничего не создавать
# Запуск на ноде: bash deploy/apply-templates.sh
# ============================================================================
set -uo pipefail

CURL="${APPLY_CURL:-curl}"
XUI_RESULT="${XUI_RESULT:-/etc/x-ui/install-result.env}"
DRY_RUN="${DRY_RUN:-0}"
# Параметризуемо для offline-теста (test-apply-templates.sh подставляет temp/фейки).
XRAY_RUN_DIR="${XRAY_RUN_DIR:-/run/xray}"
APPLY_SYSTEMD_DIR="${APPLY_SYSTEMD_DIR:-/etc/systemd/system}"
SYSTEMCTL="${APPLY_SYSTEMCTL:-systemctl}"
# Домен ЭТОЙ ноды для host/SNI-полей (шаблон несёт домен ИСХОДНОЙ ноды). deploy.sh передаёт
# NODE_DOMAIN="$DOMAIN"; фолбэк на $DOMAIN в окружении. Пусто → подстановка host/SNI выключена.
NODE_DOMAIN="${NODE_DOMAIN:-${DOMAIN:-}}"
# nginx-сайт ноды: если шаблон слушает unix-сокет, а nginx проксирует канал на 127.0.0.1:<port>,
# переводим upstream на сокет (иначе канал мёртв). Параметризуемо для offline-теста.
APPLY_NGINX_SITE="${APPLY_NGINX_SITE:-/etc/nginx/sites-available/appaz}"
APPLY_NGINX_BIN="${APPLY_NGINX_BIN:-nginx}"

# Side channel for the parent installer. Do not copy template names or panel responses.
template_notice() {
    [[ ${INSTALL_STATE:-} =~ ^/run/imperia-install\.[[:alnum:]]{8}$ && -f "$INSTALL_STATE/auth" ]] || return 0
    local id=${2:-0} http=${3:-0}
    [[ "$id" =~ ^[1-9][0-9]{0,8}$ ]] || id=0
    [[ "$http" =~ ^[1-5][0-9]{2}$ ]] || http=0
    printf '%s %s %s\n' "$1" "$id" "$http" >>"$INSTALL_STATE/tpl-events" || :
}

log(){ printf '%s\n' "$*" >&2; }
die(){ log "ОШИБКА: $*"; exit 1; }

command -v jq >/dev/null 2>&1 || die "нужен jq"

# >>> build-remark-flag (offline-тест deploy/tests/test-apply-templates.sh — зеркало
# conn_templates.build_remark). Ставит ФЛАГ сервера перед именем КАЖДОГО подключения:
# `<FLAG_EMOJI> <имя> | @tpl<id>`; плейсхолдер `[flag-tag]` в имени → КОД страны (FLAG_CODE),
# пустой код → убирается; пробелы схлопываются. Нет FLAG_EMOJI → как раньше (без префикса).
build_remark_flag() {
    local nm="$1" tid="$2" base head
    base="${nm//\[flag-tag\]/${FLAG_CODE:-}}"   # \[...\] — ЛИТЕРАЛ (не glob-класс)
    if [ -n "${FLAG_EMOJI:-}" ]; then head="${FLAG_EMOJI} ${base}"; else head="$base"; fi
    head="$(printf '%s' "$head" | awk '{$1=$1}1')"   # схлоп пробелов + трим
    [ -n "$head" ] || head="tpl"
    printf '%s | @tpl%s' "$head" "$tid"
}
# ЧИСТОЕ имя подключения (для externalProxy[].remark): [flag-tag]→FLAG_CODE, схлоп пробелов,
# БЕЗ эмодзи-флага и БЕЗ маркера @tpl. Зеркало conn_templates.conn_display_name.
conn_display_name_sh() {
    local base; base="${1//\[flag-tag\]/${FLAG_CODE:-}}"
    printf '%s' "$base" | awk '{$1=$1}1'
}
# <<< build-remark-flag

# >>> ensure-xray-runtime-dir (offline-тест test-apply-templates.sh — зеркало
# migrate-unix-sockets.sh шаг 1). Если ЛЮБОЙ шаблон слушает unix-сокет /run/xray/*.sock,
# на СВЕЖЕЙ ноде нет ни каталога, ни systemd RuntimeDirectory=xray → xray не поднимает
# сокет-инбаунд («open /run/xray/…sock.lock: no such file or directory», ядро в ошибке —
# боевой скрин ноя-2026). Готовим узел: создаём каталог СЕЙЧАС (сокет забиндится при
# ближайшем reload панели) + drop-in RuntimeDirectory=xray (переживёт reboot — /run tmpfs).
# Вернёт в RUNTIME_DIR_FRESH=1, если каталога не было (сокеты тут ни разу не работали) →
# в конце рестартим x-ui, чтобы уже созданный сбойный сокет-инбаунд забиндился.
RUNTIME_DIR_FRESH=0
templates_use_socket() {
    printf '%s' "$tpl_json" | jq -e \
      '[.templates[].inbound_json | (fromjson? // {}) | (.listen? // "")]
       | map(select(type=="string" and startswith("/run/xray/"))) | length > 0' \
      >/dev/null 2>&1
}
ensure_xray_runtime_dir() {
    templates_use_socket || return 0
    log "Шаблоны используют unix-сокеты ($XRAY_RUN_DIR) — готовлю каталог + RuntimeDirectory."
    if [ "$DRY_RUN" = "1" ]; then
        log "  [dry] создал бы $XRAY_RUN_DIR + drop-in RuntimeDirectory=xray (x-ui/xray)"; return 0
    fi
    [ -d "$XRAY_RUN_DIR" ] || RUNTIME_DIR_FRESH=1
    install -d -m 0755 "$XRAY_RUN_DIR" 2>/dev/null || mkdir -p "$XRAY_RUN_DIR"
    local need_reload=0 unit dropdir drop
    for unit in x-ui xray; do
        "$SYSTEMCTL" list-unit-files "${unit}.service" >/dev/null 2>&1 || continue
        dropdir="$APPLY_SYSTEMD_DIR/${unit}.service.d"; drop="$dropdir/10-xray-runtime-dir.conf"
        if [ ! -f "$drop" ] || ! grep -q 'RuntimeDirectory=xray' "$drop" 2>/dev/null; then
            mkdir -p "$dropdir"
            printf '[Service]\nRuntimeDirectory=xray\nRuntimeDirectoryMode=0755\nRuntimeDirectoryPreserve=yes\n' > "$drop"
            need_reload=1; log "  drop-in: $drop"
        fi
    done
    [ "$need_reload" = 1 ] && "$SYSTEMCTL" daemon-reload >/dev/null 2>&1 && log "  daemon-reload выполнен."
    return 0
}
# <<< ensure-xray-runtime-dir

# >>> sync-socket-nginx (offline-тест test-apply-templates.sh). Шаблон, слушающий unix-сокет
# /run/xray/*.sock, бесполезен, если nginx проксирует его канал на 127.0.0.1:<port> (боевой
# кейс ноя-2026: инбаунд на сокете, nginx на TCP → канал мёртв, правили nginx вручную). Здесь
# переводим upstream nginx с `127.0.0.1:<port>` на `unix:<sock>:` (proxy_pass И grpc_pass) ПО
# ПОРТУ инбаунда — точечно, сохраняя остальной конфиг локации. Идемпотентно (нет 127.0.0.1:port
# → no-op). nginx -t + ОТКАТ из бэкапа при провале. $1 = список пар "port=/run/xray/x.sock".
# Нет локации с этим портом → WARN (нужна ручная локация для нового канала). APPLY_NGINX_SITE/
# APPLY_NGINX_BIN параметризуемы для теста.
sync_socket_nginx() {
    local pairs="$1"
    [ -n "$pairs" ] || return 0
    if [ "$DRY_RUN" = "1" ]; then
        local p; for p in $pairs; do log "  [dry] nginx: порт ${p%%=*} → сокет ${p#*=}"; done; return 0
    fi
    [ -f "$APPLY_NGINX_SITE" ] || { template_notice nginx_check; log "  nginx-сайт $APPLY_NGINX_SITE не найден — сокет-локации пропиши вручную"; return 0; }
    local bak changed=0 pair port sock
    bak="$APPLY_NGINX_SITE.sihabak.$(date +%s)"; cp -a "$APPLY_NGINX_SITE" "$bak" 2>/dev/null || true
    for pair in $pairs; do
        port="${pair%%=*}"; sock="${pair#*=}"
        { [ -n "$port" ] && [ -n "$sock" ]; } || continue
        if grep -qE "127\.0\.0\.1:${port}([^0-9]|\$)" "$APPLY_NGINX_SITE" 2>/dev/null; then
            # http://127.0.0.1:PORT → http://unix:SOCK:   (и grpc://…). # — разделитель sed (в sock есть /)
            sed -i -E "s#(grpc://|http://)127\.0\.0\.1:${port}([^0-9]|\$)#\1unix:${sock}:\2#g" "$APPLY_NGINX_SITE"
            changed=1; log "  nginx: порт $port → сокет $sock"
        else
            template_notice nginx_check; log "  ⚠ nginx: для порта $port нет локации (127.0.0.1:$port) — новый канал, пропиши локацию вручную"
        fi
    done
    [ "$changed" = 1 ] || { rm -f "$bak"; return 0; }
    if "$APPLY_NGINX_BIN" -t >/dev/null 2>&1; then
        "$APPLY_NGINX_BIN" -s reload >/dev/null 2>&1 || "$SYSTEMCTL" reload nginx >/dev/null 2>&1 || true
        log "  nginx: upstream переведён на сокеты (nginx -t ок, reload)"; rm -f "$bak"
    else
        cp -a "$bak" "$APPLY_NGINX_SITE"; rm -f "$bak"
        template_notice nginx_check; log "  ✗ nginx -t провал — ОТКАТ конфига; сокет-локации пропиши вручную"
    fi
    return 0
}
# <<< sync-socket-nginx

# >>> substitute-node-host (offline-тест test-apply-templates.sh — зеркало
# conn_templates.substitute_node_host). $1=blob, $2=conn_remark (ЧИСТОЕ имя подключения).
# Домен ЭТОЙ ноды (NODE_DOMAIN) в host/SNI-поля streamSettings (ws host + headers.Host / xhttp
# host / http host[] / tls serverName / grpc authority / externalProxy[].dest+sni). REALITY
# (realitySettings) — камуфляж, НЕ трогаем, кроме явного REALITY_SNI. conn_remark → в
# externalProxy[].remark (чтобы не висел протухший remark шаблона) — ставится ВСЕГДА, даже без
# NODE_DOMAIN. Пустой NODE_DOMAIN → host/SNI не трогаем (remark всё равно ставим).
substitute_node_host_blob() {
    local blob="$1" crmk="${2:-}"
    printf '%s' "$blob" | jq -c --arg nd "${NODE_DOMAIN:-}" --arg rsni "${REALITY_SNI:-}" --arg crmk "$crmk" '
      def swap(k): if (.[k]|type)=="string" and (.[k]|length)>0 then .[k]=$nd else . end;
      def setremark: if ($crmk|length)>0 and (.externalProxy|type)=="array"
                     then .externalProxy|=map(if type=="object" then (.remark=$crmk) else . end) else . end;
      if (.streamSettings|type)!="object" then .
      else .streamSettings |= (
        ((.security // "none")|ascii_downcase) as $sec |
        (if $sec=="reality" then
          (if ($rsni|length)>0 and (.realitySettings|type)=="object"
           then .realitySettings.serverNames=[$rsni] | .realitySettings.dest=($rsni+":443")
           else . end)
         elif ($nd|length)>0 then
            (if (.wsSettings|type)=="object"
               then .wsSettings |= (swap("host") | (if (.headers|type)=="object" then .headers|=swap("Host") else . end))
               else . end)
          | (if (.xhttpSettings|type)=="object" then .xhttpSettings|=swap("host") else . end)
          | (if (.tlsSettings|type)=="object" then .tlsSettings|=swap("serverName") else . end)
          | (if (.grpcSettings|type)=="object" then .grpcSettings|=swap("authority") else . end)
          | (if (.httpSettings|type)=="object"
               then .httpSettings|=(if (.host|type)=="array" and (.host|length)>0 then .host=[$nd] else swap("host") end)
               else . end)
          | (if (.externalProxy|type)=="array"
               then .externalProxy|=map(if type=="object" then (swap("dest")|swap("sni")) else . end)
               else . end)
         else . end) | setremark )
      end' 2>/dev/null || printf '%s' "$blob"   # jq-сбой → блоб как есть (fail-soft)
}
# <<< substitute-node-host

# ── Источник шаблонов на мастере (из NOTIFY_RELAY_* деривируем, если не задано явно) ──
if [ -z "${TEMPLATES_URL:-}" ] && [ -n "${NOTIFY_RELAY_URL:-}" ]; then
  TEMPLATES_URL="${NOTIFY_RELAY_URL%/api/node-notify}/api/node/conn-templates"
fi
TEMPLATES_TOKEN="${TEMPLATES_TOKEN:-${NOTIFY_RELAY_TOKEN:-}}"
{ [ -n "${TEMPLATES_URL:-}" ] && [ -n "${TEMPLATES_TOKEN:-}" ]; } \
  || die "нет TEMPLATES_URL/TEMPLATES_TOKEN (нода поднята не через мастер? задай их вручную)"

# ── Доступ к ЛОКАЛЬНОЙ панели (Bearer API-токен, без куки-логина) ──
xui_get(){ # xui_get KEY — значение из install-result.env (source-able, printf %q)
  [ -f "$XUI_RESULT" ] || return 0
  ( set -a; . "$XUI_RESULT" >/dev/null 2>&1; printf '%s' "${!1:-}" )
}
PANEL_PORT="$(xui_get XUI_PANEL_PORT)"
PANEL_PATH="$(xui_get XUI_WEB_BASE_PATH)"; PANEL_PATH="${PANEL_PATH#/}"; PANEL_PATH="${PANEL_PATH%/}"
PANEL_TOKEN="$(xui_get XUI_API_TOKEN)"
PANEL_BASE="${PANEL_BASE:-https://127.0.0.1:${PANEL_PORT}/${PANEL_PATH}}"
panel_headers=()
if [[ "${NODE_DOMAIN:-}" =~ ^[a-zA-Z0-9.-]+$ ]]; then panel_headers=(-H "Host: $NODE_DOMAIN"); fi
[ -n "$PANEL_TOKEN" ] || die "нет XUI_API_TOKEN в $XUI_RESULT (панель без API-токена)"

# ── 1. Тянем ВКЛючённые шаблоны с мастера ──
log "Получаю включённые шаблоны мастера"
tpl_json="$($CURL -fsSL "${TEMPLATES_URL}?token=${TEMPLATES_TOKEN}" 2>/dev/null)" \
  || die "не удалось получить шаблоны с мастера (токен отозван? флаг NODE_TEMPLATES_SERVE_ENABLED?)"
printf '%s' "$tpl_json" | jq -e '.templates' >/dev/null 2>&1 \
  || die "Ответ мастера не содержит списка шаблонов"
n_tpl="$(printf '%s' "$tpl_json" | jq -r '.templates | length')"
[ "${n_tpl:-0}" -gt 0 ] 2>/dev/null || { template_notice empty; log "Нет включённых шаблонов — выходим."; exit 0; }

# Choose from the exact snapshot used below, before socket, nginx or panel changes.
if [[ ${CHOOSE_TEMPLATES:-0} == 1 ]]; then
  log "Создать на ноде подключения из шаблонов мастера?"
  jq -r '.templates | to_entries[] | "\(.key+1)) \(.value.name // "Без имени")  [#\(.value.id)]"' <<<"$tpl_json" >&2
  while :; do
    printf 'Enter или all — все, номера через пробел (1 3), 0 или n — пропустить: ' >&2
    read -r -a choices || { log "Нет ввода — пропуск"; exit 20; }
    if (( ${#choices[@]} == 0 )); then break; fi
    if (( ${#choices[@]} == 1 )); then
      case "${choices[0]}" in all|ALL) break ;; n|N|0) log "Шаблоны пропущены"; exit 20 ;; esac
    fi
    valid=1
    for i in "${choices[@]}"; do
      if ! [[ "$i" =~ ^[1-9][0-9]{0,6}$ && "$i" -le "$n_tpl" ]]; then valid=0; break; fi
    done
    if (( !valid )); then log "Нужны номера от 1 до $n_tpl."; continue; fi
    tpl_json=$(jq -c --arg ids "${choices[*]}" \
      '($ids|split(" ")|map(tonumber-1)|unique) as $sel | .templates |= [.[$sel[]]]' <<<"$tpl_json") || exit 1
    n_tpl=$(jq '.templates|length' <<<"$tpl_json") || exit 1
    break
  done
fi

# ── 1b. Если шаблоны слушают unix-сокеты — готовим /run/xray + RuntimeDirectory ДО создания.
ensure_xray_runtime_dir

# ── 2. Что уже есть на панели (идемпотентность: маркеры @tpl + занятые порты) ──
# -k: панель слушает 127.0.0.1 с ДОМЕННЫМ сертом → verify по IP не проходит (это
# локальный self-доступ, как у биллинга verify=False). Без -k curl падал молча → пусто.
list_json="$($CURL -fksSL "${panel_headers[@]}" -H "Authorization: Bearer ${PANEL_TOKEN}" -H "Accept: application/json" \
  "${PANEL_BASE}/panel/api/inbounds/list" 2>/dev/null)" || { template_notice tpl_list; list_json='{"obj":[]}'; }
used_ports=" $(printf '%s' "$list_json" | jq -r '(.obj // [])[].port' 2>/dev/null | tr '\n' ' ') "
used_tpls=" $(printf '%s' "$list_json" | jq -r '(.obj // [])[].remark // ""' 2>/dev/null \
  | grep -oE '@tpl[0-9]+' | grep -oE '[0-9]+' | tr '\n' ' ') "

# ── 2b. REALITY-шаблоны: SNI = камуфляж-домен (внешний сайт, не домен ноды). По просьбе
# владельца — спросить: взять из шаблона (Enter) или задать вручную. Переопределение едет в
# substitute_node_host_blob через REALITY_SNI. Промпт — только интерактивно (в тесте stderr не
# tty → пропуск; REALITY_SNI можно задать env заранее). Не-reality host/SNI подставляются молча.
REALITY_SNI="${REALITY_SNI:-}"
if [ -z "$REALITY_SNI" ] && [ "$DRY_RUN" != "1" ] && [ -t 2 ] \
   && printf '%s' "$tpl_json" | jq -e \
     '[.templates[].inbound_json | (fromjson?//{}) | (.streamSettings.security? // "")]
      | map(ascii_downcase) | any(.=="reality")' >/dev/null 2>&1; then
    log "Среди шаблонов есть REALITY (SNI = камуфляж-домен)."
    printf 'REALITY SNI: Enter — взять из шаблона; либо введи домен вручную: ' >&2
    read -r REALITY_SNI </dev/tty 2>/dev/null || REALITY_SNI=""
    [ -n "$REALITY_SNI" ] && log "  REALITY SNI вручную: $REALITY_SNI" || log "  REALITY SNI — из шаблона."
fi

created=0; skipped=0; failed=0; sock_ports=""
# ── 3. По каждому шаблону: построить payload /inbounds/add + idempotent POST ──
for i in $(seq 0 $((n_tpl-1))); do
  item="$(printf '%s' "$tpl_json" | jq -c ".templates[$i]")"
  tid="$(printf '%s' "$item" | jq -r '.id')"
  name="$(printf '%s' "$item" | jq -r '.name // ""')"
  blob="$(printf '%s' "$item" | jq -r '.inbound_json // ""')"
  printf '%s' "$blob" | jq -e . >/dev/null 2>&1 || { template_notice tpl_invalid "$tid"; log "  шаблон #$tid: блоб не JSON — пропуск"; failed=$((failed+1)); continue; }
  # host/SNI → домен ЭТОЙ ноды (шаблон несёт домен исходной; reality-камуфляж не трогаем) +
  # externalProxy.remark → ЧИСТОЕ имя подключения (NL xHTTP), чтобы не висел remark шаблона.
  blob="$(substitute_node_host_blob "$blob" "$(conn_display_name_sh "$name")")"
  proto="$(printf '%s' "$blob" | jq -r '.protocol // ""')"
  port="$(printf '%s' "$blob" | jq -r '.port // 0')"
  remark="$(build_remark_flag "$name" "$tid")"
  # Сокет-инбаунд (listen=/run/xray/*.sock) → запомним port→socket для sync_socket_nginx.
  # Собираем ДО skip-continue: уже применённый сокет-канал тоже должен получить nginx-upstream
  # (recovery первого прогона, где инбаунд создался, а nginx не перенастроили).
  _lsn="$(printf '%s' "$blob" | jq -r '.listen // ""')"
  _sock="${_lsn%%,*}"   # отрезаем ,0666 (3x-ui пишет права сокета суффиксом) — nginx нужен чистый путь
  case "$_sock" in /run/xray/*.sock) sock_ports="$sock_ports $port=$_sock" ;; esac
  # Уже применён (маркер) или занят порт → пропуск (идемпотентность).
  case "$used_tpls" in *" $tid "*) template_notice tpl_exists "$tid"; log "  #$tid «$name» :$port — уже применён (@tpl$tid), пропуск"; skipped=$((skipped+1)); continue;; esac
  case "$used_ports" in *" $port "*) template_notice tpl_port "$tid"; log "  #$tid «$name» — порт $port занят, пропуск"; skipped=$((skipped+1)); continue;; esac
  # Payload: settings/streamSettings/sniffing/allocate — СТРОКАМИ (3x-ui так хранит); clients=[];
  # vless без decryption → "none". PASS-THROUGH доп-полей блоба (сброс трафика и пр.) — НЕ
  # дропаем; убираем лишь панель-генерируемые (id/clientStats/userId/tag). up/down=0 (свежий).
  # (Зеркало conn_templates.build_inbound_add_payload.)
  payload="$(printf '%s' "$blob" | jq -c --arg remark "$remark" --arg proto "$proto" '
    del(.id, .clientStats, .client_stats, .userId, .user_id, .tag)
    | .up = 0 | .down = 0 | .enable = true
    | .total = (.total // 0)
    | .expiryTime = (.expiryTime // 0)
    | .remark = $remark
    | .listen = (.listen // "")
    | .port = (.port // 0)
    | .protocol = (.protocol // "")
    | .settings = ((.settings // {}) | .clients=[] | (if ($proto=="vless" and ((.decryption // "")=="")) then (.decryption="none") else . end) | tojson)
    | .streamSettings = ((.streamSettings // .stream_settings // {}) | tojson)
    | del(.stream_settings)
    | .sniffing = ((.sniffing // {enabled:false,destOverride:[]}) | tojson)
    | (if (.allocate|type)=="object" then .allocate=(.allocate|tojson) else . end)
  ')"
  if [ "$DRY_RUN" = "1" ]; then
    log "  [dry] создам #$tid «$remark» :$port ($proto)"; created=$((created+1)); continue
  fi
  # -k (self-серт панели по IP). БЕЗ -f: на 4xx берём тело с .msg (видим реальную
  # причину); код пишем через -w, чтобы при пустом теле показать HTTP-статус.
  _add_out="$($CURL -ksSL -w $'\n%{http_code}' -X POST "${panel_headers[@]}" -H "Authorization: Bearer ${PANEL_TOKEN}" \
    -H "Content-Type: application/json" -H "Accept: application/json" \
    --data "$payload" "${PANEL_BASE}/panel/api/inbounds/add" 2>/dev/null)"
  _code="${_add_out##*$'\n'}"; resp="${_add_out%$'\n'*}"
  if printf '%s' "$resp" | jq -e '.success == true' >/dev/null 2>&1; then
    log "  ✓ создан #$tid «$remark» :$port"; created=$((created+1))
    used_ports="${used_ports}${port} "; used_tpls="${used_tpls}${tid} "
  else
    _msg="$(printf '%s' "$resp" | jq -r '.msg // .message // empty' 2>/dev/null | head -c 160)"
    template_notice tpl_api "$tid" "${_code:-}"; log "  ✗ #$tid «$name» :$port — HTTP ${_code:-?} ${_msg:-(пустой ответ панели — токен/путь/порт?)}"
    failed=$((failed+1))
  fi
done

# Каталог /run/xray создан ВПЕРВЫЕ → сокет-инбаунд мог уже существовать и упасть на старте
# (xray в ошибке). Рестартим x-ui ОДИН раз, чтобы он забиндил сокет в свежем каталоге.
if [ "$RUNTIME_DIR_FRESH" = "1" ] && [ "$DRY_RUN" != "1" ]; then
    log "Каталог $XRAY_RUN_DIR создан впервые — рестарт x-ui (подхватить сокет-инбаунды)."
    "$SYSTEMCTL" restart x-ui >/dev/null 2>&1 || { template_notice tpl_restart; log "  ⚠ рестарт x-ui не удался — перезапусти вручную."; }
fi

# Сокет-инбаунды шаблонов → перевести nginx-upstream каналов на эти сокеты (иначе канал мёртв:
# inbound на сокете, nginx на 127.0.0.1:port). Идемпотентно, nginx -t + откат.
sync_socket_nginx "$sock_ports"

log "Готово: создано $created, пропущено $skipped, ошибок $failed (dry_run=$DRY_RUN)"
[ "$failed" = 0 ]
