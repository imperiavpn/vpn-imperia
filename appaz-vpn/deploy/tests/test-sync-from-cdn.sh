#!/bin/bash
# ============================================================================
# test-sync-from-cdn.sh — offline-тест глагола `sync-from-cdn` node-agent.sh
# (Фаза 2 CDN-шаблонов) без реальной БД панели и без SSH.
#
# Подставляет ФЕЙКОВЫЕ sqlite3/systemctl/flock в PATH (jq/base64 — реальные),
# поэтому РЕАЛЬНЫЙ node-agent.sh исполняется без изменений. Проверяет инвариант,
# ради которого верб и написан:
#   1) у КАЖДОГО from-cdn инбаунда сохраняется его уникальный path, всё остальное
#      stream_settings берётся из нода-части шаблона (node_stream);
#   2) dry_run=true → НИ одного UPDATE и НИ одного restart x-ui, только счётчики;
#   3) dry_run=false → UPDATE на каждый изменённый инбаунд + ОДИН restart x-ui;
#   4) инбаунд с пустым path пропускается (не клобберим);
#   5) уже совпадающий инбаунд не считается изменённым (идемпотентность).
# Запуск:  bash deploy/tests/test-sync-from-cdn.sh   (0 = все PASS; 1 = FAIL).
# sqlite3 на машине НЕ нужен — фейковый. CI (pytest) это не гоняет.
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../node-agent.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq для теста"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"

# Фейковый sqlite3: минимальная схема + строки from-cdn инбаундов из env FAKE_SS_<id>.
cat > "$BIN/sqlite3" <<'FAKE'
#!/bin/bash
sql="${@: -1}"
case "$sql" in
  *"PRAGMA table_info(inbounds)"*)
    i=0; for c in id user_id remark enable listen port protocol settings stream_settings tag; do echo "$i|$c|TEXT|0||0"; i=$((i+1)); done ;;
  *"SELECT id FROM inbounds WHERE protocol='vless'"*) printf '%s\n' ${FAKE_IDS:-} ;;
  *"SELECT stream_settings FROM inbounds WHERE id="*)
    idnum=$(printf '%s' "$sql" | grep -oE 'id=[0-9]+' | grep -oE '[0-9]+' | head -1)
    v="FAKE_SS_${idnum}"; printf '%s' "${!v:-}" ;;
  *"UPDATE inbounds SET stream_settings="*) echo "$sql" >> "$FAKE_STATE/updates.log" ;;
