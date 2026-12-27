#!/bin/bash
# ============================================================================
# xui-db.sh — общий хелпер доступа к БД панели 3x-ui (sqlite | postgres).
#
# Источник истины по типу БД — /etc/x-ui/install-result.env (XUI_DB_TYPE),
# фолбэк /etc/default/x-ui; тот же детект, что в migrate-unix-sockets.sh
# (пока НЕ рефакторим тот скрипт на этот lib — он стабилен; общий хелпер
# заведён для node-agent.sh, migrate переведём отдельным коммитом позже).
#
# Sourceable:
#   source .../deploy/lib/xui-db.sh
#   xui_db_init || exit 1          # детект типа + проверка inbounds(listen,port)
#   db_exec "SELECT port FROM inbounds WHERE port=10443 LIMIT 1;"
#   db_cols inbounds               # имена колонок, по одной в строке
#
# ENV (переопределяемы для тестов; в проде дефолты):
#   XDB          путь к sqlite-БД        (дефолт /etc/x-ui/x-ui.db)
#   XUI_RESULT   install-result.env      (дефолт /etc/x-ui/install-result.env)
#   XUI_PG_DB    имя postgres-БД панели  (дефолт xui)
#   XUI_DBTYPE   форс-тип (sqlite|postgres) — иначе детектится сам
#
# После xui_db_init:  $XUI_DBTYPE ∈ {sqlite, postgres}; db_exec/db_cols готовы.
# Возврат xui_db_init: 0 — БД доступна и в inbounds есть listen+port; иначе 1
#   (диагностика в stderr; вызывающий сам решает как реагировать).
# ============================================================================

XDB="${XDB:-/etc/x-ui/x-ui.db}"
XUI_RESULT="${XUI_RESULT:-/etc/x-ui/install-result.env}"
XUI_PG_DB="${XUI_PG_DB:-xui}"

# Ground-truth-проба типа БД, когда явного XUI_DB_TYPE нет: вернуть 'postgres', если у
# панели есть postgres-БД xui с НЕПУСТОЙ inbounds; иначе 'sqlite', если sqlite-файл с
# НЕПУСТОЙ inbounds; иначе '' (вызывающий подставит дефолт sqlite = прежнее поведение).
# Зачем: без этого фолбэк был слепой 'sqlite' — на postgres-ноде без XUI_DB_TYPE, где
# рядом лежит легаси /etc/x-ui/x-ui.db, create-inbound писал INSERT в sqlite (свой SELECT
# его видел → «уже есть»), а панель на postgres инбаунд не отдавала (боевой баг #2/#3).
# Определяем по ФАКТУ — где реально лежат инбаунды; postgres главнее (его заводят только
# на нагруженных нодах и только с данными).
_xui_probe_dbtype(){
  local n
  if command -v psql >/dev/null 2>&1; then
    n=$(sudo -u postgres psql -d "$XUI_PG_DB" -tAc "SELECT count(*) FROM inbounds;" 2>/dev/null | tr -dc '0-9')
    if [ -n "$n" ] && [ "$n" -gt 0 ] 2>/dev/null; then printf 'postgres'; return; fi
  fi
  if [ -f "$XDB" ] && command -v sqlite3 >/dev/null 2>&1; then
    n=$(sqlite3 "$XDB" "SELECT count(*) FROM inbounds;" 2>/dev/null | tr -dc '0-9')
    if [ -n "$n" ] && [ "$n" -gt 0 ] 2>/dev/null; then printf 'sqlite'; return; fi
  fi
  printf ''
}

# Тип БД панели: форс из $XUI_DBTYPE, иначе install-result.env → /etc/default/x-ui, иначе
# ground-truth-проба (НЕ слепой sqlite — см. _xui_probe_dbtype), иначе дефолт sqlite.
xui_dbtype(){
  local t="${XUI_DBTYPE:-}"
  if [ -z "$t" ] && [ -f "$XUI_RESULT" ]; then
    # env-файл может ссылаться на неустановленные переменные — глушим set -u
    t=$( set +u; set -a; . "$XUI_RESULT" >/dev/null 2>&1; printf '%s' "${XUI_DB_TYPE:-}" )
  fi
  [ -z "$t" ] && t=$(grep -oP 'XUI_DB_TYPE=\K\S+' /etc/default/x-ui 2>/dev/null || true)
  [ -z "$t" ] && t=$(_xui_probe_dbtype)
  printf '%s' "${t:-sqlite}"
}

