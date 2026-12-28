#!/bin/bash
# ============================================================================
# migrate-unix-sockets.sh — переводит локальные хопы nginx→xray с TCP-loopback
# (127.0.0.1:PORT) на unix-сокеты (/run/xray/*.sock) на УЖЕ установленной ноде.
#
# ЗАЧЕМ: nginx и xray на одной машине — лишний loopback-TCP-хоп даёт накладные
# и держит открытыми локальные порты. Unix-сокет убирает и то, и другое.
#
# КАНАЛЫ (join-ключ — номер порта, поэтому Reality/Hysteria на :443 не тронуты):
#   exit-нода:  10000→ws1  10005→ws2  2053→grpc  10006→xhttp  (3x-ui-инбаунды)
#   bridge:     from-cdn (xHTTP, локальный порт, напр. 8003)  →  bridge
# Инбаунды на боевых нодах живут в 3x-ui — правим его БД + restart x-ui (он
# регенерит config.json). Тип БД берём как deploy.sh (install-result.env →
# /etc/default/x-ui): SQLite (/etc/x-ui/x-ui.db) ИЛИ PostgreSQL (psql -d xui).
# Легаси-standalone-мост — /usr/local/etc/xray/config.json через jq + restart xray.
#
# БЕЗОПАСНОСТЬ (прод, платящие юзеры!):
#   • ОДИН restart xray-core на ноду (смена listen = НЕ hot-reload → все каналы
#     ноды кратко падают ВМЕСТЕ) → делать в окно низкой нагрузки + TG-нотиф;
#   • после рестарта СВЕРЯЕМ, что сокеты поднялись; если нет — АВТООТКАТ listen
#     назад на 127.0.0.1 + restart, чтобы не оставить юзеров без VPN;
#   • /run — tmpfs (не переживает reboot) → ставим systemd RuntimeDirectory=xray
#     ДО смены listen, иначе первый reboot уронит каналы;
#   • nginx правится ПОСЛЕ рестарта xray (сокеты уже есть), `nginx -t` + откат.
#   • панель 3x-ui за nginx (https://127.0.0.1:PANEL) НЕ трогаем — её Go-веб-
#     сервер умеет только TCP (не xray-core).
#
# Запуск на ноде (root):   nohup bash migrate-unix-sockets.sh >/root/migrate.log 2>&1 </dev/null &
#                          tail -f /root/migrate.log   # nohup = переживёт обрыв SSH на рестарте
# Пилот одного канала:     bash migrate-unix-sockets.sh --only=10005   # только КАНАЛ 2
# Откат:                   bash migrate-unix-sockets.sh --revert [--only=10005]
# Синхронизировать nginx с БД (спасение, если прогон оборвался посреди — доводит
#   nginx до текущего listen в БД, БЕЗ рестарта xray):  …migrate-unix-sockets.sh --sync-nginx
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log(){ echo -e "${GREEN}[+]${NC} $*"; }
warn(){ echo -e "${YELLOW}[!]${NC} $*"; }
err(){ echo -e "${RED}[✗]${NC} $*" >&2; }
hdr(){ echo -e "\n${BLUE}══════ $* ══════${NC}"; }

DRY_RUN=0; REVERT=0; ONLY=""; SYNC_NGINX=0
while [ $# -gt 0 ]; do case "$1" in
  --dry-run)    DRY_RUN=1;;
  --revert)     REVERT=1;;
  --only)       shift; ONLY="${1:-}";;
  --only=*)     ONLY="${1#*=}";;
  --sync-nginx) SYNC_NGINX=1;;
  -h|--help)    sed -n '2,34p' "$0"; exit 0;;
  *) err "неизвестный аргумент: $1"; exit 1;;
esac; shift; done

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }
command -v jq >/dev/null 2>&1 || { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq </dev/null >/dev/null 2>&1 || true; }