esac
FAKE
# systemctl restart x-ui — только считаем вызовы.
cat > "$BIN/systemctl" <<'FAKE'
#!/bin/bash
[ "$1" = restart ] && echo "restart $2" >> "$FAKE_STATE/restarts.log"
exit 0
FAKE
chmod +x "$BIN"/*

export PATH="$BIN:$PATH" FAKE_STATE="$STATE"
export XDB="$STATE/x-ui.db" XUI_RESULT="/nonexistent" XUI_DBTYPE=sqlite
export SCRIPT_DIR="$HERE/.." AGENT_LOG="$STATE/agent.log" AGENT_LOCK="$STATE/agent.lock"
touch "$XDB"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
reset(){ : > "$STATE/updates.log"; : > "$STATE/restarts.log"; }

# node_stream шаблона: path тут placeholder — верб подставит path КАЖДОГО инбаунда.
NS='{"network":"xhttp","security":"tls","xhttpSettings":{"mode":"packet-up","xPaddingKey":"NEWKEY","path":"/PLACEHOLDER"}}'
b64(){ printf '%s' "$1" | base64 -w0 2>/dev/null || printf '%s' "$1" | base64 | tr -d '\n'; }
# Запустить верб: $1=dry(true|false). node_stream — из $NS.
run_sync(){ local dry="$1" spec; spec=$(jq -cn --argjson ns "$NS" --argjson d "$dry" '{node_stream:$ns,dry_run:$d}'); bash "$AGENT" sync-from-cdn "$(b64 "$spec")"; }

# Два боевых from-cdn инбаунда с РАЗНЫМИ path + один с пустым path.
export FAKE_IDS="2 3 5"
export FAKE_SS_2='{"network":"xhttp","security":"tls","xhttpSettings":{"mode":"packet-up","xPaddingKey":"OLD","path":"/exit-2"}}'
export FAKE_SS_3='{"network":"xhttp","security":"tls","xhttpSettings":{"mode":"packet-up","xPaddingKey":"OLD","path":"/exit-3"}}'
export FAKE_SS_5='{"network":"xhttp","xhttpSettings":{"mode":"packet-up","path":""}}'   # пустой path → skip

echo "== dry_run=true: считаем, но НЕ пишем и НЕ рестартим =="
reset
out=$(run_sync true)
echo "$out" | jq -e '.ok==true and .verb=="sync-from-cdn"' >/dev/null && ok "ok=true" || bad "ok!=true ($out)"
echo "$out" | jq -e '.dry_run==true' >/dev/null && ok "dry_run=true в ответе" || bad "нет dry_run"
echo "$out" | jq -e '.scanned==3' >/dev/null && ok "scanned=3" || bad "scanned!=3 ($out)"
echo "$out" | jq -e '.updated==2' >/dev/null && ok "updated=2 (id5 с пустым path пропущен)" || bad "updated!=2 ($out)"
echo "$out" | jq -e '.skipped==1' >/dev/null && ok "skipped=1 (пустой path)" || bad "skipped!=1 ($out)"
[ ! -s "$STATE/updates.log" ] && ok "НИ одного UPDATE (dry)" || bad "dry писал UPDATE: $(cat "$STATE/updates.log")"
[ ! -s "$STATE/restarts.log" ] && ok "НИ одного restart (dry)" || bad "dry рестартил: $(cat "$STATE/restarts.log")"

echo "== dry_run=false: UPDATE каждому + path сохранён + ОДИН restart =="
reset
out=$(run_sync false)
echo "$out" | jq -e '.dry_run==false and .updated==2 and .restarted==true' >/dev/null && ok "updated=2, restarted=true" || bad "$out"
# path каждого инбаунда сохранён; xPaddingKey взят из шаблона (NEWKEY, не OLD)
grep -q 'WHERE id=2;' "$STATE/updates.log" && grep -q '/exit-2' "$STATE/updates.log" && ok "id2: UPDATE с /exit-2" || bad "id2 path не сохранён: $(cat "$STATE/updates.log")"
grep -q 'WHERE id=3;' "$STATE/updates.log" && grep -q '/exit-3' "$STATE/updates.log" && ok "id3: UPDATE с /exit-3" || bad "id3 path не сохранён"
grep -q 'NEWKEY' "$STATE/updates.log" && ok "механизм шаблона применён (NEWKEY)" || bad "шаблон не применён"
grep -q 'OLD' "$STATE/updates.log" && bad "старый механизм (OLD) просочился" || ok "старый механизм вытеснен"
grep -q 'WHERE id=5;' "$STATE/updates.log" && bad "id5 (пустой path) НЕ должен писаться" || ok "id5 пропущен (не клобберим)"
n=$(wc -l < "$STATE/restarts.log"); [ "$n" = 1 ] && ok "ровно 1 restart x-ui" || bad "рестартов $n (ждали 1)"

echo "== идемпотентность: инбаунд уже совпадает с шаблоном+path → не меняем =="
reset
export FAKE_IDS="9"
# stream_settings id=9 уже = node_stream шаблона с path /exit-9 (network проставлен)
export FAKE_SS_9='{"network":"xhttp","security":"tls","xhttpSettings":{"mode":"packet-up","xPaddingKey":"NEWKEY","path":"/exit-9"}}'
out=$(run_sync false)
echo "$out" | jq -e '.updated==0 and .scanned==1' >/dev/null && ok "updated=0 (уже совпадает)" || bad "$out"
[ ! -s "$STATE/updates.log" ] && ok "UPDATE не звался" || bad "лишний UPDATE: $(cat "$STATE/updates.log")"
[ ! -s "$STATE/restarts.log" ] && ok "restart не звался (нечего менять)" || bad "лишний restart"

echo "== гард: node_stream без xhttpSettings → ошибка, ничего не трогаем =="
reset
spec=$(jq -cn '{node_stream:{network:"tcp"},dry_run:false}')
out=$(bash "$AGENT" sync-from-cdn "$(b64 "$spec")")
echo "$out" | jq -e '.ok==false' >/dev/null && ok "ok=false (нет xhttpSettings)" || bad "$out"
[ ! -s "$STATE/updates.log" ] && ok "ничего не записано" || bad "писал при плохом шаблоне"

echo
[ "$FAILED" = 0 ] && { echo "ВСЕ ТЕСТЫ ПРОЙДЕНЫ"; exit 0; } || { echo "ЕСТЬ ПАДЕНИЯ"; exit 1; }