# Выполнить SQL. stdout = результат (tab/pipe-separated, без заголовков).
db_exec(){
  if [ "${XUI_DBTYPE:-sqlite}" = postgres ]; then
    sudo -u postgres psql -d "$XUI_PG_DB" -tAc "$1" 2>/dev/null
  else
    sqlite3 "$XDB" "$1" 2>/dev/null
  fi
}

# Имена колонок таблицы, по одной в строке.
db_cols(){
  local tbl="${1:-inbounds}"
  if [ "${XUI_DBTYPE:-sqlite}" = postgres ]; then
    db_exec "SELECT column_name FROM information_schema.columns WHERE table_name='$tbl';"
  else
    db_exec "PRAGMA table_info($tbl);" | awk -F'|' '{print $2}'
  fi
}

# Из желаемых колонок оставить только РЕАЛЬНО существующие в таблице (CSV, порядок
# сохранён). Устойчивость к версии форка: у части форков нет enable/sniffing/allocate/
# tag → SELECT по несуществующей колонке падает целиком. $1 — таблица, $2 — желаемые
# через пробел. (Тот же приём, что в db_insert_inbound; вынесен для dump-config.)
db_select_cols(){
  local tbl="$1" want="$2" have c out=""
  have=" $(db_cols "$tbl" | tr '\n' ' ') "
  for c in $want; do
    case "$have" in *" $c "*) out="$out${out:+,}$c";; esac
  done
  printf '%s' "$out"
}

# Детект типа + проверка доступности inbounds(listen,port). 0 ok / 1 нет.
xui_db_init(){
  XUI_DBTYPE="$(xui_dbtype)"
  export XUI_DBTYPE
  if [ "$XUI_DBTYPE" = postgres ]; then
    command -v psql >/dev/null 2>&1 || { echo "xui-db: postgres, но psql не найден" >&2; return 1; }
  else
    [ -f "$XDB" ] || { echo "xui-db: sqlite-БД не найдена: $XDB" >&2; return 1; }
    command -v sqlite3 >/dev/null 2>&1 || { echo "xui-db: sqlite3 не найден" >&2; return 1; }
  fi
  local cols; cols=" $(db_cols inbounds | tr '\n' ' ') "
  case "$cols" in *" listen "*) : ;; *) echo "xui-db: в inbounds нет listen (cols:$cols)" >&2; return 1;; esac
  case "$cols" in *" port "*) return 0 ;; *) echo "xui-db: в inbounds нет port (cols:$cols)" >&2; return 1;; esac
}

# SQL-эскейп одинарных кавычек (стандарт: ' → ''), для обоих бэкендов.
sql_esc(){ printf '%s' "$1" | sed "s/'/''/g"; }

# Одна строка SELECT → JSON-объект одной строкой (native, TEXT-колонки останутся
# JSON-СТРОКАМИ — вызывающий парсит их вторым проходом). $1 — SELECT с LIMIT 1 сам.
# Пусто → пустой вывод. Требует xui_db_init. Для dump-config (эталоны инбаундов).
db_row_json(){
  if [ "${XUI_DBTYPE:-sqlite}" = postgres ]; then
    db_exec "SELECT row_to_json(t) FROM ($1) t;"
  else
    sqlite3 -json "$XDB" "$1;" 2>/dev/null | jq -c '.[0] // empty' 2>/dev/null
  fi
}