# Пути (переопределяемы через env — для тестов; в проде дефолты).
RUN_DIR="${RUN_DIR:-/run/xray}"
XDB="${XDB:-/etc/x-ui/x-ui.db}"
XUI_RESULT="${XUI_RESULT:-/etc/x-ui/install-result.env}"
STANDALONE="${STANDALONE:-/usr/local/etc/xray/config.json}"
TS=$(date +%Y%m%d-%H%M%S)

# port → socket-basename
declare -A SOCK=( [10000]=ws1 [10005]=ws2 [2053]=grpc [10006]=xhttp )
sockpath(){ echo "$RUN_DIR/$1.sock"; }
# Имя сокета для порта: из карты, иначе bridge (from-cdn на нестандартном порту).
sockname(){ echo "${SOCK[$1]:-bridge}"; }

# ── Тип БД панели (sqlite|postgres) — как в deploy.sh ─────────────────────────
xui_dbtype(){
  local t=""
  [ -f "$XUI_RESULT" ] && t=$( set +u; set -a; . "$XUI_RESULT" >/dev/null 2>&1; printf '%s' "${XUI_DB_TYPE:-}" )
  [ -z "$t" ] && t=$(grep -oP 'XUI_DB_TYPE=\K\S+' /etc/default/x-ui 2>/dev/null || true)
  printf '%s' "${t:-sqlite}"
}
DBTYPE="$(xui_dbtype)"
db_cols(){  # имена колонок таблицы inbounds, по одной в строке
  if [ "$DBTYPE" = "postgres" ]; then
    db_exec "SELECT column_name FROM information_schema.columns WHERE table_name='inbounds';"
  else
    db_exec "PRAGMA table_info(inbounds);" | awk -F'|' '{print $2}'
  fi
}

# ── db_exec под нужный backend + проверка колонок listen/port ─────────────────
HAVE_DB=0
if [ "$DBTYPE" = "postgres" ]; then
  if command -v psql >/dev/null 2>&1; then
    db_exec(){ sudo -u postgres psql -d xui -tAc "$1" 2>/dev/null; }
  else
    err "XUI_DB_TYPE=postgres, но psql не найден — не могу править инбаунды."; exit 1
  fi
elif [ -f "$XDB" ] && command -v sqlite3 >/dev/null 2>&1; then
  db_exec(){ sqlite3 "$XDB" "$1" 2>/dev/null; }
fi
if declare -F db_exec >/dev/null 2>&1; then
  cols=" $(db_cols | tr '\n' ' ') "
  if [[ "$cols" == *" listen "* && "$cols" == *" port "* ]]; then HAVE_DB=1
  else warn "$DBTYPE: в inbounds нет колонок listen/port (cols:$cols) — БД-инбаунды пропущу."; fi
fi

# Порты bridge/from-cdn в БД 3x-ui (origin): инбаунд с remark ~ from-cdn на
# НЕстандартном порту (не из карты SOCK, напр. 8003). Матчим по remark — на
# форке он бывает "from-cdn | #N". sockname такого порта → bridge. Пусто, если
# БД нет или инбаунда нет. НЕ трогает легаси-standalone-мост (там другой tag).
db_bridge_ports(){
  [ "$HAVE_DB" = 1 ] || return 0
  db_exec "SELECT port FROM inbounds WHERE remark LIKE '%from-cdn%';" \
    | while read -r bp; do [ -n "$bp" ] && [ -z "${SOCK[$bp]:-}" ] && echo "$bp"; done
}
HAVE_STANDALONE=0
[ -f "$STANDALONE" ] && jq -e . "$STANDALONE" >/dev/null 2>&1 && HAVE_STANDALONE=1

[ "$HAVE_DB" = 1 ] || [ "$HAVE_STANDALONE" = 1 ] || { err "Не нашёл ни БД 3x-ui, ни standalone-config xray — нечего мигрировать."; exit 1; }

