#!/bin/bash
# ============================================================================
# node-agent.sh — forced-command обёртка для бэкенда (M4 SSH-оркестрация нод).
#
# Бэкенд-ключ в ~/.ssh/authorized_keys ноды привязан к ЭТОМУ скрипту:
#   command="/opt/vpn-billing/appaz-vpn/deploy/node-agent.sh",no-pty,\
#   no-port-forwarding,no-X11-forwarding,no-agent-forwarding ssh-ed25519 AAAA… backend@siha
# Тогда ключ умеет запускать ТОЛЬКО этот скрипт; сама операция приходит в
# $SSH_ORIGINAL_COMMAND (напр. "migrate-sockets --only=10005"). Мы её парсим,
# проверяем по whitelist и зовём готовые deploy/-скрипты. Сырую команду НЕ
# eval'им — это и есть смысл forced-command (least privilege).
#
# Глаголы (whitelist):
#   ping                         — health
#   status                       — read-only: host/ips/сокеты/xray-листенеры (JSON)
#   fw-status                    — read-only: ufw статус
#   audit-ssh                    — read-only: эффективный sshd -T (passwordauth/root/port)
#                                  + конкуренты PasswordAuthentication yes (first-wins)
#   harden-ssh [<b64 {dry_run}>] → реально отключить вход по паролю (нейтрализовать
#                                  конкурирующий yes + cloud-init off + sshd -t + sshd -T);
#                                  анти-локаут: нет ключа → не отключаем
#   migrate-sockets [flags]      → migrate-unix-sockets.sh (сокеты)
#   relay-add-origin <IP>        → добавить origin-IP в fast-путь (DNAT/Vision)
#   relay-del-origin <IP>        → убрать origin-IP из fast-пути
#   create-inbound <b64json>     → создать инбаунд в 3x-ui (M3)
#   origin-add-exit <b64json> [--no-restart]
#                                → на origin: инбаунд+routing+Vision-outbound (M4);
#                                  --no-restart = НЕ рестартить x-ui (батч, см. restart-xui)
#   origin-del-exit <b64json> [--no-restart]
#                                → СНЯТЬ связь origin↔exit: удалить from-cdn инбаунд
#                                  (remark «| #<exit_id>») + outbound/routing to-exit-<id>;
#                                  {exit_id}; обратка origin-add-exit (чистка стейла)
#   restart-xui                  → рестарт x-ui (ОДИН финальный рестарт батча link_origin)
#   dump-config                  → read-only: эталоны конфига для клонирования (M4)
#   sync-from-cdn <b64json>      → перезаписать stream_settings ВСЕХ from-cdn инбаундов
#                                  нода-частью CDN-шаблона (сохраняя path каждого);
#                                  {node_stream,dry_run}; Фаза 2 шаблонов обхода
#   set-sub-proxy <b64json>      → location /<SUB_PATH>/ на origin → proxy на мастер
#                                  (Часть 2, подписка через CDN); {sub_path,master,
#                                  dry_run,remove}; сниппет+include, nginx -t+откат
#   set-panel-proxy <b64json>    → location /<proxy_path>/ на 443 → ЛОКАЛЬНАЯ панель
#                                  3x-ui (127.0.0.1:<webPort>); panel-over-443, мастер
#                                  ходит к панели надёжным 443 вместо фильтруемого
#                                  панель-порта; {proxy_path,allow_ip?,dry_run,remove}
#   list-ips                     → read-only: IP ноды для мульти-IP finalize (ips/taken/
#                                  free/nginx_ip/egress) — что доступно под вход/выход
#   set-ingress-ip <b64json>     → привязать nginx к IP (ВХОД) неинтерактивно
#                                  (bind-nginx-ip.sh HTTP_IP=<ip>); {ip,dry_run}
#   set-egress-ip <b64json>      → единый ВЫХОДНОЙ IP (set-egress-ip.sh EGRESS=<ip>,
#                                  src у default-route); {ip,dry_run}
#   egress-gw <b64json>          → НА БЕКЕ: IPIP-шлюз egress (принять туннель + MASQUERADE +
#                                  ufw-lockdown); {peer_ip,tun_name,tun_local,tun_remote,ssh_ports?,dry_run?,remove?}
#   egress-via <b64json>         → НА EXIT: egress клиентов → IPIP → бек (connmark+policy-route);
#                                  {peer_ip,tun_name,tun_local,tun_remote,table_id?,fwmark?,dry_run?,remove?}
#
# Ответ — ОДНОЙ JSON-строкой в stdout; exit 0 = ok.
# ENV (для тестов переопределяемы): SCRIPT_DIR, AGENT_LOG, AGENT_LOCK, ORIGINS_FILE.
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"

SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_DIR="${SCRIPT_DIR:-$SELF}"                       # где лежат migrate-*/enable-*
AGENT_LOG="${AGENT_LOG:-/var/log/appaz-node-agent.log}"
AGENT_LOCK="${AGENT_LOCK:-/run/appaz-node-agent.lock}"
ORIGINS_FILE="${ORIGINS_FILE:-/etc/appaz/fastpath-origins.conf}"

# ── JSON-эмиттер (плоский; экранируем \ и ", убираем ANSI + управляющие байты) ─
# migrate-unix-sockets.sh / enable-exit-relay.sh печатают ЦВЕТНОЙ вывод
# (\033[..m). Их tail попадает в поле "tail" эмита; сырой байт ESC (0x1b) — как и
# любой C0-контрол (0x00-0x1f) — внутри JSON-строки НЕВАЛИДЕН → бэкенд
# (core/node_ssh.parse_result → json.loads) отвечает "unparseable" и весь шаг
# make-exit/link-origin падает. Поэтому json_esc СНАЧАЛА снимает ANSI-CSI и
# заменяет управляющие байты (0x00-0x1f, 0x7f) на пробел, ПОТОМ экранирует \ и ".
# tr работает по байтам → UTF-8 (кириллица, >0x7f) не задет. Это единая точка,
# через которую проходят все строковые значения эмита.
json_esc(){
  local s
  s=$(printf '%s' "$1" | sed -E 's/\x1b\[[0-9;?]*[A-Za-z]//g' | tr '\000-\037\177' ' ')
  s="${s//\\/\\\\}"; s="${s//\"/\\\"}"
  printf '%s' "$s"
}
emit(){ # emit <ok:true|false> <verb> <msg> [extra-json-fields]
  printf '{"ok":%s,"verb":"%s","msg":"%s"%s}\n' \
    "$1" "$(json_esc "$2")" "$(json_esc "$3")" "${4:+,$4}"
}

audit(){ # audit <verb> <raw> <result>
  local src="${SSH_CONNECTION:-}"; src="${src%% *}"
  printf '%s src=%s verb=%q raw=%q result=%q\n' \
    "$(date -u +%FT%TZ)" "${src:-local}" "${1:-}" "${2:-}" "${3:-}" \
    >>"$AGENT_LOG" 2>/dev/null || true
}

is_ipv4(){ local o IFS=.; [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1; for o in $1; do [ "$o" -le 255 ] 2>/dev/null || return 1; done; return 0; }

# ── Релей на БЕК по egress-ключу (мастер→exit→бек) ───────────────────────────
# Host-key НЕ пинним: бек жертвенный/переустанавливаемый → ключ меняется (accept-new
# отверг бы изменённый → «Host key verification failed»). Авторизация — egress-КЛЮЧ
# (клиентский) + forced-command на беке. LogLevel=ERROR гасит known-hosts-варнинг.
bek_ssh_run(){ # $1=host $2=port $3=remote-cmd → stdout=вывод(2>&1), rc=код
  local egk="${EGRESS_KEY_FILE:-/etc/siha/egress_key}"
  "${EGRESS_SSH_BIN:-ssh}" -i "$egk" -p "$2" -o StrictHostKeyChecking=no \
    -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=15 \
    -o BatchMode=yes "root@$1" "$3" 2>&1
}
# Из вывода бека взять ИМЕННО JSON-строку ответа (emit — последняя {…} строка): ssh мог
# досыпать stderr-шум ПЕРЕД JSON, нельзя парсить весь блоб.
bek_json(){ printf '%s' "$1" | grep -E '^[[:space:]]*\{.*\}[[:space:]]*$' | tail -n1; }

LOCKED=0
acquire_lock(){
  [ "$LOCKED" = 1 ] && return 0
  exec 9>"$AGENT_LOCK" 2>/dev/null || return 0     # нет доступа к локу — не блокируемся
  flock -w 120 9 || { emit false "$VERB" "busy (lock timeout)"; audit "$VERB" "$RAW" busy; exit 1; }
  LOCKED=1
}

# ── Мульти-IP: edge-блок должен слушать на КОНКРЕТНЫХ IP ноды ──────────────────
# bind-nginx-ip.sh на мульти-IP ноде заменяет `listen 0.0.0.0:443` базового nginx
# на `listen <HTTP-IP>:443` (иначе xray не поднимет REALITY/Hysteria на своих
# <IP>:443 → xray-core падает целиком). Тогда ОБЩИЙ `listen 443 ssl;` edge-блока
# попадает в ДРУГОЙ сокет, чем маскировка, и для коннекта на <HTTP-IP>:443 nginx
# берёт server-блоки именно того сокета → SNI edge-домена обслуживает
# маскировочный default_server (чужой серт, `no SAN match`). Фикс: edge-блок тоже
# слушает на этих же конкретных IP — его `server_name <домен>` тогда выигрывает у
# default_server. Одно-IP нода (wildcard `listen 443`) → спец-IP НЕ находятся →
# блок НЕ трогаем (поведение прежнее). Чистый `edge_rewrite_listen` — тест=бой.
edge_detect_listen_ips(){  # → через пробел IPv4, на которых базовый nginx слушает :443
  if [ -n "${APPAZ_EDGE_LISTEN_IPS+x}" ]; then printf '%s' "$APPAZ_EDGE_LISTEN_IPS"; return 0; fi
  command -v nginx >/dev/null 2>&1 || return 0
  nginx -T 2>/dev/null \
    | grep -oE 'listen[[:space:]]+([0-9]{1,3}\.){3}[0-9]{1,3}:443' \
    | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | sort -u | tr '\n' ' '
}
edge_rewrite_listen(){  # <conf> <IP через пробел> → conf с IP-специфичным listen (чистая)
  local conf="$1" ips="$2" repl="" ip
  [ -n "${ips// /}" ] || { printf '%s' "$conf"; return 0; }   # нет спец-IP (одно-IP нода) → не трогаем
  for ip in $ips; do
    case "$ip" in ""|*[!0-9.]*) continue ;; esac               # только IPv4-символы (защита)
    repl="${repl}    listen ${ip}:443 ssl;"$'\n'
  done
  [ -n "$repl" ] || { printf '%s' "$conf"; return 0; }
  # Заменяем ТОЛЬКО wildcard IPv4-строку `listen 443 ssl;` на per-IP (IPv6 `[::]` не трогаем).
  printf '%s' "$conf" | awk -v repl="$repl" '
    /^[[:space:]]*listen[[:space:]]+443[[:space:]]+ssl;[[:space:]]*$/ { printf "%s", repl; next }
    { print }'
}

# ── Источник команды: $SSH_ORIGINAL_COMMAND (forced-command) либо argv (тест) ──
RAW="${SSH_ORIGINAL_COMMAND:-}"
[ -z "$RAW" ] && [ "$#" -gt 0 ] && RAW="$*"
if [ -z "${RAW// /}" ]; then
  emit false "" "empty command — forced-command: интерактивный доступ запрещён"
  audit "" "" denied-empty; exit 1
fi
read -r -a ARGV <<<"$RAW"
VERB="${ARGV[0]}"
ARGS=("${ARGV[@]:1}")