# Идемпотентный INSERT инбаунда в 3x-ui из JSON-спеки (см. node_orchestrator).
# Требует предварительного xui_db_init. НЕ рестартит x-ui (рестарт — на вызывающем,
# чтобы origin-add-exit сделал ОДИН рестарт на все правки). Возврат:
#   0 — вставлен; 2 — уже есть (по порту, идемпотентно); 1 — ошибка.
# Диагностика в stderr; stdout молчит (вызывающий сам emit'ит).
db_insert_inbound(){
  local json="$1" port proto
  command -v jq >/dev/null 2>&1 || { echo "db_insert_inbound: нет jq" >&2; return 1; }
  printf '%s' "$json" | jq -e . >/dev/null 2>&1 || { echo "db_insert_inbound: спека не JSON" >&2; return 1; }
  port=$(jq -r '.port // empty' <<<"$json"); proto=$(jq -r '.protocol // empty' <<<"$json")
  { [ -n "$port" ] && [ -n "$proto" ]; } || { echo "db_insert_inbound: нет port/protocol" >&2; return 1; }
  [[ "$port" =~ ^[0-9]+$ ]] || { echo "db_insert_inbound: port не число: $port" >&2; return 1; }
  # Целевой владелец инбаунда: как у ДРУГИХ инбаундов ноды (тот же админ панели; НЕ по
  # нашему порту — чтобы не принять за эталон ошибочно созданную ранее строку), фолбэк —
  # первый юзер, затем 1. Хардкод 1 ломал видимость: форк 3x-ui скоупит inbounds/list по
  # юзеру API-токена → инбаунд с user_id=1 при админе user_id=2 СКРЫТ в панели/API
  # (боевой баг #2/#3 — xray-ядро его грузит, а панель прячет).
  local uid existing_uid
  uid=$(db_exec "SELECT user_id FROM inbounds WHERE user_id IS NOT NULL AND port<>$port ORDER BY id LIMIT 1;" | tr -dc '0-9')
  [ -z "$uid" ] && uid=$(db_exec "SELECT id FROM users ORDER BY id LIMIT 1;" | tr -dc '0-9')
  [ -z "$uid" ] && uid=1
  # Инбаунд на этом порту уже есть → идемпотентность + САМО-РЕМОНТ владельца: создан
  # старой версией с user_id=1 и потому скрыт → чиним UPDATE'ом (панель увидит), НЕ
  # плодим дубль. rc=3 — починили (вызывающий рестартит x-ui); rc=2 — есть, владелец ок.
  if [ -n "$(db_exec "SELECT 1 FROM inbounds WHERE port=$port LIMIT 1;")" ]; then
    existing_uid=$(db_exec "SELECT user_id FROM inbounds WHERE port=$port ORDER BY id LIMIT 1;" | tr -dc '0-9')
    # САМО-РЕМОНТ enable: инбаунд на этом порту ЕСТЬ, но ВЫКЛЮЧЕН → xray не поднимает его
    # listen (сокет не создаётся) → exit/обход «связан, но мёртв» на панели и у клиента
    # (боевой кейс ноя-2026: churn clean-exits/relink оставил disabled from-cdn инбаунд,
    # db_insert видел «exists» по порту и НЕ чинил enable → from-cdn-<id>.sock отсутствовал).
    # Колонка enable есть не у всех форков — проверяем наличие.
    local _en_fixed=0 _cur_en
    case " $(db_cols inbounds | tr '\n' ' ') " in
      *" enable "*)
        _cur_en=$(db_exec "SELECT enable FROM inbounds WHERE port=$port ORDER BY id LIMIT 1;" | tr -d '[:space:]')
        case "$_cur_en" in
          0|f|false|FALSE|no|NO)
            db_exec "UPDATE inbounds SET enable=$([ "$XUI_DBTYPE" = postgres ] && echo true || echo 1) WHERE port=$port;" >/dev/null
            _en_fixed=1 ;;
        esac ;;
    esac
    if [ -n "$existing_uid" ] && [ "$existing_uid" != "$uid" ]; then
      db_exec "UPDATE inbounds SET user_id=$uid WHERE port=$port;" >/dev/null
      return 3
    fi
    [ "$_en_fixed" = 1 ] && return 3   # включили выключенный → вызывающий рестартит x-ui
    return 2
  fi
  local listen remark tag settings stream sniff alloc enable_val
  listen=$(jq -r '.listen // ""' <<<"$json"); remark=$(jq -r '.remark // ""' <<<"$json")
  tag=$(jq -r '.tag // ("inbound-" + (.port|tostring))' <<<"$json")
  settings=$(jq -c '.settings // {}' <<<"$json"); stream=$(jq -c '.stream_settings // {}' <<<"$json")
  sniff=$(jq -c '.sniffing // {}' <<<"$json"); alloc=$(jq -c '.allocate // {}' <<<"$json")
  enable_val=$([ "$XUI_DBTYPE" = postgres ] && echo true || echo 1)
  # Желаемые колонки → SQL-значение (строки в кавычках, эскейп). Вставляем только
  # реально существующие (устойчивость к версии форка 3x-ui).
  declare -A COLVAL=(
    [user_id]="$uid" [up]=0 [down]=0 [total]=0 [expiry_time]=0 [port]="$port"
    [enable]="$enable_val"
    [remark]="'$(sql_esc "$remark")'" [listen]="'$(sql_esc "$listen")'"
    [protocol]="'$(sql_esc "$proto")'" [tag]="'$(sql_esc "$tag")'"
    [settings]="'$(sql_esc "$settings")'" [stream_settings]="'$(sql_esc "$stream")'"
    [sniffing]="'$(sql_esc "$sniff")'" [allocate]="'$(sql_esc "$alloc")'"
  )
  local have cols=() vals=() c; have=" $(db_cols inbounds | tr '\n' ' ') "
  for c in user_id up down total remark enable expiry_time listen port protocol settings stream_settings tag sniffing allocate; do
    case "$have" in *" $c "*) cols+=("$c"); vals+=("${COLVAL[$c]}");; esac
  done
  local oifs="$IFS"; IFS=,; local collist="${cols[*]}" vallist="${vals[*]}"; IFS="$oifs"
  db_exec "INSERT INTO inbounds ($collist) VALUES ($vallist);" >/dev/null
  [ -n "$(db_exec "SELECT 1 FROM inbounds WHERE port=$port LIMIT 1;")" ] \
    || { echo "db_insert_inbound: INSERT не подтвердился (порт $port)" >&2; return 1; }
  return 0
}