# ── Режим --sync-nginx: довести nginx до текущего состояния БД (xray НЕ трогаем) ─
# Спасение после обрыва посреди прогона (listen сменился, nginx — нет): читает
# listen каждого канала в БД и переписывает nginx под него (сокет↔127.0.0.1),
# затем nginx -t + reload. Рестарта xray нет → безопасно, без простоя.
if [ "$SYNC_NGINX" = 1 ]; then
  [ "$HAVE_DB" = 1 ] || { err "--sync-nginx: БД панели не прочиталась."; exit 1; }
  hdr "Синхронизация nginx с БД"
  RECON=()   # "port sockname want"  (want=sock|tcp)
  for p in "${!SOCK[@]}" $(db_bridge_ports); do
    [ -n "$(db_exec "SELECT 1 FROM inbounds WHERE port=$p LIMIT 1;")" ] || continue
    lv=$(db_exec "SELECT listen FROM inbounds WHERE port=$p LIMIT 1;")
    case "$lv" in /run/xray/*) RECON+=("$p $(sockname "$p") sock");; *) RECON+=("$p $(sockname "$p") tcp");; esac
  done
  [ "${#RECON[@]}" -gt 0 ] || { warn "нет известных каналов в БД — нечего синхронизировать."; exit 0; }
  for r in "${RECON[@]}"; do echo "  БД: порт $r"; done
  [ "$DRY_RUN" = 1 ] && { warn "DRY-RUN: nginx не трогаю."; exit 0; }
  declare -A NGF=()
  for r in "${RECON[@]}"; do
    p=$(awk '{print $1}' <<<"$r"); s=$(awk '{print $2}' <<<"$r")
    while read -r f; do [ -n "$f" ] && NGF["$f"]=1; done < <(grep -rlE --exclude='*.bak*' --exclude='*~' "(proxy_pass|grpc_pass)[^;]*(127\\.0\\.0\\.1:$p|unix:$(sockpath "$s"))" /etc/nginx/ 2>/dev/null)
  done
  [ "${#NGF[@]}" -gt 0 ] || { warn "nginx-локейшнов с этими каналами не нашёл."; exit 0; }
  for f in "${!NGF[@]}"; do
    cp -a "$f" "$f.bak.$TS"
    python3 - "$f" "${RECON[@]}" <<'PY'
import sys
f = sys.argv[1]; recon = sys.argv[2:]
s = open(f, encoding='utf-8').read(); orig = s
for r in recon:
    port, sname, want = r.split()[:3]
    sp = '/run/xray/%s.sock' % sname
    if want == 'sock':
        s = s.replace('http://127.0.0.1:%s' % port, 'http://unix:%s:' % sp)
        s = s.replace('grpc://127.0.0.1:%s' % port, 'grpc://unix:%s' % sp)
    else:
        s = s.replace('http://unix:%s:' % sp, 'http://127.0.0.1:%s' % port)
        s = s.replace('grpc://unix:%s' % sp, 'grpc://127.0.0.1:%s' % port)
if s != orig: open(f,'w',encoding='utf-8').write(s); print('    правлен: '+f)
else: print('    без изменений: '+f)
PY
  done
  if nginx -t 2>/dev/null; then systemctl reload nginx && log "nginx синхронизирован с БД."
  else err "nginx -t ПРОВАЛ — откат из .bak.$TS"; for f in "${!NGF[@]}"; do cp -a "$f.bak.$TS" "$f"; done
       nginx -t 2>/dev/null && systemctl reload nginx 2>/dev/null || true; exit 1; fi
  exit 0
fi

# ── Найти инбаунды-кандидаты (loopback-порты, ещё не на сокете) ───────────────
# Возвращает строки "backend port listenval": backend ∈ db|file
mapfile -t CAND < <(
  if [ "$HAVE_DB" = 1 ]; then
    for p in "${!SOCK[@]}" $(db_bridge_ports); do
      lv=$(db_exec "SELECT listen FROM inbounds WHERE port=$p LIMIT 1;")
      [ -n "$(db_exec "SELECT 1 FROM inbounds WHERE port=$p LIMIT 1;")" ] && echo "db $p ${lv:-<empty>}"
    done
  fi
  if [ "$HAVE_STANDALONE" = 1 ]; then
    # from-cdn (xhttp) + любой loopback-инбаунд из нашей карты портов
    jq -r '.inbounds[]? | select((.listen // "") | test("^(127\\.|$)")) | "\(.port) \(.listen // "<empty>") \(.tag // "")"' "$STANDALONE" \
      | while read -r p lv tag; do
          if [ -n "${SOCK[$p]:-}" ] || [ "$tag" = "from-cdn" ]; then echo "file $p $lv"; fi
        done
  fi
)

hdr "Роль ноды и каналы"
if [ "$HAVE_DB" = 1 ]; then
  [ "$DBTYPE" = postgres ] && echo "  БД 3x-ui:            postgres (psql -d xui)" || echo "  БД 3x-ui:            sqlite ($XDB)"
fi
[ "$HAVE_STANDALONE" = 1 ] && echo "  standalone xray:     $STANDALONE"
if [ "${#CAND[@]}" -eq 0 ]; then
  warn "Кандидатов не найдено (уже на сокетах / нет каналов)."
fi

# Отфильтровать уже-мигрированные (для forward) или уже-loopback (для revert)
TODO=()   # "backend port sockname"
for row in "${CAND[@]:-}"; do
  [ -n "$row" ] || continue
  backend=$(awk '{print $1}' <<<"$row"); port=$(awk '{print $2}' <<<"$row"); lv=$(awk '{print $3}' <<<"$row")
  sn=$(sockname "$port")
  if [ "$REVERT" = 1 ]; then
    case "$lv" in /run/xray/*) TODO+=("$backend $port $sn");; *) : ;; esac
  else
    case "$lv" in /*) : ;; *) TODO+=("$backend $port $sn");; esac
  fi
done

# --only=PORT: сузить до одного канала (пилот / точечный откат)
if [ -n "$ONLY" ]; then
  filtered=()
  for t in "${TODO[@]:-}"; do [ -n "$t" ] && [ "$(awk '{print $2}' <<<"$t")" = "$ONLY" ] && filtered+=("$t"); done
  TODO=("${filtered[@]:-}")
  [ -n "${TODO[0]:-}" ] || { err "--only=$ONLY: канала-кандидата на этом порту нет (уже в целевом состоянии? нет инбаунда?)."; exit 0; }
  log "--only=$ONLY: ограничиваюсь одним каналом."
fi

hdr "$([ "$REVERT" = 1 ] && echo 'ОТКАТ (сокет→127.0.0.1)' || echo 'МИГРАЦИЯ (127.0.0.1→сокет)')"
if [ "${#TODO[@]}" -eq 0 ]; then
  log "Нечего делать — все каналы уже в целевом состоянии. Выхожу."
  exit 0
fi
for t in "${TODO[@]}"; do
  b=$(awk '{print $1}' <<<"$t"); p=$(awk '{print $2}' <<<"$t"); s=$(awk '{print $3}' <<<"$t")
  if [ "$REVERT" = 1 ]; then echo "  [$b] порт $p:  $(sockpath "$s")  →  127.0.0.1:$p"
  else echo "  [$b] порт $p:  127.0.0.1:$p  →  $(sockpath "$s"),0666"; fi
done

if [ "$DRY_RUN" = 1 ]; then warn "DRY-RUN завершён. Ничего не менял."; exit 0; fi

# ── 1) RuntimeDirectory=xray (переживает reboot) + /run/xray сейчас ───────────
if [ "$REVERT" != 1 ]; then
  hdr "systemd RuntimeDirectory=xray + $RUN_DIR"
  install -d -m 0755 "$RUN_DIR"
  need_reload=0
  for unit in x-ui xray; do
    systemctl list-unit-files "${unit}.service" >/dev/null 2>&1 || continue
    dropdir="/etc/systemd/system/${unit}.service.d"; drop="$dropdir/10-xray-runtime-dir.conf"
    if [ ! -f "$drop" ] || ! grep -q 'RuntimeDirectory=xray' "$drop" 2>/dev/null; then
      mkdir -p "$dropdir"
      cat > "$drop" <<'UNIT'
[Service]
RuntimeDirectory=xray
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
UNIT
      need_reload=1; log "drop-in: $drop"
    fi
  done
  [ "$need_reload" = 1 ] && systemctl daemon-reload && log "daemon-reload выполнен."
fi

# ── 2) Смена listen у xray-инбаундов ─────────────────────────────────────────
db_bak_done=0; file_bak_done=0; touched_db=0; touched_file=0
apply_listen(){ # $1 backend  $2 port  $3 newlisten
  local b="$1" p="$2" nl="$3"
  if [ "$b" = db ]; then
    if [ "$db_bak_done" = 0 ]; then
      # sqlite: доп. файловый бэкап; postgres: откат идёт SQL-запросом (OLD_LISTEN)
      [ "$DBTYPE" != postgres ] && [ -f "$XDB" ] && cp -a "$XDB" "$XDB.bak.$TS" && log "бэкап БД: $XDB.bak.$TS"
      db_bak_done=1
    fi
    db_exec "UPDATE inbounds SET listen='$nl' WHERE port=$p;" >/dev/null && touched_db=1
  else
    [ "$file_bak_done" = 0 ] && { cp -a "$STANDALONE" "$STANDALONE.bak.$TS"; file_bak_done=1; log "бэкап config: $STANDALONE.bak.$TS"; }
    local tmp; tmp=$(mktemp)
    jq --argjson p "$p" --arg nl "$nl" '(.inbounds[] | select(.port==$p) | .listen) = $nl' "$STANDALONE" > "$tmp" \
      && mv "$tmp" "$STANDALONE" && touched_file=1 || rm -f "$tmp"
  fi
}
# Снимок текущего listen у db-портов — для АВТООТКАТА SQL-запросом (нужно и для
# postgres, где нет файла БД для cp). Только при forward-миграции.
declare -A OLD_LISTEN=()
if [ "$REVERT" != 1 ] && [ "$HAVE_DB" = 1 ]; then
  for t in "${TODO[@]}"; do
    tb=$(awk '{print $1}' <<<"$t"); tp=$(awk '{print $2}' <<<"$t")
    [ "$tb" = db ] && OLD_LISTEN[$tp]="$(db_exec "SELECT listen FROM inbounds WHERE port=$tp LIMIT 1;")"
  done
fi

hdr "Правка listen"
for t in "${TODO[@]}"; do
  b=$(awk '{print $1}' <<<"$t"); p=$(awk '{print $2}' <<<"$t"); s=$(awk '{print $3}' <<<"$t")
  if [ "$REVERT" = 1 ]; then apply_listen "$b" "$p" "127.0.0.1"
  else apply_listen "$b" "$p" "$(sockpath "$s"),0666"; fi
  log "  listen порта $p обновлён."
done

# ── 3) ОДИН рестарт затронутого xray-core ────────────────────────────────────
hdr "Рестарт xray-core (все каналы ноды кратко недоступны)"
[ "$touched_db" = 1 ]   && { systemctl restart x-ui && log "x-ui перезапущен."; }
[ "$touched_file" = 1 ] && { systemctl restart xray && log "xray перезапущен."; }
sleep 2

# ── 4) Сверка: сокеты поднялись? иначе АВТООТКАТ ──────────────────────────────
if [ "$REVERT" != 1 ]; then
  hdr "Проверка сокетов ($RUN_DIR)"
  missing=()
  for t in "${TODO[@]}"; do
    s=$(awk '{print $3}' <<<"$t"); sp=$(sockpath "$s")
    if ss -xlnH 2>/dev/null | grep -q "$sp" || [ -S "$sp" ]; then log "  слушает: $sp"
    else missing+=("$sp"); err "  НЕТ сокета: $sp"; fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    err "Сокеты не поднялись → АВТООТКАТ listen на прежние значения."
    if [ "$touched_db" = 1 ]; then
      for t in "${TODO[@]}"; do
        rb=$(awk '{print $1}' <<<"$t"); rp=$(awk '{print $2}' <<<"$t")
        [ "$rb" = db ] && db_exec "UPDATE inbounds SET listen='${OLD_LISTEN[$rp]:-127.0.0.1}' WHERE port=$rp;" >/dev/null
      done
      systemctl restart x-ui
    fi
    [ "$file_bak_done" = 1 ] && { cp -a "$STANDALONE.bak.$TS" "$STANDALONE"; systemctl restart xray; }
    err "Откат выполнен. Каналы вернулись на прежний listen. Пришли вывод — разберёмся."
    exit 1
  fi
fi

# ── 5) Правка nginx: найти файлы с 127.0.0.1:PORT и перецелить ────────────────
hdr "nginx: перецеливаю proxy_pass/grpc_pass"
declare -A NG_FILES=()
for t in "${TODO[@]}"; do
  p=$(awk '{print $2}' <<<"$t"); s=$(awk '{print $3}' <<<"$t")
  if [ "$REVERT" = 1 ]; then patt="unix:$(sockpath "$s"):?"; else patt="127\\.0\\.0\\.1:$p"; fi
  while read -r f; do [ -n "$f" ] && NG_FILES["$f"]=1; done < <(grep -rlE --exclude='*.bak*' --exclude='*~' "(proxy_pass|grpc_pass)[^;]*(127\\.0\\.0\\.1:$p|unix:$(sockpath "$s"))" /etc/nginx/ 2>/dev/null)
done
if [ "${#NG_FILES[@]}" -eq 0 ]; then
  warn "Не нашёл nginx-локейшнов с этими портами — правь вручную/уже на сокете."
else
  for f in "${!NG_FILES[@]}"; do
    cp -a "$f" "$f.bak.$TS"
    python3 - "$f" "$REVERT" "${TODO[@]}" <<'PY'
import sys
f, revert = sys.argv[1], sys.argv[2] == '1'
todo = sys.argv[3:]
s = open(f, encoding='utf-8').read(); orig = s
for t in todo:
    _, port, sname = t.split()[:3]
    sp = '/run/xray/%s.sock' % sname
    if revert:
        s = s.replace('http://unix:%s:' % sp, 'http://127.0.0.1:%s' % port)
        s = s.replace('grpc://unix:%s' % sp, 'grpc://127.0.0.1:%s' % port)
    else:
        s = s.replace('http://127.0.0.1:%s' % port, 'http://unix:%s:' % sp)
        s = s.replace('grpc://127.0.0.1:%s' % port, 'grpc://unix:%s' % sp)
if s != orig:
    open(f, 'w', encoding='utf-8').write(s)
    print('    правлен: ' + f)
else:
    print('    без изменений: ' + f)
PY
  done
fi

# ── 6) nginx -t + reload (откат при провале) ─────────────────────────────────
hdr "nginx -t + reload"
if nginx -t 2>/dev/null; then
  systemctl reload nginx && log "nginx перезагружен."
else
  err "nginx -t ПРОВАЛ — откатываю nginx из .bak.$TS"
  for f in "${!NG_FILES[@]}"; do cp -a "$f.bak.$TS" "$f"; done
  nginx -t 2>/dev/null && systemctl reload nginx 2>/dev/null || true
  err "nginx откачен. xray-listen оставлен как есть (сокеты живы) — проверь конфиг nginx."
  exit 1
fi

hdr "Готово"
if [ "$REVERT" = 1 ]; then
  echo "Каналы возвращены на 127.0.0.1. (drop-in RuntimeDirectory=xray оставлен — безвреден.)"
else
  echo "Каналы переведены на unix-сокеты в $RUN_DIR."
  echo "ПРОВЕРЬ: реальным клиентом (данные ходят, не только connect) и ПОСЛЕ reboot."
  echo "Диагностика: ss -xlp | grep xray   |   node-doctor.sh"
  echo "Откат: bash $0 --revert"
fi