case "$VERB" in
  ping)
    emit true ping pong "\"host\":\"$(json_esc "$(hostname 2>/dev/null)")\""
    audit ping "$RAW" ok ;;

  status)
    socks=$(ss -xlH 2>/dev/null | grep -c '/run/xray/'); socks=${socks:-0}
    xtcp=$(ss -tlnH 2>/dev/null | grep -c 'xray'); xtcp=${xtcp:-0}
    ips=$(hostname -I 2>/dev/null | sed 's/  */ /g; s/ *$//')
    origin_present=$([ -f "$ORIGINS_FILE" ] && grep -qE '^[[:space:]]*[0-9]' "$ORIGINS_FILE" && echo true || echo false)
    emit true status ok "\"host\":\"$(json_esc "$(hostname 2>/dev/null)")\",\"ips\":\"$(json_esc "$ips")\",\"xray_sockets\":$socks,\"xray_tcp_listen\":$xtcp,\"has_origins\":$origin_present"
    audit status "$RAW" ok ;;

  fw-status)
    st=$(ufw status 2>/dev/null | head -1)
    emit true fw-status ok "\"ufw\":\"$(json_esc "${st:-unknown}")\""
    audit fw-status "$RAW" ok ;;

  dump-config)
    # dump-config — read-only: отдать ЭТАЛОНЫ живого конфига для клонирования
    # бэкендом (M4-rework, stores/node_orchestrator.clone_*). Ничего не меняет,
    # lock не нужен. Форк-специфичные поля (плоский outbound, firefox, testseed/
    # finalmask, форк-поля xhttp) переносятся клоном дословно — тут их не хардкодим.
    #   from_cdn      — xhttp-инбаунд origin с маркером «… | #<id>» (эталон from-cdn);
    #   vision        — VLESS+TCP+TLS+vision инбаунд (эталон Vision для make_exit);
    #   to_exit       — outbound to-exit-* из xray-шаблона (эталон Vision-outbound);
    #   to_exit_addrs — {exit_id: address} всех to-exit-<id> (детект смены домена, clean-exits).
    # Клиенты стрипаем (не тащим device-UUID/email наружу).
    command -v jq >/dev/null 2>&1 || { emit false dump-config "jq не установлен"; audit dump-config "$RAW" no-jq; exit 3; }
    # shellcheck source=/dev/null
    . "$SCRIPT_DIR/lib/xui-db.sh" 2>/dev/null \
      || { emit false dump-config "нет lib/xui-db.sh"; audit dump-config "$RAW" no-lib; exit 3; }
    xui_db_init || { emit false dump-config "БД 3x-ui недоступна"; audit dump-config "$RAW" no-db; exit 3; }
    # Колонки — только существующие в схеме форка (устойчивость: у части форков нет
    # enable/sniffing/allocate/tag → SELECT по несуществующей колонке падает целиком).
    # Сорт по port (гарантированно есть после xui_db_init), НЕ по enable (его может не
    # быть → на postgres from_cdn возвращался null, хотя инбаунд есть).
    _DUMP_COLS="$(db_select_cols inbounds 'settings stream_settings sniffing allocate protocol remark listen port tag')"
    # Клиентов НЕ стрипаем на ноде: билинг и так владеет device-UUID (он их провижнит),
    # канал SSH шифрован, а клон всё равно ставит clients=[]. Так убран хрупкий jq по
    # settings, тип которой у форков разный (text-строка ИЛИ jsonb-объект → row_to_json
    # встраивает по-разному; часть сборок jq/gojq ломали fromjson/del). settings уходит
    # как есть; бэкенд (_as_obj) нормализует строку/объект сам.
    # from_cdn: xhttp-инбаунд с маркером. Матчим по stream_settings (text, LIKE ок).
    fc=$(db_row_json "SELECT $_DUMP_COLS FROM inbounds WHERE protocol='vless' AND stream_settings LIKE '%xhttp%' AND remark LIKE '%| #%' ORDER BY port LIMIT 1")
    # vision: Vision-over-TLS релей (:10443). flow=xtls-rprx-vision матчим через
    # CAST(settings AS TEXT) (портируемо; jsonb LIKE на postgres падает), НО тот же flow
    # у REALITY-инбаундов → исключаем их `NOT LIKE '%reality%'` по stream_settings
    # (у Vision-TLS там только tlsSettings/security:tls, без «reality»). Иначе клон брал
    # REALITY-инбаунд, и тоннель tls-outbound→reality-inbound не поднимался.
    vis=$(db_row_json "SELECT $_DUMP_COLS FROM inbounds WHERE protocol='vless' AND CAST(settings AS TEXT) LIKE '%xtls-rprx-vision%' AND CAST(stream_settings AS TEXT) NOT LIKE '%reality%' ORDER BY port LIMIT 1")
    toex=null; toaddrs='{}'
    if tkey=$(db_find_template_key); then
      tmplraw=$(db_get_setting "$tkey")
      t=$(printf '%s' "$tmplraw" | jq -c 'first((.outbounds // [])[] | select((.tag // "")|startswith("to-exit-")))' 2>/dev/null)
      [ -n "$t" ] && [ "$t" != null ] && toex="$t"
      # to_exit_addrs — пер-exit адрес outbound'а to-exit-<id> ({exit_id: address}):
      # нужен clean-exits для детекта СМЕНЫ домена exit'а (адрес на origin ≠ домен в БД →
      # пере-связать). address = vnext[0].address (mainline) | settings.address (плоский форк).
      ta=$(printf '%s' "$tmplraw" | jq -c '[(.outbounds // [])[]
            | select((.tag // "")|startswith("to-exit-"))
            | {key: ((.tag)[8:]), value: ((.settings.vnext[0].address // .settings.address) // "")}]
            | from_entries' 2>/dev/null)
      [ -n "$ta" ] && [ "$ta" != null ] && toaddrs="$ta"
    fi
    # remarks — все remark инбаундов. link_origin по ним (bypass.parse_conn_marker)
    # определяет уже размеченные exit'ы (маркер «| #<id>») и НЕ дублирует их (напр.
    # рабочий ручной from-cdn). Без этого поля skipped всегда пуст → дубли.
    remarks=$(db_exec "SELECT remark FROM inbounds;" | jq -cRn '[inputs | select(length>0)]' 2>/dev/null)
    [ -z "$remarks" ] && remarks='[]'
    printf '{"ok":true,"verb":"dump-config","msg":"ok","from_cdn":%s,"vision":%s,"to_exit":%s,"to_exit_addrs":%s,"remarks":%s}\n' \
      "${fc:-null}" "${vis:-null}" "$toex" "$toaddrs" "$remarks"
    audit dump-config "$RAW" ok; exit 0 ;;

  migrate-sockets)
    for a in "${ARGS[@]+"${ARGS[@]}"}"; do
      case "$a" in
        --only=*|--revert|--dry-run|--sync-nginx) ;;
        *) emit false migrate-sockets "недопустимый аргумент: $a"; audit migrate-sockets "$RAW" bad-arg; exit 2;;
      esac
    done
    acquire_lock
    out=$(bash "$SCRIPT_DIR/migrate-unix-sockets.sh" "${ARGS[@]+"${ARGS[@]}"}" 2>&1); rc=$?
    tail3=$(printf '%s' "$out" | tail -3 | tr '\n' ';')
    emit "$([ $rc = 0 ] && echo true || echo false)" migrate-sockets "rc=$rc" "\"tail\":\"$(json_esc "$tail3")\""
    audit migrate-sockets "$RAW" "rc=$rc"; exit $rc ;;

  relay-add-origin|relay-del-origin)
    ip="${ARGS[0]:-}"
    is_ipv4 "$ip" || { emit false "$VERB" "плохой IP: $ip"; audit "$VERB" "$RAW" bad-ip; exit 2; }
    acquire_lock
    install -d -m 700 "$(dirname "$ORIGINS_FILE")" 2>/dev/null || true
    touch "$ORIGINS_FILE" 2>/dev/null || true
    if [ "$VERB" = relay-add-origin ]; then
      grep -qxF "$ip" "$ORIGINS_FILE" 2>/dev/null || echo "$ip" >>"$ORIGINS_FILE"
    else
      grep -vxF "$ip" "$ORIGINS_FILE" >"$ORIGINS_FILE.tmp" 2>/dev/null || : >"$ORIGINS_FILE.tmp"
      mv "$ORIGINS_FILE.tmp" "$ORIGINS_FILE"
    fi
    if grep -qE '^[[:space:]]*[0-9]' "$ORIGINS_FILE" 2>/dev/null; then
      out=$(bash "$SCRIPT_DIR/enable-exit-relay.sh" 2>&1); rc=$?
    else
      out=$(bash "$SCRIPT_DIR/enable-exit-relay.sh" --disable 2>&1); rc=$?
    fi
    tail3=$(printf '%s' "$out" | tail -3 | tr '\n' ';')
    emit "$([ $rc = 0 ] && echo true || echo false)" "$VERB" "rc=$rc ip=$ip" "\"tail\":\"$(json_esc "$tail3")\""
    audit "$VERB" "$RAW" "rc=$rc"; exit $rc ;;

  create-inbound)
    # create-inbound <base64(JSON-спека)> — создать инбаунд в БД 3x-ui (M3).
    # Спека строится питоном (stores/node_orchestrator._vision_inbound_spec);
    # здесь только идемпотентный INSERT (db_insert_inbound) + один restart x-ui.
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false create-inbound "нет аргумента (base64 JSON)"; audit create-inbound "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false create-inbound "jq не установлен"; audit create-inbound "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) \
      || { emit false create-inbound "base64 decode fail"; audit create-inbound "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 \
      || { emit false create-inbound "спека не JSON"; audit create-inbound "$RAW" bad-json; exit 2; }
    port=$(jq -r '.port // 0' <<<"$spec")
    # shellcheck source=/dev/null
    . "$SCRIPT_DIR/lib/xui-db.sh" 2>/dev/null \
      || { emit false create-inbound "нет lib/xui-db.sh"; audit create-inbound "$RAW" no-lib; exit 3; }
    xui_db_init || { emit false create-inbound "БД 3x-ui недоступна"; audit create-inbound "$RAW" no-db; exit 3; }
    acquire_lock
    db_insert_inbound "$spec"; rc=$?
    # $XUI_DBTYPE (экспортит xui_db_init) — в вывод/аудит: видно, в КАКУЮ БД писали
    # (sqlite|postgres). Если панель на другом бэкенде — сразу ясно по логам, не гадать.
    case "$rc" in
      2) emit true create-inbound "инбаунд на порту $port уже есть — пропускаю" "\"port\":$port,\"created\":false,\"db\":\"$(json_esc "$XUI_DBTYPE")\""
         audit create-inbound "$RAW" "exists db=$XUI_DBTYPE"; exit 0 ;;
      0) systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1
         emit true create-inbound "инбаунд создан (порт $port)" "\"port\":$port,\"created\":true,\"db\":\"$(json_esc "$XUI_DBTYPE")\""
         audit create-inbound "$RAW" "ok db=$XUI_DBTYPE"; exit 0 ;;
      3) systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1
         emit true create-inbound "инбаунд :$port был скрыт/выключен — исправлен (user_id/enable)" "\"port\":$port,\"created\":false,\"repaired\":true,\"db\":\"$(json_esc "$XUI_DBTYPE")\""
         audit create-inbound "$RAW" "repaired db=$XUI_DBTYPE"; exit 0 ;;
      *) emit false create-inbound "INSERT не удался (порт $port; см. journalctl -u ssh/логи)" "\"port\":$port,\"db\":\"$(json_esc "$XUI_DBTYPE")\""
         audit create-inbound "$RAW" "insert-fail db=$XUI_DBTYPE"; exit 1 ;;
    esac ;;

  unhide-inbounds)
    # unhide-inbounds — сделать ВСЕ инбаунды ноды видимыми в панели 3x-ui. Форк скоупит
    # inbounds/list по user_id токена → инбаунд с чужим user_id СКРЫТ (классический «id 1
    # занят, а в панели пусто»). Выставляем всем user_id как у большинства (= админ-токен).
    # НЕ удаляем (по просьбе владельца — чтобы он сам увидел, что это). Один restart x-ui,
    # только если что-то поправили. read-only, если всё уже видно.
    # shellcheck source=/dev/null
    . "$SCRIPT_DIR/lib/xui-db.sh" 2>/dev/null \
      || { emit false unhide-inbounds "нет lib/xui-db.sh"; audit unhide-inbounds "$RAW" no-lib; exit 3; }
    xui_db_init || { emit false unhide-inbounds "БД 3x-ui недоступна"; audit unhide-inbounds "$RAW" no-db; exit 3; }
    acquire_lock
    out=$(db_unhide_inbounds); uid="${out%% *}"; changed="${out##* }"
    [ -n "$uid" ] || uid=0; [ -n "$changed" ] || changed=0
    if [ "$changed" != 0 ]; then systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1; fi
    emit true unhide-inbounds "видимость инбаундов: user_id=$uid, исправлено $changed" "\"uid\":$uid,\"repaired\":$changed,\"db\":\"$(json_esc "$XUI_DBTYPE")\""
    audit unhide-inbounds "$RAW" "uid=$uid repaired=$changed db=$XUI_DBTYPE"; exit 0 ;;

  origin-add-exit)
    # origin-add-exit <base64(JSON)> — на origin для КОНКРЕТНОГО exit (M4):
    #   1) from-cdn инбаунд (remark «<имя> | #<exit_id>» — join-ключ /sub);
    #   2) Vision-outbound to-exit-<id> + routing в xray-шаблоне (Xray Configs);
    #   3) nginx-локейшн path→127.0.0.1:port (клон проверенного bridge-локейшна).
    # Идемпотентно; ОДИН restart x-ui (инбаунд/шаблон) + reload nginx (локейшн).
    # Спека — node_orchestrator._origin_add_exit_spec.
    # b64 = первый НЕ-флаг аргумент (порядок флага/спеки не важен); --no-restart =
    # отложить restart x-ui (батч link_origin: ОДИН финальный restart-xui, а не N).
    b64=""; no_restart=0
    for a in "${ARGS[@]+"${ARGS[@]}"}"; do
      case "$a" in
        --no-restart) no_restart=1 ;;
        *) [ -z "$b64" ] && b64="$a" ;;
      esac
    done
    [ -n "$b64" ] || { emit false origin-add-exit "нет аргумента (base64 JSON)"; audit origin-add-exit "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false origin-add-exit "jq не установлен"; audit origin-add-exit "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) \
      || { emit false origin-add-exit "base64 decode fail"; audit origin-add-exit "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 \
      || { emit false origin-add-exit "спека не JSON"; audit origin-add-exit "$RAW" bad-json; exit 2; }
    eid=$(jq -r '.exit_id // empty' <<<"$spec"); epath=$(jq -r '.path // empty' <<<"$spec"); eport=$(jq -r '.port // empty' <<<"$spec")
    esock=$(jq -r '.socket // empty' <<<"$spec")
    { [ -n "$eid" ] && [ -n "$epath" ] && [ -n "$eport" ]; } || { emit false origin-add-exit "нет exit_id/path/port"; audit origin-add-exit "$RAW" bad-spec; exit 2; }
    [[ "$eport" =~ ^[0-9]+$ ]] || { emit false origin-add-exit "port не число: $eport"; audit origin-add-exit "$RAW" bad-port; exit 2; }
    # from-cdn инбаунд на unix-сокете → nginx проксирует на сокет (не 127.0.0.1:port).
    # Путь сокета валидируем (защита: только /run/xray/*.sock, приходит из нашего бэкенда).
    if [ -n "$esock" ]; then
      [[ "$esock" =~ ^/run/xray/[A-Za-z0-9._-]+\.sock$ ]] || { emit false origin-add-exit "плохой путь сокета: $esock"; audit origin-add-exit "$RAW" bad-sock; exit 2; }
      NGX_UPSTREAM="http://unix:$esock:"
    else
      NGX_UPSTREAM="http://127.0.0.1:$eport"   # легаси-фолбэк (инбаунд на TCP-порту)
    fi
    inbound=$(jq -c '.inbound' <<<"$spec"); outbound=$(jq -c '.outbound' <<<"$spec"); routing=$(jq -c '.routing' <<<"$spec")
    { [ "$inbound" != null ] && [ "$outbound" != null ] && [ "$routing" != null ]; } \
      || { emit false origin-add-exit "нет inbound/outbound/routing в спеке"; audit origin-add-exit "$RAW" bad-spec; exit 2; }
    # shellcheck source=/dev/null
    . "$SCRIPT_DIR/lib/xui-db.sh" 2>/dev/null \
      || { emit false origin-add-exit "нет lib/xui-db.sh"; audit origin-add-exit "$RAW" no-lib; exit 3; }
    xui_db_init || { emit false origin-add-exit "БД 3x-ui недоступна"; audit origin-add-exit "$RAW" no-db; exit 3; }
    acquire_lock
    # Каталог сокетов должен существовать, чтобы xray сразу поднял listen на сокете
    # (переживание reboot обеспечивает RuntimeDirectory=xray drop-in — его ставит
    # migrate-sockets, который link_origin гоняет на origin первым шагом).
    [ -n "$esock" ] && install -d -m 0755 /run/xray 2>/dev/null || true

    # Коллизия порта: db_insert_inbound идемпотентен ПО ПОРТУ. Если порт exit'а (base+id)
    # уже занят ЧУЖИМ инбаундом (remark НЕ оканчивается на «| #<id>» — напр. тест-инбаунд),
    # insert молча вернёт «exists», а наш from-cdn НЕ создастся (боевой кейс ноя-2026:
    # тест-инбаунд на 8014 = порт exit #4 → бэкенд «связан», входящего нет, нет сокета).
    # Кричим ЧЁТКО, а не врём «ok». Наш же инбаунд на порту (remark ...| #<id>) → не мешаем,
    # ниже штатная идемпотентность + само-ремонт enable.
    exrem=$(db_exec "SELECT remark FROM inbounds WHERE port=$eport ORDER BY id LIMIT 1;" | head -1)
    exrem="${exrem%"${exrem##*[![:space:]]}"}"   # трим хвостовых пробелов
    if [ -n "$exrem" ] && [ "$exrem" = "${exrem%| #$eid}" ]; then
      emit false origin-add-exit "порт $eport занят ЧУЖИМ инбаундом «$(json_esc "$exrem")» (не exit #$eid) — входящее НЕ создано. Освободи/перемести этот инбаунд или смени базовый порт." "\"port\":$eport,\"exit_id\":$eid,\"collision_remark\":\"$(json_esc "$exrem")\""
      audit origin-add-exit "$RAW" port-collision; exit 1
    fi

    # 1) from-cdn инбаунд (идемпотентно по порту)
    db_insert_inbound "$inbound"; irc=$?
    [ "$irc" = 1 ] && { emit false origin-add-exit "from-cdn-$eid: INSERT инбаунда не удался"; audit origin-add-exit "$RAW" inbound-fail; exit 1; }

    # 2) xray-шаблон (Xray Configs): outbound to-exit-<id> + routing (идемпотентно по тегу)
    tkey=$(db_find_template_key) || { emit false origin-add-exit "не нашёл xray-шаблон в settings (Xray Configs)"; audit origin-add-exit "$RAW" no-template; exit 3; }
    tmpl=$(db_get_setting "$tkey")
    printf '%s' "$tmpl" | jq -e . >/dev/null 2>&1 || { emit false origin-add-exit "xray-шаблон ($tkey) не JSON"; audit origin-add-exit "$RAW" bad-template; exit 3; }
    newtmpl=$(printf '%s' "$tmpl" | jq -c --argjson ob "$outbound" --argjson rr "$routing" '
      (.outbounds //= [])
      | (if any(.outbounds[]?; .tag == $ob.tag) then . else .outbounds += [$ob] end)
      | (.routing //= {}) | (.routing.rules //= [])
      | (if any(.routing.rules[]?; .outboundTag == $rr.outboundTag) then . else .routing.rules = [$rr] + .routing.rules end)
    ') || { emit false origin-add-exit "не смог обновить xray-шаблон (jq)"; audit origin-add-exit "$RAW" template-jq-fail; exit 1; }
    tmpl_changed=0
    [ "$newtmpl" != "$tmpl" ] && { db_set_setting "$tkey" "$newtmpl" >/dev/null; tmpl_changed=1; }

    # 3) nginx-локейшн path → 127.0.0.1:port (клон bridge-локейшна, идемпотентно)
    ngx_changed=0; ngx_note=""
    SNIP="${BRIDGE_SNIPPET:-/etc/nginx/snippets/siha-bridge-locations.conf}"
    if [ -f "$SNIP" ]; then
      if ! grep -qE "location[[:space:]]+$epath[[:space:]]*\{" "$SNIP" 2>/dev/null; then
        cp -a "$SNIP" "$SNIP.bak.$(date +%s)" 2>/dev/null || true
        cat >> "$SNIP" <<NGXLOC

location $epath {
    proxy_pass $NGX_UPSTREAM;
    proxy_method \$bridge_method;

    # Железобетонный антикэш: часть CDN иначе не отключить кэш dynamic-ответов
    # (кэшированный ответ ломает packet-up-тоннель). always — даже на не-200.
    add_header Cache-Control "private, no-store, no-cache, must-revalidate, proxy-revalidate, max-age=0" always;
    add_header Pragma "no-cache" always;
    add_header Expires "0" always;

    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_pass_request_headers on;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    # Маркер-секрет nginx→xray: инбаунд from-cdn с
    # trustedXForwardedFor:["X-Siha-Secret-Key"] доверяет X-Forwarded-For только
    # при наличии этого заголовка (реальный IP клиента в логах/телеметрии xray).
    # Снаружи не подделать: xray слушает unix-сокет, доступный лишь через nginx.
    proxy_set_header X-Siha-Secret-Key "1";
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    client_max_body_size 0;
}
NGXLOC
        if nginx -t >/dev/null 2>&1; then
          systemctl reload nginx >/dev/null 2>&1 || true; ngx_changed=1
        else
          lastbak=$(ls -1t "$SNIP".bak.* 2>/dev/null | head -1)
          [ -n "$lastbak" ] && cp -a "$lastbak" "$SNIP"
          emit false origin-add-exit "nginx -t провал после локейшна $epath — откат сниппета"
          audit origin-add-exit "$RAW" nginx-fail; exit 1
        fi
      fi
    else
      ngx_note="сниппет $SNIP не найден — nginx-локейшн $epath→:$eport добавить вручную"
    fi

    # 4) restart x-ui: нужен, если менялись инбаунд или шаблон. При --no-restart (батч
    #    link_origin) — ОТЛОЖЕН: бэкенд сделает ОДИН финальный restart-xui в конце
    #    (иначе N exit'ов = N рестартов = N морганий у клиентов на мосту). restart_pending
    #    в ответе говорит бэкенду, что финальный рестарт нужен.
    # irc=3 — db_insert_inbound ПОЧИНИЛ существующий инбаунд (user_id-видимость ИЛИ
    # enable=вкл): тоже нужен рестарт, иначе xray не подхватит включённый listen (сокет
    # не появится). Раньше гейт был только irc=0 → само-ремонт не доезжал до рантайма.
    need_restart=0; { [ "$irc" = 0 ] || [ "$irc" = 3 ] || [ "$tmpl_changed" = 1 ]; } && need_restart=1
    [ "$need_restart" = 1 ] && [ "$no_restart" != 1 ] && { systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1; }
    rp=$([ "$need_restart" = 1 ] && [ "$no_restart" = 1 ] && echo true || echo false)
    extra="\"exit_id\":$eid,\"inbound_created\":$([ "$irc" = 0 ] && echo true || echo false),\"template_changed\":$([ "$tmpl_changed" = 1 ] && echo true || echo false),\"nginx_added\":$([ "$ngx_changed" = 1 ] && echo true || echo false),\"restart_pending\":$rp"
    [ -n "$ngx_note" ] && extra="$extra,\"note\":\"$(json_esc "$ngx_note")\""
    emit true origin-add-exit "exit #$eid связан (inbound=$([ "$irc" = 0 ] && echo new || echo exists), outbound=to-exit-$eid, nginx=$([ "$ngx_changed" = 1 ] && echo added || echo skip)$([ "$rp" = true ] && echo ", restart отложен"))" "$extra"
    audit origin-add-exit "$RAW" ok; exit 0 ;;

  make-lifeline)
    # make-lifeline <base64(JSON)> — ВЫДЕЛЕННЫЙ lifeline-инбаунд (VLESS+WS на unix-
    # сокете, security=none — TLS терминирует nginx) + серверный whitelist-routing
    # (Telegram+платёжки+сайт → direct, ВСЁ остальное → block, scoped по inboundTag)
    # + nginx WS-локейшн path→сокет. Спека — node_orchestrator.make_lifeline_plan.
    # Идемпотентно (повторный прогон ОБНОВЛЯЕТ whitelist/routing без дублей); ОДИН
    # restart x-ui + reload nginx. Общий LIFELINE_UUID вешает бэкенд через 3x-ui API
    # ПОСЛЕ (как bridge-клиент → попадает в реестр панели).
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false make-lifeline "нет аргумента (base64 JSON)"; audit make-lifeline "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false make-lifeline "jq не установлен"; audit make-lifeline "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) \
      || { emit false make-lifeline "base64 decode fail"; audit make-lifeline "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 \
      || { emit false make-lifeline "спека не JSON"; audit make-lifeline "$RAW" bad-json; exit 2; }
    lpath=$(jq -r '.path // empty' <<<"$spec"); lsock=$(jq -r '.socket // empty' <<<"$spec")
    itag=$(jq -r '.inbound.tag // empty' <<<"$spec")
    inbound=$(jq -c '.inbound' <<<"$spec"); outbounds=$(jq -c '.outbounds // []' <<<"$spec"); routing=$(jq -c '.routing // []' <<<"$spec")
    { [ -n "$lpath" ] && [ -n "$lsock" ] && [ -n "$itag" ] && [ "$inbound" != null ]; } \
      || { emit false make-lifeline "нет path/socket/tag/inbound в спеке"; audit make-lifeline "$RAW" bad-spec; exit 2; }
    # path/сокет валидируем (приходят из нашего бэкенда, но защищаемся от инъекции)
    [[ "$lpath" =~ ^/[A-Za-z0-9._/-]+$ ]] || { emit false make-lifeline "плохой path: $lpath"; audit make-lifeline "$RAW" bad-path; exit 2; }
    [[ "$lsock" =~ ^/run/xray/[A-Za-z0-9._-]+\.sock$ ]] || { emit false make-lifeline "плохой сокет: $lsock"; audit make-lifeline "$RAW" bad-sock; exit 2; }
    # shellcheck source=/dev/null
    . "$SCRIPT_DIR/lib/xui-db.sh" 2>/dev/null \
      || { emit false make-lifeline "нет lib/xui-db.sh"; audit make-lifeline "$RAW" no-lib; exit 3; }
    xui_db_init || { emit false make-lifeline "БД 3x-ui недоступна"; audit make-lifeline "$RAW" no-db; exit 3; }
    acquire_lock
    install -d -m 0755 /run/xray 2>/dev/null || true

    # 1) lifeline-инбаунд, БЕЗ клиента (clients=[]), идемпотентно по порту. Общий
    #    LIFELINE_UUID вешает БЭКЕНД через 3x-ui API (add_bridge_client, как make_exit) —
    #    так клиент попадает и в settings.clients, и в реестр client_traffics (панель им
    #    управляет). Node-agent клиента НЕ пишет (сырой SQL реестр не создавал → клиент
    #    был не виден во вкладке «Клиенты» и не удалялся).
    db_insert_inbound "$inbound"; irc=$?
    [ "$irc" = 1 ] && { emit false make-lifeline "INSERT lifeline-инбаунда не удался"; audit make-lifeline "$RAW" inbound-fail; exit 1; }

    # 1b) Само-починка ОРФАНА перед API-add клиента (бэкенд вешает клиента ПОСЛЕ): с САМОГО
    #    lifeline-инбаунда снять клиента, что лежит в settings без реестровой строки
    #    client_traffics (остаток прежнего сырого SQL) — иначе addClient падает «email already
    #    in use», а delClient такой settings-only остаток не снимает. Здоровых (с реестром) не
    #    трогаем; settings у lifeline-инбаунда маленький → SQL-правка надёжна.
    #    UN-SMEAR (снятие нашего lifeline с ЧУЖИХ инбаундов) делает БЭКЕНД через 3x-ui API
    #    delClient в add_bridge_client — авторитетно: панель сама переписывает settings+реестр
    #    и перечитывает конфиг. Сырой SQL-UPDATE больших settings на postgres in-memory-вью
    #    3x-ui НЕ обновлял → дубль email оставался (боевой баг nl «снял 5, а email всё in use»).
    lport=$(jq -r '.inbound.port // empty' <<<"$spec")
    lemail=$(jq -r '.lifeline_email // "lifeline"' <<<"$spec")
    orphans=0
    if [[ "$lport" =~ ^[0-9]+$ ]]; then
      lid=$(db_exec "SELECT id FROM inbounds WHERE port=$lport ORDER BY id LIMIT 1;" | tr -dc '0-9')
      if [ -n "$lid" ]; then
        orphans=$(db_drop_orphan_clients "$lid")
        [[ "$orphans" =~ ^[0-9]+$ ]] || orphans=0
      fi
    fi
    # ВРЕМЕННАЯ read-only диагностика: где в СЫРОЙ БД ноды сидит email lifeline (реестр +
    # settings по инбаундам) — ДО того как бэкенд повесит клиента. Виден в поповере; сравнив
    # с API-вью бэкенда (лог sihaweb [lldiag]), ловим рассинхрон вью↔DB.
    ldiag=$(db_lifeline_diag "$lemail" 2>/dev/null || printf 'n/a')

    # 2) xray-шаблон: outbounds direct/block (по tag) + routing whitelist. Правила
    #    ЭТОГО inboundTag заменяем (повторный прогон обновляет whitelist без дублей).
    #    На ванильной exit-ноде строки xrayTemplateConfig нет — db_ensure засидит её
    #    из живого конфига (см. lib/xui-db.sh), иначе make-lifeline падал «нет шаблона».
    tkey=$(db_ensure_template_key) || { emit false make-lifeline "не нашёл и не смог засидить xray-шаблон (Xray Configs)"; audit make-lifeline "$RAW" no-template; exit 3; }
    tmpl=$(db_get_setting "$tkey")
    printf '%s' "$tmpl" | jq -e . >/dev/null 2>&1 || { emit false make-lifeline "xray-шаблон ($tkey) не JSON"; audit make-lifeline "$RAW" bad-template; exit 3; }
    newtmpl=$(printf '%s' "$tmpl" | jq -c --argjson obs "$outbounds" --argjson rr "$routing" --arg tag "$itag" '
      (.outbounds //= [])
      | reduce $obs[] as $o (.; if any(.outbounds[]?; .tag == $o.tag) then . else .outbounds += [$o] end)
      | (.routing //= {}) | (.routing.rules //= [])
      | (.routing.rules |= map(select(((.inboundTag // []) | index($tag)) | not)))
      | (.routing.rules = $rr + .routing.rules)
    ') || { emit false make-lifeline "не смог обновить xray-шаблон (jq)"; audit make-lifeline "$RAW" template-jq-fail; exit 1; }
    tmpl_changed=0
    [ "$newtmpl" != "$tmpl" ] && { db_set_setting "$tkey" "$newtmpl" >/dev/null; tmpl_changed=1; }

    # 3) nginx WS-локейшн path → unix-сокет (snippet + include перед `location / {`,
    #    как deploy.sh ROLE=bridge). Идемпотентно; nginx -t + откат при провале.
    ngx_changed=0
    SNIP="/etc/nginx/snippets/siha-lifeline-locations.conf"
    NGX_SITE="${APPAZ_NGINX_SITE:-/etc/nginx/sites-available/appaz}"
    if ! grep -qE "location[[:space:]]+=?[[:space:]]*$lpath[[:space:]]*\{" "$SNIP" 2>/dev/null; then
      mkdir -p /etc/nginx/snippets 2>/dev/null || true
      [ -f "$SNIP" ] && cp -a "$SNIP" "$SNIP.bak.$(date +%s)" 2>/dev/null || true
      cat >> "$SNIP" <<NGXLL

location = $lpath {
    proxy_pass http://unix:$lsock:;
    proxy_http_version 1.1;
    proxy_set_header Upgrade \$http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_read_timeout 36000s;
    proxy_send_timeout 36000s;
    proxy_buffering off;
}
NGXLL
      # include в server-блок appaz (идемпотентно, перед первым `location / {`)
      if [ -f "$NGX_SITE" ] && ! grep -q 'siha-lifeline-locations.conf' "$NGX_SITE"; then
        cp -a "$NGX_SITE" "$NGX_SITE.bak.$(date +%s)" 2>/dev/null || true
        sed -i 's#^\(\s*\)location / {#\1include /etc/nginx/snippets/siha-lifeline-locations.conf;\n\n\1location / {#' "$NGX_SITE"
      fi
      if nginx -t >/dev/null 2>&1; then
        systemctl reload nginx >/dev/null 2>&1 || true; ngx_changed=1
      else
        sb=$(ls -1t "$SNIP".bak.* 2>/dev/null | head -1); { [ -n "$sb" ] && cp -a "$sb" "$SNIP"; } || rm -f "$SNIP"
        nb=$(ls -1t "$NGX_SITE".bak.* 2>/dev/null | head -1); [ -n "$nb" ] && cp -a "$nb" "$NGX_SITE"
        emit false make-lifeline "nginx -t провал после lifeline-локейшна $lpath — откат сниппета/include"
        audit make-lifeline "$RAW" nginx-fail; exit 1
      fi
    fi

    # 4) restart x-ui: менялись инбаунд (создан/само-ремонт user_id irc=3), шаблон или
    #    сняли settings-only орфана — панель/xray-ядро перечитают. Клиента (и un-smear
    #    чужих инбаундов) делает бэкенд через API ПОСЛЕ.
    need_restart=0; { [ "$irc" = 0 ] || [ "$irc" = 3 ] || [ "$tmpl_changed" = 1 ] || [ "$orphans" -gt 0 ]; } && need_restart=1
    [ "$need_restart" = 1 ] && { systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1; }
    extra="\"inbound_created\":$([ "$irc" = 0 ] && echo true || echo false),\"orphans_dropped\":$orphans,\"template_changed\":$([ "$tmpl_changed" = 1 ] && echo true || echo false),\"nginx_added\":$([ "$ngx_changed" = 1 ] && echo true || echo false),\"lifeline_diag\":\"$(json_esc "$ldiag")\",\"db\":\"$(json_esc "$XUI_DBTYPE")\""
    emit true make-lifeline "lifeline-инбаунд готов (inbound=$([ "$irc" = 0 ] && echo new || echo exists), орфанов-снято=$orphans, whitelist обновлён, nginx=$([ "$ngx_changed" = 1 ] && echo added || echo skip); DB-диаг: $ldiag); клиента вешает бэкенд через API (он же снимает lifeline с чужих инбаундов)" "$extra"
    audit make-lifeline "$RAW" ok; exit 0 ;;

  sync-from-cdn)
    # sync-from-cdn <base64(JSON {node_stream, dry_run})> — Фаза 2 CDN-шаблонов.
    # Перезаписать stream_settings ВСЕХ from-cdn инбаундов (vless+xhttp, remark
    # «<имя> | #<id>») нода-частью шаблона (node_stream), СОХРАНЯЯ у каждого его
    # уникальный xhttpSettings.path (единственное уникальное ВНУТРИ stream_settings;
    # port/listen/remark/tag — отдельные колонки, синк их не трогает). Инвариант
    # подстановки path совпадает с чистой node_orchestrator.node_stream_for_path
    # (тест=бой). dry_run=true → только считаем, ничего не пишем и не рестартим.
    # Один restart x-ui на всё изменение (не N). Фильтр ровно как у dump-config
    # from_cdn (xhttp+маркер) → Vision-релей/WS/api-инбаунды не задеты.
    b64=""
    for a in "${ARGS[@]+"${ARGS[@]}"}"; do [ -z "$b64" ] && b64="$a"; done
    [ -n "$b64" ] || { emit false sync-from-cdn "нет аргумента (base64 JSON)"; audit sync-from-cdn "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false sync-from-cdn "jq не установлен"; audit sync-from-cdn "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) \
      || { emit false sync-from-cdn "base64 decode fail"; audit sync-from-cdn "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 \
      || { emit false sync-from-cdn "спека не JSON"; audit sync-from-cdn "$RAW" bad-json; exit 2; }
    node_stream=$(jq -c '.node_stream // empty' <<<"$spec")
    { [ -n "$node_stream" ] && [ "$node_stream" != null ]; } \
      || { emit false sync-from-cdn "нет node_stream в спеке"; audit sync-from-cdn "$RAW" bad-spec; exit 2; }
    printf '%s' "$node_stream" | jq -e '.xhttpSettings' >/dev/null 2>&1 \
      || { emit false sync-from-cdn "node_stream без xhttpSettings — не похоже на from-cdn инбаунд"; audit sync-from-cdn "$RAW" no-xhttp; exit 2; }
    dry=$(jq -r 'if .dry_run==false then "0" else "1" end' <<<"$spec")
    # shellcheck source=/dev/null
    . "$SCRIPT_DIR/lib/xui-db.sh" 2>/dev/null \
      || { emit false sync-from-cdn "нет lib/xui-db.sh"; audit sync-from-cdn "$RAW" no-lib; exit 3; }
    xui_db_init || { emit false sync-from-cdn "БД 3x-ui недоступна"; audit sync-from-cdn "$RAW" no-db; exit 3; }
    [ "$dry" = 0 ] && acquire_lock
    # from-cdn инбаунды: vless + xhttp + маркер «| #<id>» (тот же фильтр, что dump-config).
    ids=$(db_exec "SELECT id FROM inbounds WHERE protocol='vless' AND stream_settings LIKE '%xhttp%' AND remark LIKE '%| #%' ORDER BY id;")
    scanned=0; updated=0; skipped=0; changed_any=0
    for iid in $ids; do
      [[ "$iid" =~ ^[0-9]+$ ]] || continue
      scanned=$((scanned+1))
      cur=$(db_exec "SELECT stream_settings FROM inbounds WHERE id=$iid LIMIT 1;")
      { [ -n "$cur" ] && printf '%s' "$cur" | jq -e . >/dev/null 2>&1; } || { skipped=$((skipped+1)); continue; }
      # уникальный path этого инбаунда сохраняем; пустой → пропускаем (не клобберим)
      oldpath=$(printf '%s' "$cur" | jq -r '.xhttpSettings.path // ""')
      [ -n "$oldpath" ] || { skipped=$((skipped+1)); continue; }
      # инвариант ровно как node_orchestrator.node_stream_for_path: network→xhttp + path
      newss=$(printf '%s' "$node_stream" | jq -c --arg p "$oldpath" '(.network //= "xhttp") | .xhttpSettings.path=$p') \
        || { skipped=$((skipped+1)); continue; }
      # уже совпадает (нормализуем сортировкой ключей) → не считаем изменением, не пишем
      if [ "$(printf '%s' "$cur" | jq -Sc . 2>/dev/null)" = "$(printf '%s' "$newss" | jq -Sc . 2>/dev/null)" ]; then
        continue
      fi
      changed_any=1; updated=$((updated+1))
      [ "$dry" = 0 ] && db_exec "UPDATE inbounds SET stream_settings='$(sql_esc "$newss")' WHERE id=$iid;" >/dev/null
    done
    restarted=false
    if [ "$dry" = 0 ] && [ "$changed_any" = 1 ]; then
      systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1; restarted=true
    fi
    extra="\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false),\"scanned\":$scanned,\"updated\":$updated,\"skipped\":$skipped,\"restarted\":$restarted,\"db\":\"$(json_esc "$XUI_DBTYPE")\""
    verb_word=$([ "$dry" = 1 ] && echo "будет изменено" || echo "изменено")
    tail_note=""
    [ "$restarted" = true ] && tail_note=", x-ui рестарт"
    [ "$dry" = 1 ] && tail_note="$tail_note; dry-run, ничего не записано"
    emit true sync-from-cdn "from-cdn синк: $verb_word $updated из $scanned [пропущено $skipped]$tail_note" "$extra"
    audit sync-from-cdn "$RAW" "ok dry=$dry updated=$updated"; exit 0 ;;

  set-sub-proxy)
    # set-sub-proxy <base64(JSON {sub_path, master, dry_run, remove})> — Часть 2:
    # location /<SUB_PATH>/ на origin, проксирующий новый путь подписки на мастер
    # (CDN→origin→master). Сниппет + идемпотентный include в server-блок appaz
    # (ТОЧНО как make-lifeline). nginx -t + ОТКАТ при провале. dry_run=true → только
    # показать, что изменилось бы (без записи/reload). remove=true → снять
    # (откат): удалить include + сниппет, nginx -t, reload. ENV для тестов:
    # APPAZ_SUB_PROXY_SNIP (путь сниппета), APPAZ_NGINX_SITE (site-config).
    b64=""
    for a in "${ARGS[@]+"${ARGS[@]}"}"; do [ -z "$b64" ] && b64="$a"; done
    [ -n "$b64" ] || { emit false set-sub-proxy "нет аргумента (base64 JSON)"; audit set-sub-proxy "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false set-sub-proxy "jq не установлен"; audit set-sub-proxy "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) \
      || { emit false set-sub-proxy "base64 decode fail"; audit set-sub-proxy "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 \
      || { emit false set-sub-proxy "спека не JSON"; audit set-sub-proxy "$RAW" bad-json; exit 2; }
    dry=$(jq -r 'if .dry_run==false then "0" else "1" end' <<<"$spec")
    remove=$(jq -r 'if .remove==true then "1" else "0" end' <<<"$spec")
    SNIP="${APPAZ_SUB_PROXY_SNIP:-/etc/nginx/snippets/siha-sub-proxy.conf}"
    NGX_SITE="${APPAZ_NGINX_SITE:-/etc/nginx/sites-available/appaz}"
    SNIP_BASE="$(basename "$SNIP")"
    if [ "$remove" = 1 ]; then
      if [ ! -f "$SNIP" ] && { [ ! -f "$NGX_SITE" ] || ! grep -q "$SNIP_BASE" "$NGX_SITE"; }; then
        emit true set-sub-proxy "уже снято (сниппета/include нет), изменений нет" "\"changed\":false,\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false)"
        audit set-sub-proxy "$RAW" rm-nochange; exit 0
      fi
      if [ "$dry" = 1 ]; then
        emit true set-sub-proxy "dry-run: БУДЕТ снят sub-proxy (сниппет + include удалятся)" "\"changed\":true,\"dry_run\":true"
        audit set-sub-proxy "$RAW" rm-dry; exit 0
      fi
      acquire_lock
      [ -f "$NGX_SITE" ] && cp -a "$NGX_SITE" "$NGX_SITE.bak.$(date +%s)" 2>/dev/null || true
      [ -f "$NGX_SITE" ] && sed -i "\#include [^;]*$SNIP_BASE;#d" "$NGX_SITE"
      [ -f "$SNIP" ] && cp -a "$SNIP" "$SNIP.bak.$(date +%s)" 2>/dev/null && rm -f "$SNIP"
      if nginx -t >/dev/null 2>&1; then
        systemctl reload nginx >/dev/null 2>&1 || true
        emit true set-sub-proxy "sub-proxy снят; nginx reload" "\"changed\":true,\"dry_run\":false"
        audit set-sub-proxy "$RAW" rm-ok; exit 0
      else
        nb=$(ls -1t "$NGX_SITE".bak.* 2>/dev/null | head -1); [ -n "$nb" ] && cp -a "$nb" "$NGX_SITE"
        sb=$(ls -1t "$SNIP".bak.* 2>/dev/null | head -1); [ -n "$sb" ] && cp -a "$sb" "$SNIP"
        emit false set-sub-proxy "nginx -t провал при снятии — откат"
        audit set-sub-proxy "$RAW" rm-nginx-fail; exit 1
      fi
    fi
    sub_path=$(jq -r '.sub_path // ""' <<<"$spec")
    master=$(jq -r '.master // ""' <<<"$spec")
    [[ "$sub_path" =~ ^[A-Za-z0-9]{8}$ ]] || { emit false set-sub-proxy "sub_path должен быть РОВНО 8 букв/цифр"; audit set-sub-proxy "$RAW" bad-path; exit 2; }
    [[ "$master" =~ ^[A-Za-z0-9.-]{1,253}$ ]] || { emit false set-sub-proxy "master — хост (буквы/цифры/.-)"; audit set-sub-proxy "$RAW" bad-master; exit 2; }
    desired=$(cat <<NGXSP
# siha sub-proxy (Часть 2) — AUTO node-agent set-sub-proxy. Не править руками.
location /$sub_path/ {
    proxy_pass https://$master;
    proxy_ssl_server_name on;
    proxy_set_header Host $master;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_pass_request_headers on;
    proxy_buffering off;
}
NGXSP
)
    have=""; [ -f "$SNIP" ] && have="$(cat "$SNIP")"
    inc_present=0; { [ -f "$NGX_SITE" ] && grep -q "$SNIP_BASE" "$NGX_SITE"; } && inc_present=1
    if [ "$have" = "$desired" ] && [ "$inc_present" = 1 ]; then
      emit true set-sub-proxy "уже настроено (/$sub_path/ → $master), изменений нет" "\"changed\":false,\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false)"
      audit set-sub-proxy "$RAW" nochange; exit 0
    fi
    if [ "$dry" = 1 ]; then
      emit true set-sub-proxy "dry-run: БУДЕТ /$sub_path/ → https://$master (сниппет $([ "$have" = "$desired" ] && echo актуален || echo изменится), include $([ "$inc_present" = 1 ] && echo есть || echo добавится))" "\"changed\":true,\"dry_run\":true"
      audit set-sub-proxy "$RAW" dry; exit 0
    fi
    acquire_lock
    mkdir -p "$(dirname "$SNIP")" 2>/dev/null || true
    [ -f "$SNIP" ] && cp -a "$SNIP" "$SNIP.bak.$(date +%s)" 2>/dev/null || true
    printf '%s\n' "$desired" > "$SNIP"
    if [ "$inc_present" != 1 ] && [ -f "$NGX_SITE" ]; then
      cp -a "$NGX_SITE" "$NGX_SITE.bak.$(date +%s)" 2>/dev/null || true
      sed -i "s#^\(\s*\)location / {#\1include $SNIP;\n\n\1location / {#" "$NGX_SITE"
    fi
    if nginx -t >/dev/null 2>&1; then
      systemctl reload nginx >/dev/null 2>&1 || true
      emit true set-sub-proxy "location /$sub_path/ → https://$master настроен; nginx reload" "\"changed\":true,\"dry_run\":false"
      audit set-sub-proxy "$RAW" ok; exit 0
    else
      sb=$(ls -1t "$SNIP".bak.* 2>/dev/null | head -1); { [ -n "$sb" ] && cp -a "$sb" "$SNIP"; } || rm -f "$SNIP"
      nb=$(ls -1t "$NGX_SITE".bak.* 2>/dev/null | head -1); [ -n "$nb" ] && cp -a "$nb" "$NGX_SITE"
      emit false set-sub-proxy "nginx -t провал после /$sub_path/ — откат сниппета/include"
      audit set-sub-proxy "$RAW" nginx-fail; exit 1
    fi ;;

  set-panel-proxy)
    # set-panel-proxy <base64(JSON {proxy_path, allow_ip?, dry_run, remove})> — panel-over-443:
    # location /<proxy_path>/ в server-блоке appaz (443), проксирующий на ЛОКАЛЬНУЮ панель
    # 3x-ui (127.0.0.1:<webPort>, порт берём из nginx proxy_pass, фолбэк — БД 3x-ui). Мастер
    # ходит к панели через https://host:443/<proxy_path>/<base_path>/... вместо прямого
    # фильтруемого панель-порта (RU→US/FI ConnectTimeout). allow_ip (опц.) → allow <ip>;
    # deny all; (пускаем только мастер). Сниппет + идемпотентный include (как set-sub-proxy),
    # nginx -t + ОТКАТ. dry_run=true → только показать; remove=true → снять (откат).
    # ENV для тестов: APPAZ_PANEL_PROXY_SNIP, APPAZ_NGINX_SITE, APPAZ_PANEL_PORT (обход БД).
    b64=""; for a in "${ARGS[@]+"${ARGS[@]}"}"; do [ -z "$b64" ] && b64="$a"; done
    [ -n "$b64" ] || { emit false set-panel-proxy "нет аргумента (base64 JSON)"; audit set-panel-proxy "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false set-panel-proxy "jq не установлен"; audit set-panel-proxy "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) \
      || { emit false set-panel-proxy "base64 decode fail"; audit set-panel-proxy "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 \
      || { emit false set-panel-proxy "спека не JSON"; audit set-panel-proxy "$RAW" bad-json; exit 2; }
    dry=$(jq -r 'if .dry_run==false then "0" else "1" end' <<<"$spec")
    remove=$(jq -r 'if .remove==true then "1" else "0" end' <<<"$spec")
    SNIP="${APPAZ_PANEL_PROXY_SNIP:-/etc/nginx/snippets/siha-panel-proxy.conf}"
    NGX_SITE="${APPAZ_NGINX_SITE:-/etc/nginx/sites-available/appaz}"
    SNIP_BASE="$(basename "$SNIP")"
    if [ "$remove" = 1 ]; then
      if [ ! -f "$SNIP" ] && { [ ! -f "$NGX_SITE" ] || ! grep -q "$SNIP_BASE" "$NGX_SITE"; }; then
        emit true set-panel-proxy "уже снято (сниппета/include нет), изменений нет" "\"changed\":false,\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false)"
        audit set-panel-proxy "$RAW" rm-nochange; exit 0
      fi
      if [ "$dry" = 1 ]; then
        emit true set-panel-proxy "dry-run: БУДЕТ снят panel-proxy (сниппет + include удалятся)" "\"changed\":true,\"dry_run\":true"
        audit set-panel-proxy "$RAW" rm-dry; exit 0
      fi
      acquire_lock
      [ -f "$NGX_SITE" ] && cp -a "$NGX_SITE" "$NGX_SITE.bak.$(date +%s)" 2>/dev/null || true
      [ -f "$NGX_SITE" ] && sed -i "\#include [^;]*$SNIP_BASE;#d" "$NGX_SITE"
      [ -f "$SNIP" ] && cp -a "$SNIP" "$SNIP.bak.$(date +%s)" 2>/dev/null && rm -f "$SNIP"
      if nginx -t >/dev/null 2>&1; then
        systemctl reload nginx >/dev/null 2>&1 || true
        emit true set-panel-proxy "panel-proxy снят; nginx reload" "\"changed\":true,\"dry_run\":false"
        audit set-panel-proxy "$RAW" rm-ok; exit 0
      else
        nb=$(ls -1t "$NGX_SITE".bak.* 2>/dev/null | head -1); [ -n "$nb" ] && cp -a "$nb" "$NGX_SITE"
        sb=$(ls -1t "$SNIP".bak.* 2>/dev/null | head -1); [ -n "$sb" ] && cp -a "$sb" "$SNIP"
        emit false set-panel-proxy "nginx -t провал при снятии — откат"
        audit set-panel-proxy "$RAW" rm-nginx-fail; exit 1
      fi
    fi
    proxy_path=$(jq -r '.proxy_path // ""' <<<"$spec")
    allow_ip=$(jq -r '.allow_ip // ""' <<<"$spec")
    # proxy_path — длинный секрет (16-128 букв/цифр), не угадывается; через него панель
    # открыта на 443, поэтому длина + опц. allow_ip = граница доступа (плюс API-токен панели).
    [[ "$proxy_path" =~ ^[A-Za-z0-9]{16,128}$ ]] || { emit false set-panel-proxy "proxy_path — 16-128 букв/цифр"; audit set-panel-proxy "$RAW" bad-path; exit 2; }
    if [ -n "$allow_ip" ]; then
      [[ "$allow_ip" =~ ^[0-9a-fA-F:.]{3,45}$ ]] || { emit false set-panel-proxy "allow_ip — IP-адрес"; audit set-panel-proxy "$RAW" bad-ip; exit 2; }
    fi
    # Локальный порт панели. Приоритет источников (надёжный → запасной):
    #   1) APPAZ_PANEL_PORT — тест/ручной override;
    #   2) nginx `$NGX_SITE`: `proxy_pass https://127.0.0.1:<порт>` — его УЖЕ прописала
    #      isolate_panel_behind_nginx (панель = HTTPS; xray-каналы идут http://unix-сокеты,
    #      так что https://127.0.0.1 — однозначно панель). НЕ зависит от psql/sqlite3/имени
    #      БД 3x-ui — главный путь (на postgres-нодах авто-детект типа БД часто мимо);
    #   3) БД 3x-ui (webPort) — МЯГКИЙ фолбэк, если в nginx не нашли (не хард-фейл);
    #   4) дефолт 2083.
    PANEL_PORT="${APPAZ_PANEL_PORT:-}"
    if [ -z "$PANEL_PORT" ] && [ -f "$NGX_SITE" ]; then
      PANEL_PORT=$(sed -nE 's#.*proxy_pass[[:space:]]+https://127\.0\.0\.1:([0-9]{2,5}).*#\1#p' \
                   "$NGX_SITE" 2>/dev/null | head -n1)
    fi
    if [ -z "$PANEL_PORT" ]; then
      xui_db_init && PANEL_PORT=$(db_exec "SELECT value FROM settings WHERE key='webPort';")
    fi
    [ -z "$PANEL_PORT" ] && PANEL_PORT=2083
    [[ "$PANEL_PORT" =~ ^[0-9]{2,5}$ ]] || { emit false set-panel-proxy "порт панели нечитаем ($PANEL_PORT): нет proxy_pass https://127.0.0.1 в $NGX_SITE и БД недоступна"; audit set-panel-proxy "$RAW" bad-port; exit 3; }
    allow_block=""
    if [ -n "$allow_ip" ]; then
      allow_block="    allow $allow_ip;
    deny all;
"
    fi
    desired=$(cat <<NGXPP
# siha panel-proxy (panel-over-443) — AUTO node-agent set-panel-proxy. Не править руками.
location /$proxy_path/ {
$allow_block    proxy_pass https://127.0.0.1:$PANEL_PORT/;
    proxy_ssl_verify off;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_pass_request_headers on;
    proxy_buffering off;
}
NGXPP
)
    have=""; [ -f "$SNIP" ] && have="$(cat "$SNIP")"
    inc_present=0; { [ -f "$NGX_SITE" ] && grep -q "$SNIP_BASE" "$NGX_SITE"; } && inc_present=1
    if [ "$have" = "$desired" ] && [ "$inc_present" = 1 ]; then
      emit true set-panel-proxy "уже настроено (/$proxy_path/ → 127.0.0.1:$PANEL_PORT), изменений нет" "\"changed\":false,\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false)"
      audit set-panel-proxy "$RAW" nochange; exit 0
    fi
    if [ "$dry" = 1 ]; then
      emit true set-panel-proxy "dry-run: БУДЕТ /$proxy_path/ → https://127.0.0.1:$PANEL_PORT (сниппет $([ "$have" = "$desired" ] && echo актуален || echo изменится), include $([ "$inc_present" = 1 ] && echo есть || echo добавится))" "\"changed\":true,\"dry_run\":true"
      audit set-panel-proxy "$RAW" dry; exit 0
    fi
    acquire_lock
    mkdir -p "$(dirname "$SNIP")" 2>/dev/null || true
    [ -f "$SNIP" ] && cp -a "$SNIP" "$SNIP.bak.$(date +%s)" 2>/dev/null || true
    printf '%s\n' "$desired" > "$SNIP"
    if [ "$inc_present" != 1 ] && [ -f "$NGX_SITE" ]; then
      cp -a "$NGX_SITE" "$NGX_SITE.bak.$(date +%s)" 2>/dev/null || true
      sed -i "s#^\(\s*\)location / {#\1include $SNIP;\n\n\1location / {#" "$NGX_SITE"
    fi
    if nginx -t >/dev/null 2>&1; then
      systemctl reload nginx >/dev/null 2>&1 || true
      emit true set-panel-proxy "location /$proxy_path/ → 127.0.0.1:$PANEL_PORT настроен; nginx reload" "\"changed\":true,\"dry_run\":false"
      audit set-panel-proxy "$RAW" ok; exit 0
    else
      sb=$(ls -1t "$SNIP".bak.* 2>/dev/null | head -1); { [ -n "$sb" ] && cp -a "$sb" "$SNIP"; } || rm -f "$SNIP"
      nb=$(ls -1t "$NGX_SITE".bak.* 2>/dev/null | head -1); [ -n "$nb" ] && cp -a "$nb" "$NGX_SITE"
      emit false set-panel-proxy "nginx -t провал после /$proxy_path/ — откат сниппета/include"
      audit set-panel-proxy "$RAW" nginx-fail; exit 1
    fi ;;

  edge-route)
    dest="${ARGS[0]:-}"
    is_ipv4 "$dest" || { emit false edge-route "IPv4 required"; exit 2; }
    uid=$(id -u www-data) || exit 1
    route=$(ip -j -4 route get "$dest" uid "$uid" ipproto tcp dport 443) || exit 1
    dev=$(jq -er '.[0].dev' <<<"$route") || exit 1
    src=$(jq -er '.[0].prefsrc' <<<"$route") || exit 1
    if ! jq -e '.[0] | (.table // "main") as $t | ($t=="main" or $t==254)' <<<"$route" >/dev/null ||
        ! [[ "$dev" =~ ^[a-zA-Z0-9._-]+$ ]] || ! is_ipv4 "$src" ||
        ! ip -j -d link show dev "$dev" | jq -e '.[0].link_type=="ether" and (.[0].linkinfo.info_kind // "" | IN("ipip","wireguard","tun","veth","gre")|not)' >/dev/null; then
        emit false edge-route "Маршрут через туннель или вне main"; exit 1
    fi
    emit true edge-route "main" "\"source\":\"$src\",\"dev\":\"$dev\""
    exit 0 ;;
  set-edge-site)
    set +x
    RAW="[redacted]"
    umask 077
    # set-edge-site <base64(JSON {domain, conf, cert, key, dry_run, remove})> — раскатка
    # edge-домена (эпик разделения доменов/IP): ОТДЕЛЬНЫЙ nginx server-блок
    # /etc/nginx/conf.d/edge-<domain>.conf (server_name <domain> → матчится по SNI ПЕРЕД
    # маскировочным default_server, маскировка ноды НЕ трогается) + ПЕР-ДОМЕННЫЙ серт
    # /etc/ssl/edge/<domain>/{cert.crt,private.key}. nginx -t + ОТКАТ. dry_run/remove.
    # Мульти-IP нода: `listen 443` конфа переписывается на `listen <HTTP-IP>:443`
    # (edge_rewrite_listen, иначе SNI уходит на маскировку — см. коммент выше).
    # ENV для тестов: APPAZ_EDGE_CONF_DIR, APPAZ_EDGE_CERT_DIR, APPAZ_EDGE_LISTEN_IPS.
    b64=""
    if [[ "${ARGS[0]:-}" == --stdin ]]; then
        IFS= read -r b64 || exit 2
    elif [[ -z "${SSH_ORIGINAL_COMMAND:-}" ]]; then
        b64="${ARGS[0]:-}"  # offline tests
    fi
    [ -n "$b64" ] || { emit false set-edge-site "нет аргумента (base64 JSON)"; audit set-edge-site "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false set-edge-site "jq не установлен"; audit set-edge-site "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) \
      || { emit false set-edge-site "base64 decode fail"; audit set-edge-site "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 \
      || { emit false set-edge-site "спека не JSON"; audit set-edge-site "$RAW" bad-json; exit 2; }
    domain=$(jq -r '.domain // ""' <<<"$spec")
    { [[ "$domain" =~ ^[a-z0-9.-]{3,253}$ ]] && [[ "$domain" == *.* && "$domain" != *..* && "$domain" != .* ]]; } \
      || { emit false set-edge-site "domain — хост (a-z0-9.-, с точкой)"; audit set-edge-site "$RAW" bad-domain; exit 2; }
    dry=$(jq -r 'if .dry_run==false then "0" else "1" end' <<<"$spec")
    remove=$(jq -r 'if .remove==true then "1" else "0" end' <<<"$spec")
    CONF_DIR="${APPAZ_EDGE_CONF_DIR:-/etc/nginx/conf.d}"
    CERT_DIR="${APPAZ_EDGE_CERT_DIR:-/etc/ssl/edge}"
    CONF="$CONF_DIR/edge-$domain.conf"
    CDIR="$CERT_DIR/$domain"
    if [ "$remove" = 1 ]; then
      if [ ! -f "$CONF" ] && [ ! -d "$CDIR" ]; then
        emit true set-edge-site "уже снято ($domain)" "\"changed\":false,\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false)"
        audit set-edge-site "$RAW" rm-nochange; exit 0
      fi
      if [ "$dry" = 1 ]; then
        emit true set-edge-site "dry-run: БУДЕТ снят edge-домен $domain (конфиг+серт)" "\"changed\":true,\"dry_run\":true"
        audit set-edge-site "$RAW" rm-dry; exit 0
      fi
      acquire_lock
      { [ -f "$CONF" ] && cp -a "$CONF" "$CONF.bak.$(date +%s)" 2>/dev/null && rm -f "$CONF"; } || true
      if nginx -t >/dev/null 2>&1; then
        systemctl reload nginx >/dev/null 2>&1 || true
        rm -rf "$CDIR" 2>/dev/null || true
        emit true set-edge-site "edge-домен $domain снят; nginx reload" "\"changed\":true,\"dry_run\":false"
        audit set-edge-site "$RAW" rm-ok; exit 0
      else
        cb=$(ls -1t "$CONF".bak.* 2>/dev/null | head -1); [ -n "$cb" ] && cp -a "$cb" "$CONF"
        emit false set-edge-site "nginx -t провал при снятии $domain — откат"
        audit set-edge-site "$RAW" rm-nginx-fail; exit 1
      fi
    fi
    conf=$(jq -r '.conf // ""' <<<"$spec")
    cert=$(jq -r '.cert // ""' <<<"$spec")
    key=$(jq -r '.key // ""' <<<"$spec")
    [ -n "$conf" ] || { emit false set-edge-site "пустой conf"; audit set-edge-site "$RAW" no-conf; exit 2; }
    { [ -n "$cert" ] && [ -n "$key" ]; } || { emit false set-edge-site "пустой серт/ключ"; audit set-edge-site "$RAW" no-cert; exit 2; }
    # Мульти-IP нода: переписать wildcard `listen 443` на IP-специфичный (см. edge_rewrite_listen).
    # ДО сравнения с диском → идемпотентно (на диске уже IP-специфичный вариант).
    conf="$(edge_rewrite_listen "$conf" "$(edge_detect_listen_ips)")"
    have_conf=""; [ -f "$CONF" ] && have_conf="$(cat "$CONF")"
    have_cert=""; [ -f "$CDIR/cert.crt" ] && have_cert="$(cat "$CDIR/cert.crt")"
    have_key=""; [ -f "$CDIR/private.key" ] && have_key="$(cat "$CDIR/private.key")"
    if [ "$have_conf" = "$conf" ] && [ "$have_cert" = "$cert" ] && [ "$have_key" = "$key" ]; then
      emit true set-edge-site "уже настроено ($domain), изменений нет" "\"changed\":false,\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false)"
      audit set-edge-site "$RAW" nochange; exit 0
    fi
    if [ "$dry" = 1 ]; then
      emit true set-edge-site "dry-run: БУДЕТ server-блок $domain + серт (conf $([ "$have_conf" = "$conf" ] && echo актуален || echo изменится), серт $([ "$have_cert" = "$cert" ] && echo актуален || echo изменится))" "\"changed\":true,\"dry_run\":true"
      audit set-edge-site "$RAW" dry; exit 0
    fi
    acquire_lock
    mkdir -p "$CDIR" || exit 1
    chmod 700 "$CDIR" || exit 1
    printf '%s\n' "$cert" > "$CDIR/cert.crt" || exit 1
    printf '%s\n' "$key" > "$CDIR/private.key" || exit 1
    chmod 600 "$CDIR/private.key" || exit 1
    printf '%s\n' "$conf" > "$CONF" || exit 1
    if nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1; then
      emit true set-edge-site "edge-домен $domain раскатан; nginx reload" "\"changed\":true,\"dry_run\":false"
      audit set-edge-site "$RAW" ok; exit 0
    fi
    restore_edge(){ if [[ -n "$2" ]]; then printf '%s\n' "$2" >"$1"; else rm -f -- "$1"; fi; }
    restore_edge "$CONF" "$have_conf"
    restore_edge "$CDIR/cert.crt" "$have_cert"
    restore_edge "$CDIR/private.key" "$have_key"
    emit false set-edge-site "nginx -t/reload: откат $domain"
    audit set-edge-site "$RAW" nginx-fail; exit 1 ;;
  update-agent)
    # update-agent <base_url> — самообновление deploy/ (node-agent.sh + lib) с мастера
    # штатным update-agent.sh. Позволяет бэкенду обновить агента на ВСЕХ нодах ОДНОЙ
    # кнопкой в админке (по forced-command), без ручного обхода. update-agent.sh
    # запускаем КОПИЕЙ из /tmp — чтобы обновление не подменило скрипт под собой.
    url="${ARGS[0]:-}"
    if [[ "$url" == --stdin ]]; then IFS= read -r url || url=""; fi
    [ -n "$url" ] || { emit false update-agent "нет base_url"; audit update-agent "[redacted]" no-url; exit 2; }
    case "$url" in https://*|http://*) : ;; *) emit false update-agent "плохой base_url"; audit update-agent "[redacted]" bad-url; exit 2 ;; esac
    src="$SCRIPT_DIR/update-agent.sh"
    [ -f "$src" ] || { emit false update-agent "нет update-agent.sh рядом ($src)"; audit update-agent "[redacted]" no-updater; exit 3; }
    tmp="$(mktemp)"; cp "$src" "$tmp"
    trace=$(mktemp) || exit 1
    if printf '%s\n' "$url" | bash "$tmp" --stdin >"$trace" 2>&1; then
      mv -fT "$trace" /tmp/update-agent.last
      rm -f "$tmp"
      emit true update-agent "агент обновлён с мастера"
      audit update-agent "[redacted]" ok; exit 0
    else
      rc=$?; mv -fT "$trace" /tmp/update-agent.last; rm -f "$tmp"
      emit false update-agent "update-agent.sh rc=$rc (см. /tmp/update-agent.last на ноде)"
      audit update-agent "[redacted]" "fail rc=$rc"; exit 1
    fi ;;

  restart-xui)
    # restart-xui — ОДИН финальный рестарт x-ui для батча link_origin: origin-add-exit
    # с --no-restart откладывает свой рестарт, а бэкенд зовёт этот глагол один раз в конце
    # (N exit'ов → 1 рестарт = 1 моргание, а не N). Идемпотентный, безопасный.
    acquire_lock
    systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1
    emit true restart-xui "x-ui перезапущен"
    audit restart-xui "$RAW" ok; exit 0 ;;

  origin-del-exit)
    # origin-del-exit <base64 JSON {exit_id}> [--no-restart] — СНЯТЬ связь origin↔exit
    # (обратка origin-add-exit): удалить from-cdn инбаунд (remark оканчивается на
    # «| #<exit_id>») + outbound to-exit-<id> и его routing-правила из xray-шаблона.
    # nginx-локейшн /exit-<id> НЕ трогаем: путь/сокет детерминированы по exit_id — при
    # пере-связке link_origin переиспользует их; у мёртвого exit'а локейшн безвреден
    # (трафика на него нет). Идемпотентно; ОДИН restart x-ui (если не --no-restart).
    b64=""; no_restart=0
    for a in "${ARGS[@]+"${ARGS[@]}"}"; do case "$a" in --no-restart) no_restart=1 ;; *) [ -z "$b64" ] && b64="$a" ;; esac; done
    [ -n "$b64" ] || { emit false origin-del-exit "нет аргумента (base64 JSON)"; audit origin-del-exit "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false origin-del-exit "jq не установлен"; audit origin-del-exit "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false origin-del-exit "base64 decode fail"; audit origin-del-exit "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false origin-del-exit "спека не JSON"; audit origin-del-exit "$RAW" bad-json; exit 2; }
    eid=$(jq -r '.exit_id // empty' <<<"$spec")
    [[ "$eid" =~ ^[0-9]+$ ]] || { emit false origin-del-exit "exit_id не число: $eid"; audit origin-del-exit "$RAW" bad-eid; exit 2; }
    # shellcheck source=/dev/null
    . "$SCRIPT_DIR/lib/xui-db.sh" 2>/dev/null || { emit false origin-del-exit "нет lib/xui-db.sh"; audit origin-del-exit "$RAW" no-lib; exit 3; }
    xui_db_init || { emit false origin-del-exit "БД 3x-ui недоступна"; audit origin-del-exit "$RAW" no-db; exit 3; }
    acquire_lock
    # 1) from-cdn инбаунд(ы): remark оканчивается на «| #<eid>» (анти-коллизия: #5 ≠ #50,
    #    т.к. LIKE требует СУФФИКС '| #5' — строка '…| #50' оканчивается на '#50').
    cnt=$(db_exec "SELECT COUNT(*) FROM inbounds WHERE remark LIKE '%| #$(sql_esc "$eid")';" 2>/dev/null | tr -dc '0-9'); cnt="${cnt:-0}"
    [ "${cnt:-0}" -gt 0 ] 2>/dev/null && db_exec "DELETE FROM inbounds WHERE remark LIKE '%| #$(sql_esc "$eid")';" >/dev/null 2>&1
    # 2) xray-шаблон: убрать outbound to-exit-<eid> + routing-правила на него.
    tkey=$(db_find_template_key 2>/dev/null || true); tmpl_changed=0
    if [ -n "$tkey" ]; then
      tmpl=$(db_get_setting "$tkey")
      if printf '%s' "$tmpl" | jq -e . >/dev/null 2>&1; then
        newtmpl=$(printf '%s' "$tmpl" | jq -c --arg t "to-exit-$eid" '
          (.outbounds //= []) | .outbounds |= map(select((.tag // "") != $t))
          | (.routing //= {}) | (.routing.rules //= []) | .routing.rules |= map(select((.outboundTag // "") != $t))')
        [ -n "$newtmpl" ] && [ "$newtmpl" != "$tmpl" ] && { db_set_setting "$tkey" "$newtmpl" >/dev/null; tmpl_changed=1; }
      fi
    fi
    if [ "${cnt:-0}" = 0 ] && [ "$tmpl_changed" = 0 ]; then
      emit true origin-del-exit "exit #$eid уже не связан (инбаунда/outbound нет)" "\"exit_id\":$eid,\"deleted_inbounds\":0,\"template_changed\":false,\"restarted\":false"
      audit origin-del-exit "$RAW" nochange; exit 0
    fi
    restarted=false
    if [ "$no_restart" != 1 ]; then systemctl restart x-ui >/dev/null 2>&1 || true; sleep 1; restarted=true; fi
    emit true origin-del-exit "exit #$eid отвязан (инбаундов: $cnt, шаблон: $([ "$tmpl_changed" = 1 ] && echo да || echo нет))" "\"exit_id\":$eid,\"deleted_inbounds\":${cnt:-0},\"template_changed\":$([ "$tmpl_changed" = 1 ] && echo true || echo false),\"restarted\":$restarted"
    audit origin-del-exit "$RAW" "ok del=$cnt tmpl=$tmpl_changed"; exit 0 ;;

  audit-ssh)
    # audit-ssh — READ-ONLY: эффективный sshd-конфиг (sshd -T) по ключам безопасности
    # + конкуренты PasswordAuthentication yes (first-wins диагностика). Ничего не меняет.
    . "$SCRIPT_DIR/lib/ssh-harden.sh" 2>/dev/null || { emit false audit-ssh "нет lib/ssh-harden.sh"; audit audit-ssh "$RAW" no-lib; exit 3; }
    command -v sshd >/dev/null 2>&1 || { emit false audit-ssh "sshd не найден"; audit audit-ssh "$RAW" no-sshd; exit 3; }
    ssh_ensure_runtime_dir   # /run/sshd для sshd -T (иначе «Missing privilege separation directory»)
    eff_pw="$(ssh_effective_pwauth)"; eff_pw="${eff_pw:-unknown}"
    eff_root=$(sshd -T 2>/dev/null | awk 'tolower($1)=="permitrootlogin"{print tolower($2); exit}')
    eff_port=$(sshd -T 2>/dev/null | awk 'tolower($1)=="port"{print $2; exit}')
    comp="$(ssh_competing_pwauth_yes_files /etc/ssh/sshd_config.d/99-custom.conf)"
    pw_open=$([ "$eff_pw" = no ] && echo false || echo true)
    # socket-активация (ssh.socket, Ubuntu 24.04): под нагрузкой отдаёт connect RST'ом →
    # ECONNREFUSED рвёт SSH-оркестрацию. true → лечится harden-ssh (переводит на постоянный).
    sock_active="$(ssh_socket_active)"
    emit true audit-ssh "passwordauth=$eff_pw permitroot=${eff_root:-?} port=${eff_port:-?} pw_open=$pw_open ssh.socket=$sock_active" \
      "\"passwordauthentication\":\"$(json_esc "$eff_pw")\",\"permitrootlogin\":\"$(json_esc "${eff_root:-}")\",\"port\":\"$(json_esc "${eff_port:-}")\",\"password_open\":$pw_open,\"ssh_socket_active\":$sock_active,\"competing_yes_files\":\"$(json_esc "$comp")\""
    audit audit-ssh "$RAW" "pw=$eff_pw"; exit 0 ;;

  harden-ssh)
    # harden-ssh [<b64 JSON {dry_run}>] — сделать вход по паролю ЭФФЕКТИВНО off (sshd
    # first-wins): закомментировать конкурирующий 'PasswordAuthentication yes' во ВСЕХ
    # файлах кроме 99-custom.conf, cloud-init ssh_pwauth:false, sshd -t + reload +
    # СВЕРКА sshd -T. АНТИ-ЛОКАУТ: нет ключа в authorized_keys → НЕ отключаем.
    . "$SCRIPT_DIR/lib/ssh-harden.sh" 2>/dev/null || { emit false harden-ssh "нет lib/ssh-harden.sh"; audit harden-ssh "$RAW" no-lib; exit 3; }
    command -v sshd >/dev/null 2>&1 || { emit false harden-ssh "sshd не найден"; audit harden-ssh "$RAW" no-sshd; exit 3; }
    ssh_ensure_runtime_dir   # /run/sshd для sshd -t/-T (иначе ложный «конфиг невалиден»)
    dry=0; b64=""
    for a in "${ARGS[@]+"${ARGS[@]}"}"; do [ -z "$b64" ] && b64="$a"; done
    if [ -n "$b64" ] && command -v jq >/dev/null 2>&1; then
      spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null || true)
      [ -n "$spec" ] && dry=$(printf '%s' "$spec" | jq -r 'if .dry_run==true then "1" else "0" end' 2>/dev/null || echo 0)
    fi
    KEEP=/etc/ssh/sshd_config.d/99-custom.conf
    KEYS=/root/.ssh/authorized_keys
    if [ ! -s "$KEYS" ]; then
      emit false harden-ssh "в $KEYS нет SSH-ключей — НЕ отключаю пароль (анти-локаут)"; audit harden-ssh "$RAW" no-keys; exit 1
    fi
    before="$(ssh_effective_pwauth)"; before="${before:-unknown}"
    comp="$(ssh_competing_pwauth_yes_files "$KEEP")"
    if [ "$before" = no ] && [ -z "$comp" ]; then
      emit true harden-ssh "уже отключён (эффективно no, конкурентов нет)" "\"changed\":false,\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false),\"passwordauthentication\":\"no\""
      audit harden-ssh "$RAW" nochange; exit 0
    fi
    if [ "$dry" = 1 ]; then
      emit true harden-ssh "dry-run: нейтрализую '${comp:-—}' + cloud-init ssh_pwauth:false (эффективно сейчас=$before)" "\"changed\":true,\"dry_run\":true,\"competing_yes_files\":\"$(json_esc "$comp")\""
      audit harden-ssh "$RAW" dry; exit 0
    fi
    acquire_lock
    ssh_keep_set_no "$KEEP"
    neutral="$(ssh_neutralize_pwauth "$KEEP" | tr '\n' ' ')"
    ssh_cloudinit_pwauth_off
    if ! sshd -t 2>/tmp/sshd_t.err; then
      for f in $neutral "$KEEP"; do b=$(ls -1t "$f".sihabak.* 2>/dev/null | head -1); [ -n "$b" ] && cp -a "$b" "$f"; done
      emit false harden-ssh "sshd -t невалиден — ОТКАТ ($(head -1 /tmp/sshd_t.err 2>/dev/null))"; audit harden-ssh "$RAW" sshd-t-fail; exit 1
    fi
    systemctl reload ssh >/dev/null 2>&1 || systemctl reload sshd >/dev/null 2>&1 || systemctl restart ssh >/dev/null 2>&1 || true
    # Перевести на ПОСТОЯННЫЙ sshd, если нода на socket-активации (Ubuntu 24.04): под
    # нагрузкой рестарта xray socket-активация отдаёт новый connect RST'ом (ECONNREFUSED) и
    # рвёт SSH-оркестрацию бэкенда (relink/restart-xui). Текущая сессия переживает restart
    # sshd (рвётся только слушатель). Идемпотентно: не на socket-активации → no-op.
    persist=skip; if ssh_prefer_persistent_sshd; then persist=switched; fi
    after="$(ssh_effective_pwauth)"; after="${after:-unknown}"
    if [ "$after" != no ]; then
      emit false harden-ssh "после нейтрализации sshd -T всё ещё passwordauth=$after — что-то ещё ставит yes, проверь вручную" "\"changed\":true,\"passwordauthentication\":\"$(json_esc "$after")\",\"persistent_sshd\":\"$(json_esc "$persist")\",\"competing_yes_files\":\"$(json_esc "$comp")\""
      audit harden-ssh "$RAW" verify-fail; exit 1
    fi
    emit true harden-ssh "вход по паролю отключён эффективно (was=$before now=no); постоянный sshd: $persist" "\"changed\":true,\"dry_run\":false,\"passwordauthentication\":\"no\",\"persistent_sshd\":\"$(json_esc "$persist")\",\"neutralized\":\"$(json_esc "$neutral")\""
    audit harden-ssh "$RAW" ok; exit 0 ;;

  list-ips)
    # read-only: IP ноды для выбора вход/выход (мульти-IP finalize с мастера).
    #   ips    — все глобальные IPv4;
    #   taken  — заняты инбаундами (конкретный listen в xray config, не 0.0.0.0/loopback);
    #   free   — ips − taken (кандидаты для nginx/ВХОД);
    #   nginx_ip — IP, на котором nginx сейчас слушает :443 default_server ("" = wildcard);
    #   egress — текущий src у default-route (ВЫХОД; "" = ядро выбирает primary).
    command -v jq >/dev/null 2>&1 || { emit false list-ips "jq не установлен"; audit list-ips "$RAW" no-jq; exit 3; }
    mapfile -t _ALL < <(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u)
    _CFG=""
    for c in /usr/local/x-ui/bin/config.json /etc/x-ui/config.json /usr/local/x-ui/config.json /usr/local/etc/xray/config.json; do
      [ -f "$c" ] && { _CFG="$c"; break; }
    done
    _TAKEN=()
    [ -n "$_CFG" ] && mapfile -t _TAKEN < <(jq -r '.inbounds[]?.listen // empty' "$_CFG" 2>/dev/null | grep -E '^[0-9]+\.' | grep -vE '^(127\.|0\.0\.0\.0$)' | sort -u)
    declare -A _T; for x in "${_TAKEN[@]+"${_TAKEN[@]}"}"; do _T["$x"]=1; done
    _FREE=(); for x in "${_ALL[@]+"${_ALL[@]}"}"; do [ -z "${_T[$x]:-}" ] && _FREE+=("$x"); done
    _NGINX=$(nginx -T 2>/dev/null | grep -oE 'listen[[:space:]]+([0-9]{1,3}\.){3}[0-9]{1,3}:443 ssl[[:space:]]+default_server' | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1)
    _EGRESS=$(ip route show default 2>/dev/null | head -1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
    _arr(){ [ "$#" -eq 0 ] && { printf '[]'; return; }; printf '%s\n' "$@" | jq -R . | jq -s -c .; }
    printf '{"ok":true,"verb":"list-ips","msg":"ok","ips":%s,"taken":%s,"free":%s,"nginx_ip":"%s","egress":"%s","has_xray_config":%s}\n' \
      "$(_arr "${_ALL[@]+"${_ALL[@]}"}")" "$(_arr "${_TAKEN[@]+"${_TAKEN[@]}"}")" "$(_arr "${_FREE[@]+"${_FREE[@]}"}")" \
      "$(json_esc "${_NGINX:-}")" "$(json_esc "${_EGRESS:-}")" "$([ -n "$_CFG" ] && echo true || echo false)"
    audit list-ips "$RAW" ok; exit 0 ;;

  set-ingress-ip)
    # <b64json {ip, dry_run}> — привязать nginx к IP (ВХОД). Делает bind-nginx-ip.sh
    # НЕИНТЕРАКТИВНО (HTTP_IP=<ip>): IP должен существовать на ноде и быть свободен от
    # инбаундов. dry_run — только план. nginx -t + авто-откат живут внутри скрипта.
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false set-ingress-ip "нет аргумента (base64 JSON)"; audit set-ingress-ip "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false set-ingress-ip "jq не установлен"; audit set-ingress-ip "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false set-ingress-ip "base64 decode fail"; audit set-ingress-ip "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false set-ingress-ip "спека не JSON"; audit set-ingress-ip "$RAW" bad-json; exit 2; }
    ip=$(jq -r '.ip // ""' <<<"$spec"); dry=$(jq -r 'if .dry_run then 1 else 0 end' <<<"$spec")
    is_ipv4 "$ip" || { emit false set-ingress-ip "ip не IPv4: '$ip'"; audit set-ingress-ip "$RAW" bad-ip; exit 2; }
    [ -f "$SCRIPT_DIR/bind-nginx-ip.sh" ] || { emit false set-ingress-ip "нет bind-nginx-ip.sh"; audit set-ingress-ip "$RAW" no-script; exit 3; }
    acquire_lock
    out=$(HTTP_IP="$ip" APPAZ_NONINTERACTIVE=1 DRY_RUN="$dry" bash "$SCRIPT_DIR/bind-nginx-ip.sh" 2>&1); rc=$?
    tail=$(printf '%s' "$out" | tail -n 6)
    if [ "$rc" -eq 0 ]; then
      emit true set-ingress-ip "nginx ВХОД → $ip$([ "$dry" = 1 ] && echo ' (dry-run)')" "\"ip\":\"$(json_esc "$ip")\",\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false),\"tail\":\"$(json_esc "$tail")\""
      audit set-ingress-ip "$RAW" "ok ip=$ip dry=$dry"; exit 0
    else
      emit false set-ingress-ip "bind-nginx-ip.sh rc=$rc ($(printf '%s' "$tail" | tail -n 1))" "\"ip\":\"$(json_esc "$ip")\",\"rc\":$rc,\"tail\":\"$(json_esc "$tail")\""
      audit set-ingress-ip "$RAW" "fail rc=$rc ip=$ip"; exit 1
    fi ;;

  set-egress-ip)
    # <b64json {ip, dry_run}> — единый ВЫХОДНОЙ IP (src у default-route). Делает
    # set-egress-ip.sh НЕИНТЕРАКТИВНО (EGRESS=<ip>): IP должен быть на интерфейсе
    # дефолт-маршрута. dry_run — только план. ipify-проверка + авто-откат внутри скрипта.
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false set-egress-ip "нет аргумента (base64 JSON)"; audit set-egress-ip "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false set-egress-ip "jq не установлен"; audit set-egress-ip "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false set-egress-ip "base64 decode fail"; audit set-egress-ip "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false set-egress-ip "спека не JSON"; audit set-egress-ip "$RAW" bad-json; exit 2; }
    ip=$(jq -r '.ip // ""' <<<"$spec"); dry=$(jq -r 'if .dry_run then 1 else 0 end' <<<"$spec")
    is_ipv4 "$ip" || { emit false set-egress-ip "ip не IPv4: '$ip'"; audit set-egress-ip "$RAW" bad-ip; exit 2; }
    [ -f "$SCRIPT_DIR/set-egress-ip.sh" ] || { emit false set-egress-ip "нет set-egress-ip.sh"; audit set-egress-ip "$RAW" no-script; exit 3; }
    acquire_lock
    out=$(EGRESS="$ip" APPAZ_NONINTERACTIVE=1 DRY_RUN="$dry" bash "$SCRIPT_DIR/set-egress-ip.sh" 2>&1); rc=$?
    tail=$(printf '%s' "$out" | tail -n 6)
    if [ "$rc" -eq 0 ]; then
      emit true set-egress-ip "ВЫХОД → $ip$([ "$dry" = 1 ] && echo ' (dry-run)')" "\"ip\":\"$(json_esc "$ip")\",\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false),\"tail\":\"$(json_esc "$tail")\""
      audit set-egress-ip "$RAW" "ok ip=$ip dry=$dry"; exit 0
    else
      emit false set-egress-ip "set-egress-ip.sh rc=$rc ($(printf '%s' "$tail" | tail -n 1))" "\"ip\":\"$(json_esc "$ip")\",\"rc\":$rc,\"tail\":\"$(json_esc "$tail")\""
      audit set-egress-ip "$RAW" "fail rc=$rc ip=$ip"; exit 1
    fi ;;

  egress-gw)
    # <b64 {peer_ip, tun_name, tun_local, tun_remote, ssh_ports?, dry_run?, remove?}> —
    # НА БЕКЕ: IPIP-шлюз egress (принять туннель от exit + MASQUERADE в интернет + ufw-lockdown).
    # setup-egress.sh ROLE=gw. Адреса туннеля назначает бэкенд (детерминированно по exit-id).
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false egress-gw "нет аргумента (base64 JSON)"; audit egress-gw "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false egress-gw "jq не установлен"; audit egress-gw "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false egress-gw "base64 decode fail"; audit egress-gw "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false egress-gw "спека не JSON"; audit egress-gw "$RAW" bad-json; exit 2; }
    peer=$(jq -r '.peer_ip // ""' <<<"$spec"); tname=$(jq -r '.tun_name // "siha-egress"' <<<"$spec")
    tlocal=$(jq -r '.tun_local // ""' <<<"$spec"); tremote=$(jq -r '.tun_remote // ""' <<<"$spec")
    sshp=$(jq -r '(.ssh_ports // "") | tostring' <<<"$spec")
    dry=$(jq -r 'if .dry_run then 1 else 0 end' <<<"$spec"); rm_f=$(jq -r 'if .remove then 1 else 0 end' <<<"$spec")
    is_ipv4 "$peer" || { emit false egress-gw "peer_ip не IPv4: '$peer'"; audit egress-gw "$RAW" bad-ip; exit 2; }
    [ -f "$SCRIPT_DIR/setup-egress.sh" ] || { emit false egress-gw "нет setup-egress.sh"; audit egress-gw "$RAW" no-script; exit 3; }
    acquire_lock
    out=$(ROLE=gw PEER_IP="$peer" TUN_NAME="$tname" TUN_LOCAL="$tlocal" TUN_REMOTE="$tremote" \
          SSH_PORTS="$sshp" DRY_RUN="$dry" REMOVE="$rm_f" bash "$SCRIPT_DIR/setup-egress.sh" 2>&1); rc=$?
    tail=$(printf '%s' "$out" | tail -n 6)
    if [ "$rc" -eq 0 ]; then
      emit true egress-gw "IPIP-шлюз на беке$([ "$dry" = 1 ] && echo ' (dry-run)')$([ "$rm_f" = 1 ] && echo ' (remove)')" "\"peer\":\"$(json_esc "$peer")\",\"tun\":\"$(json_esc "$tname")\",\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false),\"tail\":\"$(json_esc "$tail")\""
      audit egress-gw "$RAW" "ok peer=$peer dry=$dry rm=$rm_f"; exit 0
    else
      emit false egress-gw "setup-egress.sh rc=$rc ($(printf '%s' "$tail" | tail -n 1))" "\"rc\":$rc,\"tail\":\"$(json_esc "$tail")\""
      audit egress-gw "$RAW" "fail rc=$rc"; exit 1
    fi ;;

  egress-via)
    # <b64 {peer_ip, tun_name, tun_local, tun_remote, table_id?, fwmark?, dry_run?, remove?}> —
    # НА EXIT: egress клиентов → IPIP → бек (connmark входящих + policy-route). setup-egress.sh
    # ROLE=via. ВХОД/управление остаются на main-IP (не трогаем). Адреса назначает бэкенд.
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false egress-via "нет аргумента (base64 JSON)"; audit egress-via "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false egress-via "jq не установлен"; audit egress-via "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false egress-via "base64 decode fail"; audit egress-via "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false egress-via "спека не JSON"; audit egress-via "$RAW" bad-json; exit 2; }
    peer=$(jq -r '.peer_ip // ""' <<<"$spec"); tname=$(jq -r '.tun_name // "siha-egress"' <<<"$spec")
    tlocal=$(jq -r '.tun_local // ""' <<<"$spec"); tremote=$(jq -r '.tun_remote // ""' <<<"$spec")
    tbl=$(jq -r '.table_id // 51' <<<"$spec"); fmark=$(jq -r '.fwmark // "0x1"' <<<"$spec")
    # МАСТЕР → main (прямо, не через туннель): IP(ы) (.master_ips) + ХОСТ(ы) (.master_hosts),
    # которые нода резолвит САМА (её IP назначения — надёжнее master-резолва). Массив/строка.
    mips=$(jq -r '(.master_ips // []) | if type=="array" then join(" ") else tostring end' <<<"$spec")
    mhosts=$(jq -r '(.master_hosts // []) | if type=="array" then join(" ") else tostring end' <<<"$spec")
    dry=$(jq -r 'if .dry_run then 1 else 0 end' <<<"$spec"); rm_f=$(jq -r 'if .remove then 1 else 0 end' <<<"$spec")
    is_ipv4 "$peer" || { emit false egress-via "peer_ip не IPv4: '$peer'"; audit egress-via "$RAW" bad-ip; exit 2; }
    [ -f "$SCRIPT_DIR/setup-egress.sh" ] || { emit false egress-via "нет setup-egress.sh"; audit egress-via "$RAW" no-script; exit 3; }
    acquire_lock
    out=$(ROLE=via PEER_IP="$peer" TUN_NAME="$tname" TUN_LOCAL="$tlocal" TUN_REMOTE="$tremote" \
          TABLE_ID="$tbl" FWMARK="$fmark" MASTER_IPS="$mips" MASTER_HOSTS="$mhosts" DRY_RUN="$dry" REMOVE="$rm_f" bash "$SCRIPT_DIR/setup-egress.sh" 2>&1); rc=$?
    tail=$(printf '%s' "$out" | tail -n 6)
    if [ "$rc" -eq 0 ]; then
      emit true egress-via "egress exit→бек$([ "$dry" = 1 ] && echo ' (dry-run)')$([ "$rm_f" = 1 ] && echo ' (remove)')" "\"peer\":\"$(json_esc "$peer")\",\"tun\":\"$(json_esc "$tname")\",\"table\":\"$(json_esc "$tbl")\",\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false),\"tail\":\"$(json_esc "$tail")\""
      audit egress-via "$RAW" "ok peer=$peer dry=$dry rm=$rm_f"; exit 0
    else
      emit false egress-via "setup-egress.sh rc=$rc ($(printf '%s' "$tail" | tail -n 1))" "\"rc\":$rc,\"tail\":\"$(json_esc "$tail")\""
      audit egress-via "$RAW" "fail rc=$rc"; exit 1
    fi ;;

  install-egress-key)
    # НА EXIT: положить egress ПРИВАТНЫЙ ключ (мастер→exit), чтобы exit мог ходить SSH на беки
    # (бек заблокирован для мастера напрямую → мастер рулит беком ЧЕРЕЗ exit). <b64 {key}>.
    # Пишем в /etc/siha/egress_key (0600). ⚠️ Ключ в audit НЕ логируем (redacted).
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false install-egress-key "нет аргумента"; audit install-egress-key "<redacted>" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false install-egress-key "jq не установлен"; audit install-egress-key "<redacted>" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false install-egress-key "base64 decode fail"; audit install-egress-key "<redacted>" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false install-egress-key "спека не JSON"; audit install-egress-key "<redacted>" bad-json; exit 2; }
    key=$(printf '%s' "$spec" | jq -r '.key // ""')
    case "$key" in *"PRIVATE KEY"*) : ;; *) emit false install-egress-key "не похоже на приватный SSH-ключ"; audit install-egress-key "<redacted>" bad-key; exit 2;; esac
    EGK="${EGRESS_KEY_FILE:-/etc/siha/egress_key}"
    install -d -m 0700 "$(dirname "$EGK")" 2>/dev/null || mkdir -p "$(dirname "$EGK")"
    ( umask 077; printf '%s\n' "$key" > "$EGK" ); chmod 600 "$EGK" 2>/dev/null
    emit true install-egress-key "egress-ключ установлен ($EGK)" "\"path\":\"$(json_esc "$EGK")\""
    audit install-egress-key "<redacted>" ok; exit 0 ;;

  egress-setup-bek)
    # НА EXIT: прокинуть egress-gw НА БЕК по egress-ключу (мастер→exit→бек; бек заблокирован
    # для мастера напрямую, но exit его достаёт foreign↔foreign по публичному IP).
    # <b64 {bek_host, bek_ssh_port?, gw_spec}>. gw_spec — та же спека, что egress-gw
    # (peer_ip/tun_*/ssh_ports/dry_run/remove). Ключ — /etc/siha/egress_key (install-egress-key);
    # на беке forced-command → node-agent egress-gw. В spec СЕКРЕТА НЕТ (ключ на диске) → audit ок.
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false egress-setup-bek "нет аргумента"; audit egress-setup-bek "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false egress-setup-bek "jq не установлен"; audit egress-setup-bek "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false egress-setup-bek "base64 decode fail"; audit egress-setup-bek "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false egress-setup-bek "спека не JSON"; audit egress-setup-bek "$RAW" bad-json; exit 2; }
    bhost=$(jq -r '.bek_host // ""' <<<"$spec"); bport=$(jq -r '(.bek_ssh_port // 22) | tostring' <<<"$spec")
    gwspec=$(jq -c '.gw_spec // {}' <<<"$spec")
    is_ipv4 "$bhost" || { emit false egress-setup-bek "bek_host не IPv4: '$bhost'"; audit egress-setup-bek "$RAW" bad-ip; exit 2; }
    [[ "$bport" =~ ^[0-9]+$ ]] || { emit false egress-setup-bek "bek_ssh_port не число: $bport"; audit egress-setup-bek "$RAW" bad-port; exit 2; }
    EGK="${EGRESS_KEY_FILE:-/etc/siha/egress_key}"
    [ -f "$EGK" ] || { emit false egress-setup-bek "нет egress-ключа ($EGK) — сначала install-egress-key"; audit egress-setup-bek "$RAW" no-key; exit 3; }
    gw_b64=$(printf '%s' "$gwspec" | base64 2>/dev/null | tr -d '\n')
    SSH_BIN="${EGRESS_SSH_BIN:-ssh}"
    # Host-key НЕ пинним: бек — ЖЕРТВЕННЫЙ egress, переустанавливается → его ssh host-key меняется,
    # а accept-new отверг бы ИЗМЕНЁННЫЙ ключ (`Host key verification failed`, боевой баг ноя-2026
    # после переустановки бека). Авторизация тут — на egress-КЛЮЧЕ (клиентском, -i) + forced-command
    # на беке, не на host-key; StrictHostKeyChecking=no + UserKnownHostsFile=/dev/null = не пинить,
    # не хранить (нет конфликта со старым ключом). LogLevel=ERROR гасит known-hosts-варнинг (иначе
    # 2>&1 подмешал бы в stdout). 2>&1 оставляем — для диагностики в tail.
    out=$("$SSH_BIN" -i "$EGK" -p "$bport" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
          -o LogLevel=ERROR -o ConnectTimeout=15 -o BatchMode=yes "root@$bhost" "egress-gw $gw_b64" 2>&1); rc=$?
    tail=$(printf '%s' "$out" | tail -n 6)
    # Ответ бека — JSON от его node-agent (emit) ПОСЛЕДНЕЙ строкой. ssh мог досыпать stderr-шум
    # (known-hosts warning и т.п.) → берём именно JSON-строку, НЕ весь $out, иначе jq споткнётся
    # о не-JSON строку и УСПЕХ бека прочитается как провал (боевой баг ноя-2026: бек поднялся,
    # а exit-сторону не тронули). grep '^{...}$' + последняя.
    bek_json=$(printf '%s' "$out" | grep -E '^[[:space:]]*\{.*\}[[:space:]]*$' | tail -n1)
    if [ "$rc" -eq 0 ] && [ -n "$bek_json" ] && printf '%s' "$bek_json" | jq -e '.ok == true' >/dev/null 2>&1; then
      emit true egress-setup-bek "бек настроен через exit (egress-gw)" "\"bek\":\"$(json_esc "$bhost")\",\"tail\":\"$(json_esc "$tail")\""
      audit egress-setup-bek "$RAW" "ok bek=$bhost"; exit 0
    else
      emit false egress-setup-bek "egress-gw на беке не прошёл (ssh rc=$rc): $(printf '%s' "$tail" | tail -n1)" "\"bek\":\"$(json_esc "$bhost")\",\"rc\":$rc,\"tail\":\"$(json_esc "$tail")\""
      audit egress-setup-bek "$RAW" "fail rc=$rc bek=$bhost"; exit 1
    fi ;;

  net-stabilize)
    # net-stabilize [<b64 JSON {dry_run?,detect?,accept_ra_off?,swap_enable?}>] — стабилизация
    # сети ноды против «шумных соседей» хостера (пин MAC шлюза permanent + neigh-лимиты v4/v6 +
    # persist boot + swap-если-нет + ufw-логи off). Идемпотентно. Бутстрап + кнопка в админке.
    b64="${ARGS[0]:-}"
    [ -f "$SCRIPT_DIR/net-stabilize.sh" ] || { emit false net-stabilize "нет net-stabilize.sh"; audit net-stabilize "$RAW" no-script; exit 3; }
    dr=0; det=0; ara=0; swen=1
    if [ -n "$b64" ] && command -v jq >/dev/null 2>&1; then
      spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null)
      if printf '%s' "$spec" | jq -e . >/dev/null 2>&1; then
        dr=$(jq -r 'if .dry_run then 1 else 0 end' <<<"$spec")
        det=$(jq -r 'if .detect then 1 else 0 end' <<<"$spec")
        ara=$(jq -r 'if .accept_ra_off then 1 else 0 end' <<<"$spec")
        swen=$(jq -r 'if (.swap_enable==false) then 0 else 1 end' <<<"$spec")
      fi
    fi
    out=$(DETECT="$det" DRY_RUN="$dr" STABILIZE_ACCEPT_RA_OFF="$ara" SWAP_ENABLE="$swen" SNAPD_PURGE_BG=1 bash "$SCRIPT_DIR/net-stabilize.sh" 2>&1); rc=$?
    tail=$(printf '%s' "$out" | tail -n 30)
    if [ "$rc" -eq 0 ]; then
      emit true net-stabilize "сеть стабилизирована$([ "$det" = 1 ] && echo ' (detect)')$([ "$dr" = 1 ] && echo ' (dry-run)')" "\"detect\":$([ "$det" = 1 ] && echo true || echo false),\"report\":\"$(json_esc "$tail")\""
      audit net-stabilize "$RAW" "ok det=$det dry=$dr"; exit 0
    else
      emit false net-stabilize "net-stabilize.sh rc=$rc ($(printf '%s' "$tail" | tail -n1))" "\"rc\":$rc,\"report\":\"$(json_esc "$tail")\""
      audit net-stabilize "$RAW" "fail rc=$rc"; exit 1
    fi ;;

  net-stabilize-bek)
    # НА EXIT: прогнать net-stabilize НА БЕКЕ по egress-ключу (мастер→exit→бек; IP бека
    # заблокирован для мастера). <b64 {bek_host, bek_ssh_port?, opts?(dry_run/detect/…)}>.
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false net-stabilize-bek "нет аргумента"; audit net-stabilize-bek "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false net-stabilize-bek "jq не установлен"; audit net-stabilize-bek "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false net-stabilize-bek "base64 decode fail"; audit net-stabilize-bek "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false net-stabilize-bek "спека не JSON"; audit net-stabilize-bek "$RAW" bad-json; exit 2; }
    bhost=$(jq -r '.bek_host // ""' <<<"$spec"); bport=$(jq -r '(.bek_ssh_port // 22) | tostring' <<<"$spec")
    opts=$(jq -c '{dry_run:(.dry_run//false),detect:(.detect//false),accept_ra_off:(.accept_ra_off//false),swap_enable:(.swap_enable//true)}' <<<"$spec")
    is_ipv4 "$bhost" || { emit false net-stabilize-bek "bek_host не IPv4: '$bhost'"; audit net-stabilize-bek "$RAW" bad-ip; exit 2; }
    [[ "$bport" =~ ^[0-9]+$ ]] || { emit false net-stabilize-bek "bek_ssh_port не число: $bport"; audit net-stabilize-bek "$RAW" bad-port; exit 2; }
    EGK="${EGRESS_KEY_FILE:-/etc/siha/egress_key}"; [ -f "$EGK" ] || { emit false net-stabilize-bek "нет egress-ключа ($EGK) — сначала install-egress-key"; audit net-stabilize-bek "$RAW" no-key; exit 3; }
    opts_b64=$(printf '%s' "$opts" | base64 2>/dev/null | tr -d '\n')
    out=$(bek_ssh_run "$bhost" "$bport" "net-stabilize $opts_b64"); rc=$?
    tail=$(printf '%s' "$out" | tail -n 6); bj=$(bek_json "$out")
    if [ "$rc" -eq 0 ] && [ -n "$bj" ] && printf '%s' "$bj" | jq -e '.ok == true' >/dev/null 2>&1; then
      emit true net-stabilize-bek "бек стабилизирован через exit" "\"bek\":\"$(json_esc "$bhost")\",\"tail\":\"$(json_esc "$tail")\""
      audit net-stabilize-bek "$RAW" "ok bek=$bhost"; exit 0
    else
      emit false net-stabilize-bek "net-stabilize на беке не прошёл (ssh rc=$rc): $(printf '%s' "$tail" | tail -n1)" "\"bek\":\"$(json_esc "$bhost")\",\"rc\":$rc,\"tail\":\"$(json_esc "$tail")\""
      audit net-stabilize-bek "$RAW" "fail rc=$rc bek=$bhost"; exit 1
    fi ;;

  update-agent-bek)
    # НА EXIT: отдать СВОЙ deploy/ беку по egress-ключу (бек НЕ ходит в HTTP — надёжнее: без
    # зависимости от deploy-URL и скорости бека, которые флапали). Упаковываем SCRIPT_DIR →
    # base64 tar.gz → глагол recv-agent на беке через stdin. <b64 {bek_host, bek_ssh_port?, base_url?}>.
    # ⚠️ Отдаём СВОЙ агент — значит exit должен быть свежим (каскад «Обновить агент» обновляет
    # exit ПЕРЕД беком; одиночная кнопка — сперва обнови exit).
    # ПЕРЕХОД: у уже поднятого бека СТАРЫЙ агент без recv-agent → первый релей вернёт «неизвестный
    # глагол». Тогда ОДИН раз подтягиваем бека через HTTP update-agent <base_url> (если задан),
    # чтобы бек получил агент С recv-agent; следующий раз пойдёт надёжным релеем байтов.
    b64="${ARGS[0]:-}"
    [ -n "$b64" ] || { emit false update-agent-bek "нет аргумента"; audit update-agent-bek "$RAW" no-arg; exit 2; }
    command -v jq >/dev/null 2>&1 || { emit false update-agent-bek "jq не установлен"; audit update-agent-bek "$RAW" no-jq; exit 3; }
    spec=$(printf '%s' "$b64" | base64 -d 2>/dev/null) || { emit false update-agent-bek "base64 decode fail"; audit update-agent-bek "$RAW" bad-b64; exit 2; }
    printf '%s' "$spec" | jq -e . >/dev/null 2>&1 || { emit false update-agent-bek "спека не JSON"; audit update-agent-bek "$RAW" bad-json; exit 2; }
    bhost=$(jq -r '.bek_host // ""' <<<"$spec"); bport=$(jq -r '(.bek_ssh_port // 22) | tostring' <<<"$spec")
    burl=$(jq -r '.base_url // ""' <<<"$spec")
    is_ipv4 "$bhost" || { emit false update-agent-bek "bek_host не IPv4: '$bhost'"; audit update-agent-bek "$RAW" bad-ip; exit 2; }
    [[ "$bport" =~ ^[0-9]+$ ]] || { emit false update-agent-bek "bek_ssh_port не число: $bport"; audit update-agent-bek "$RAW" bad-port; exit 2; }
    EGK="${EGRESS_KEY_FILE:-/etc/siha/egress_key}"; [ -f "$EGK" ] || { emit false update-agent-bek "нет egress-ключа ($EGK) — сначала install-egress-key"; audit update-agent-bek "$RAW" no-key; exit 3; }
    blob=$(tar czf - -C "$SCRIPT_DIR" . 2>/dev/null | base64 2>/dev/null | tr -d '\n')
    [ -n "$blob" ] || { emit false update-agent-bek "не упаковал deploy/ ($SCRIPT_DIR)"; audit update-agent-bek "$RAW" pack-fail; exit 3; }
    out=$(printf '%s' "$blob" | "${EGRESS_SSH_BIN:-ssh}" -i "$EGK" -p "$bport" -o StrictHostKeyChecking=no \
          -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=15 -o BatchMode=yes \
          "root@$bhost" "recv-agent" 2>&1); rc=$?
    tail=$(printf '%s' "$out" | tail -n 4); bj=$(bek_json "$out")
    if [ "$rc" -eq 0 ] && [ -n "$bj" ] && printf '%s' "$bj" | jq -e '.ok == true' >/dev/null 2>&1; then
      emit true update-agent-bek "агент бека обновлён (relay deploy/ через exit)" "\"bek\":\"$(json_esc "$bhost")\",\"tail\":\"$(json_esc "$tail")\""
      audit update-agent-bek "$RAW" "ok bek=$bhost"; exit 0
    fi
    # ПЕРЕХОД: старый агент бека (нет recv-agent) → ОДНОРАЗОВЫЙ HTTP-фолбэк, чтобы завести recv-agent.
    if printf '%s' "$bj" | grep -q 'неизвестный глагол'; then
      case "$burl" in https://*|http://*)
        out2=$(bek_ssh_run "$bhost" "$bport" "update-agent $burl"); rc2=$?
        tail2=$(printf '%s' "$out2" | tail -n 4); bj2=$(bek_json "$out2")
        if [ "$rc2" -eq 0 ] && [ -n "$bj2" ] && printf '%s' "$bj2" | jq -e '.ok == true' >/dev/null 2>&1; then
          emit true update-agent-bek "бек был на старом агенте — обновил через HTTP (deploy-URL); дальше пойдёт релеем байтов" "\"bek\":\"$(json_esc "$bhost")\",\"via\":\"http-fallback\",\"tail\":\"$(json_esc "$tail2")\""
          audit update-agent-bek "$RAW" "ok-httpfallback bek=$bhost"; exit 0
        fi
        emit false update-agent-bek "старый агент бека (нет recv-agent); HTTP-фолбэк не прошёл (rc=$rc2): $(printf '%s' "$tail2" | tail -n1)" "\"bek\":\"$(json_esc "$bhost")\",\"rc\":$rc2,\"tail\":\"$(json_esc "$tail2")\""
        audit update-agent-bek "$RAW" "fail-httpfallback rc=$rc2 bek=$bhost"; exit 1 ;;
      *)
        emit false update-agent-bek "старый агент бека (нет recv-agent): переподними бек (bootstrap) один раз ИЛИ задай deploy-URL беку для разового HTTP-фолбэка" "\"bek\":\"$(json_esc "$bhost")\",\"need\":\"re-bootstrap-or-base_url\""
        audit update-agent-bek "$RAW" "fail-oldagent-nourl bek=$bhost"; exit 1 ;;
      esac
    fi
    emit false update-agent-bek "recv-agent на беке не прошёл (ssh rc=$rc): $(printf '%s' "$tail" | tail -n1)" "\"bek\":\"$(json_esc "$bhost")\",\"rc\":$rc,\"tail\":\"$(json_esc "$tail")\""
    audit update-agent-bek "$RAW" "fail rc=$rc bek=$bhost"; exit 1 ;;

  recv-agent)
    # НА БЕКЕ: принять deploy/ (base64 tar.gz) со stdin от exit (egress-ключ) и установить в
    # SCRIPT_DIR. Бек НЕ ходит в HTTP (надёжнее download). Установку гоним /tmp-копией, чтобы
    # не перетирать node-agent.sh под собой (как update-agent).
    blob=$(cat); [ -n "$blob" ] || { emit false recv-agent "пустой stdin (нет blob)"; audit recv-agent "<stdin>" no-blob; exit 2; }
    tmp=$(mktemp -d) || { emit false recv-agent "mktemp fail"; audit recv-agent "<stdin>" mktemp; exit 3; }
    if ! printf '%s' "$blob" | base64 -d 2>/dev/null | tar xzf - -C "$tmp" 2>/dev/null; then
      rm -rf "$tmp"; emit false recv-agent "blob не распаковался (не base64 tar.gz)"; audit recv-agent "<stdin>" bad-blob; exit 2
    fi
    [ -f "$tmp/node-agent.sh" ] || { rm -rf "$tmp"; emit false recv-agent "в blob нет node-agent.sh"; audit recv-agent "<stdin>" no-agent; exit 2; }
    inst=$(mktemp)
    cat > "$inst" <<INST
#!/bin/bash
# --remove-destination: отвязать (unlink) старый файл ПЕРЕД копией → новый inode. Бегущий
# node-agent.sh (этот самый процесс) держит прежний inode открытым → не прочитает недописанный
# файл под собой. Фолбэк на обычный cp, если coreutils без флага.
cp -a --remove-destination "$tmp"/. "$SCRIPT_DIR"/ 2>/dev/null \
  || cp -a "$tmp"/. "$SCRIPT_DIR"/ 2>/dev/null
chmod +x "$SCRIPT_DIR"/*.sh "$SCRIPT_DIR"/lib/*.sh 2>/dev/null; exit 0
INST
    bash "$inst" >/dev/null 2>&1; irc=$?
    rm -rf "$tmp" "$inst"
    if [ "$irc" -eq 0 ]; then emit true recv-agent "агент бека установлен (relay от exit)"; audit recv-agent "<stdin>" ok; exit 0
    else emit false recv-agent "установка не прошла (cp rc=$irc)"; audit recv-agent "<stdin>" inst-fail; exit 1; fi ;;

  *)
    emit false "$VERB" "неизвестный глагол (не в whitelist)"; audit "$VERB" "$RAW" unknown-verb; exit 2 ;;
esac