# Сделать ВСЕ инбаунды видимыми панели (баг «занят id 1, а в панели пусто»). Форк 3x-ui
# скоупит inbounds/list по user_id токена → инбаунд с ЧУЖИМ user_id СКРЫТ (xray-ядро его
# грузит, панель прячет). Выставляем всем user_id как у БОЛЬШИНСТВА инбаундов (= юзер
# админ-токена, который их и так видит), фолбэк — первый users.id, затем 1. НЕ рестартит
# x-ui (на вызывающем). Печатает "<uid> <changed>" (сколько строк поправлено). Портабельно
# sqlite+postgres: `<> uid OR IS NULL` (у `IS NOT` разный смысл в двух БД).
db_unhide_inbounds(){
  local uid changed
  uid=$(db_exec "SELECT user_id FROM inbounds WHERE user_id IS NOT NULL GROUP BY user_id ORDER BY COUNT(*) DESC LIMIT 1;" | tr -dc '0-9')
  [ -z "$uid" ] && uid=$(db_exec "SELECT id FROM users ORDER BY id LIMIT 1;" | tr -dc '0-9')
  [ -z "$uid" ] && uid=1
  changed=$(db_exec "SELECT count(*) FROM inbounds WHERE user_id <> $uid OR user_id IS NULL;" | tr -dc '0-9')
  [ -z "$changed" ] && changed=0
  if [ "$changed" != 0 ]; then
    db_exec "UPDATE inbounds SET user_id=$uid WHERE user_id <> $uid OR user_id IS NULL;" >/dev/null
  fi
  echo "$uid $changed"
}

# Значение настройки xray-шаблона в settings-таблице (Настройки → Xray Configs).
db_get_setting(){ db_exec "SELECT value FROM settings WHERE key='$(sql_esc "$1")' LIMIT 1;"; }
db_set_setting(){ db_exec "UPDATE settings SET value='$(sql_esc "$2")' WHERE key='$(sql_esc "$1")';"; }

# Автодетект ключа xray-шаблона (аутбаунды/маршруты origin). Mainline 3x-ui —
# 'xrayTemplateConfig'; иначе первая settings-строка с outbounds+routing. Пусто → 1.
db_find_template_key(){
  [ -n "$(db_exec "SELECT 1 FROM settings WHERE key='xrayTemplateConfig' LIMIT 1;")" ] \
    && { echo xrayTemplateConfig; return 0; }
  local k; k=$(db_exec "SELECT key FROM settings WHERE value LIKE '%\"outbounds\"%' AND value LIKE '%\"routing\"%' LIMIT 1;")
  [ -n "$k" ] && { echo "$k"; return 0; }
  return 1
}

# Найти ключ xray-шаблона ИЛИ засидить его, если строки в settings нет. На
# ВАНИЛЬНОЙ ноде (exit, где админ никогда не открывал «Xray Configs») 3x-ui
# держит шаблон КОМПИЛИРОВАННЫМ дефолтом — строки `xrayTemplateConfig` в settings
# НЕТ, и db_find_template_key возвращает пусто (боевой баг: origin-нода шаблон
# имеет — deploy.sh ROLE=bridge его кастомизирует — а exit-ноды нет). Тогда
# засидиваем `xrayTemplateConfig` из ЖИВОГО сгенерированного конфига (тот же, что
# читает xray): сохраняем текущее поведение ноды (outbounds/routing/policy/dns/
# log/api) и вырезаем КЛИЕНТСКИЕ инбаунды — их 3x-ui до-инжектит из БД, а api-
# инбаунд (dokodemo-door, tag=api) оставляем (он часть шаблона, иначе панель
# потеряет статистику). Итог совпадает с исходным дефолт-шаблоном + наши правки.
# Возврат: имя ключа (echo) + rc 0; rc 1 — не нашли и не смогли засидить.
db_ensure_template_key(){
  local k; k=$(db_find_template_key) && { printf '%s' "$k"; return 0; }
  command -v jq >/dev/null 2>&1 || return 1
  # Кандидаты живого конфига (переопределяемы для offline-теста; в проде — дефолт,
  # тот же список путей, что в node-doctor.sh/bind-nginx-ip.sh).
  local live="" c
  for c in ${XUI_LIVE_CONFIGS:-/usr/local/x-ui/bin/config.json /etc/x-ui/config.json /usr/local/x-ui/config.json /usr/local/etc/xray/config.json}; do
    [ -f "$c" ] && jq -e . "$c" >/dev/null 2>&1 && { live="$c"; break; }
  done
  [ -n "$live" ] || return 1
  local seed
  seed=$(jq -c '
    .inbounds = [ (.inbounds // [])[]
                  | select((.tag=="api") or (.protocol=="dokodemo-door")) ]
  ' "$live") || return 1
  printf '%s' "$seed" | jq -e '.outbounds' >/dev/null 2>&1 || return 1
  db_exec "INSERT INTO settings (key, value) VALUES ('xrayTemplateConfig', '$(sql_esc "$seed")');" >/dev/null
  [ -n "$(db_exec "SELECT 1 FROM settings WHERE key='xrayTemplateConfig' LIMIT 1;")" ] || return 1
  printf 'xrayTemplateConfig'
  return 0
}

# Убрать из settings.clients инбаунда $1 ОРФАНОВ — клиентов, у которых НЕТ строки в
# client_traffics (реестре панели). Это одноразовая уборка мусора от прежней ошибки
# (клиента писали сырым SQL только в settings без реестра): панель такого клиента не
# видит и не удаляет, а 3x-ui API `addClient` падает «email already in use», а
# `delClient` его не снимает (ключуется по client_traffics, которого нет). После уборки
# бэкенд-API добавляет клиента начисто (и settings, и реестр). ЗДОРОВЫХ клиентов (есть
# client_traffics) НЕ трогает → на healthy-ноде no-op (клиента вешает API-«exists»).
# ⚠️ Зовётся ТОЛЬКО для lifeline-инбаунда (там лишь общий lifeline-клиент); на обычные
# инбаунды с device/Hysteria-клиентами НЕ натравливать. Требует xui_db_init.
# Возврат: число удалённых (stdout); rc 0.
db_drop_orphan_clients(){
  local iid="$1" cur new before after reg regjson
  [[ "$iid" =~ ^[0-9]+$ ]] || { printf 0; return 0; }
  command -v jq >/dev/null 2>&1 || { printf 0; return 0; }
  cur=$(db_exec "SELECT settings FROM inbounds WHERE id=$iid LIMIT 1;")
  [ -n "$cur" ] || { printf 0; return 0; }
  printf '%s' "$cur" | jq -e . >/dev/null 2>&1 || { printf 0; return 0; }
  before=$(printf '%s' "$cur" | jq '(.clients // []) | length')
  [ "${before:-0}" -gt 0 ] 2>/dev/null || { printf 0; return 0; }
  # email'ы, у которых ЕСТЬ реестровая строка на этом инбаунде → их ОСТАВЛЯЕМ
  reg=$(db_exec "SELECT email FROM client_traffics WHERE inbound_id=$iid;")
  regjson=$(printf '%s\n' "$reg" | jq -R . | jq -sc 'map(select(length>0))') || regjson='[]'
  new=$(printf '%s' "$cur" | jq -c --argjson reg "$regjson" '
    (.clients //= [])
    | .clients |= map(select(((.email // "")) as $e | ($reg | index($e)) != null))
  ') || { printf 0; return 0; }
  after=$(printf '%s' "$new" | jq '(.clients // []) | length')
  if [ "${after:-0}" -lt "${before:-0}" ]; then
    db_exec "UPDATE inbounds SET settings='$(sql_esc "$new")' WHERE id=$iid;" >/dev/null
    printf '%s' "$((before - after))"
  else
    printf 0
  fi
  return 0
}

# NB: un-smear (снятие нашего мостового клиента с ЧУЖИХ инбаундов) больше НЕ делается сырым
# SQL здесь — это делает БЭКЕНД через 3x-ui API delClient (`_purge_email_from_others` в
# panel/xray_api.py). Причина: прямой UPDATE больших settings на postgres НЕ обновлял
# in-memory-вью 3x-ui, и addClient всё равно падал «email already in use» (боевой баг nl).
# API-путь авторитетен: панель сама переписывает settings+client_traffics и перечитывает
# конфиг. Здесь оставлен только db_drop_orphan_clients (маленький settings lifeline-инбаунда).

# ВРЕМЕННАЯ read-only ДИАГНОСТИКА: где в СЫРОЙ БД ноды сидит наш email ($1, дефолт lifeline) —
# в реестре client_traffics и в settings.clients каждого инбаунда. Ничего не меняет.
# stdout — компактно "ct=[<inbound_id,...>] set=[<inbound_id,...>]". Показывается в поповере
# make-lifeline: сравнив её с тем, что видит бэкенд через API-вью, ловим рассинхрон вью↔DB
# (главный подозреваемый «email already in use»). rc 0 всегда.
db_lifeline_diag(){
  local email="${1:-lifeline}" ct setids esc
  esc=$(sql_esc "$email")
  ct=$(db_exec "SELECT inbound_id FROM client_traffics WHERE email='$esc' ORDER BY inbound_id;" 2>/dev/null | tr '\n' ',' | tr -d '[:space:]' | sed 's/,$//')
  # инбаунды, где в settings JSON встречается "email": "<email>" (pretty ИЛИ compact формат)
  setids=$(db_exec "SELECT id FROM inbounds WHERE settings LIKE '%\"email\": \"$esc\"%' OR settings LIKE '%\"email\":\"$esc\"%' ORDER BY id;" 2>/dev/null | tr '\n' ',' | tr -d '[:space:]' | sed 's/,$//')
  printf 'ct=[%s] set=[%s]' "$ct" "$setids"
  return 0
}

