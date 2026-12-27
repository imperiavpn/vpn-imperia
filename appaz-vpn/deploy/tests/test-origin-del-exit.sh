#!/bin/bash
# ============================================================================
# test-origin-del-exit.sh — offline-тест глагола `origin-del-exit` node-agent.sh
# (Task A: чистка недействительных связей origin↔exit) без реальной БД и SSH.
#
# Подставляет ФЕЙКОВЫЕ sqlite3/systemctl в PATH (jq/base64 — реальные), поэтому
# РЕАЛЬНЫЙ node-agent.sh исполняется без изменений. Проверяет инварианты верба:
#   1) из xray-шаблона удаляется outbound to-exit-<eid> И его routing-правило,
#      а ДРУГИЕ to-exit-* остаются (jq-анти-коллизия: to-exit-5 ≠ to-exit-50);
#   2) from-cdn инбаунд(ы) удаляются (DELETE по remark LIKE '%| #<eid>');
#   3) --no-restart → restarted=false (x-ui не трогаем), иначе один restart;
#   4) идемпотентность: нечего удалять (cnt=0 + нет to-exit в шаблоне) →
#      «уже не связан», restarted=false, НИ одного UPDATE/restart;
#   5) плохой exit_id (не число) → ok=false, ничего не трогаем.
# Запуск:  bash deploy/tests/test-origin-del-exit.sh   (0 = PASS; 1 = FAIL).
# sqlite3 на машине НЕ нужен — фейковый. CI (pytest) это не гоняет.
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../node-agent.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq для теста"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"

# Фейковый sqlite3: отвечает на запросы origin-del-exit. COUNT — из $FAKE_CNT,
# шаблон — из $FAKE_TMPL; DELETE и UPDATE логируем (UPDATE'нутый шаблон → newtmpl.json).
cat > "$BIN/sqlite3" <<'FAKE'
#!/bin/bash
sql="${@: -1}"
case "$sql" in
  *"PRAGMA table_info(inbounds)"*)
    i=0; for c in id user_id remark enable listen port protocol settings stream_settings tag; do echo "$i|$c|TEXT|0||0"; i=$((i+1)); done ;;
  *"SELECT COUNT(*) FROM inbounds WHERE remark LIKE"*) printf '%s\n' "${FAKE_CNT:-0}" ;;
  *"DELETE FROM inbounds WHERE remark LIKE"*) echo "$sql" >> "$FAKE_STATE/deletes.log" ;;
  *"SELECT 1 FROM settings WHERE key='xrayTemplateConfig'"*) echo 1 ;;
  *"SELECT value FROM settings WHERE key='xrayTemplateConfig'"*) printf '%s' "$FAKE_TMPL" ;;
  *"UPDATE settings SET value="*)
    echo "$sql" >> "$FAKE_STATE/setsetting.log"
    # новое значение шаблона: между value=' и ' WHERE (JSON без кавычек-апострофов) → un-escape ''→'
    printf '%s' "$sql" | sed "s/^UPDATE settings SET value='//; s/' WHERE key=.*$//; s/''/'/g" > "$FAKE_STATE/newtmpl.json" ;;
esac
FAKE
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
reset(){ : > "$STATE/deletes.log"; : > "$STATE/setsetting.log"; : > "$STATE/restarts.log"; rm -f "$STATE/newtmpl.json"; }
b64(){ printf '%s' "$1" | base64 -w0 2>/dev/null || printf '%s' "$1" | base64 | tr -d '\n'; }
# Запустить верб: $1=exit_id, $2=флаг (--no-restart|'').
run_del(){ local eid="$1" flag="${2:-}"; bash "$AGENT" origin-del-exit "$(b64 "{\"exit_id\":$eid}")" $flag; }

# Шаблон: to-exit-5 + to-exit-50 + to-exit-7 (анти-коллизия 5≠50) + direct; routing — те же.
TMPL='{"outbounds":[{"tag":"direct"},{"tag":"to-exit-5"},{"tag":"to-exit-50"},{"tag":"to-exit-7"}],"routing":{"rules":[{"outboundTag":"direct"},{"outboundTag":"to-exit-5"},{"outboundTag":"to-exit-50"}]}}'

echo "== удаляем exit #5: to-exit-5 уходит, to-exit-50/to-exit-7 остаются =="
reset
export FAKE_CNT=1 FAKE_TMPL="$TMPL"
out=$(run_del 5)
echo "$out" | jq -e '.ok==true and .verb=="origin-del-exit"' >/dev/null && ok "ok=true" || bad "ok!=true ($out)"
echo "$out" | jq -e '.deleted_inbounds==1' >/dev/null && ok "deleted_inbounds=1" || bad "deleted_inbounds!=1 ($out)"
echo "$out" | jq -e '.template_changed==true' >/dev/null && ok "template_changed=true" || bad "template_changed!=true ($out)"
echo "$out" | jq -e '.restarted==true' >/dev/null && ok "restarted=true (без --no-restart)" || bad "restarted!=true ($out)"
grep -q "DELETE FROM inbounds WHERE remark LIKE" "$STATE/deletes.log" && ok "DELETE инбаунда вызван" || bad "DELETE не вызван"
got=$(jq -c '.outbounds|map(.tag)' "$STATE/newtmpl.json" 2>/dev/null)
[ "$got" = '["direct","to-exit-50","to-exit-7"]' ] && ok "outbounds: to-exit-5 убран, to-exit-50/7 целы ($got)" || bad "outbounds неверны: $got"
gotr=$(jq -c '.routing.rules|map(.outboundTag)' "$STATE/newtmpl.json" 2>/dev/null)
[ "$gotr" = '["direct","to-exit-50"]' ] && ok "routing: правило to-exit-5 убрано, to-exit-50 цело ($gotr)" || bad "routing неверны: $gotr"
n=$(wc -l < "$STATE/restarts.log"); [ "$n" = 1 ] && ok "ровно 1 restart x-ui" || bad "рестартов $n (ждали 1)"

echo "== --no-restart: изменения есть, но x-ui НЕ рестартим (батч) =="
reset
export FAKE_CNT=1 FAKE_TMPL="$TMPL"
out=$(run_del 5 --no-restart)
echo "$out" | jq -e '.ok==true and .restarted==false and .template_changed==true' >/dev/null && ok "restarted=false, изменения есть" || bad "$out"
[ ! -s "$STATE/restarts.log" ] && ok "НИ одного restart (--no-restart)" || bad "рестартил при --no-restart: $(cat "$STATE/restarts.log")"

echo "== идемпотентность: нечего удалять (cnt=0 + нет to-exit-9 в шаблоне) =="
reset
export FAKE_CNT=0 FAKE_TMPL="$TMPL"   # в шаблоне to-exit-9 НЕТ
out=$(run_del 9)
echo "$out" | jq -e '.ok==true and .deleted_inbounds==0 and .template_changed==false and .restarted==false' >/dev/null && ok "уже не связан (no-op)" || bad "$out"
[ ! -s "$STATE/setsetting.log" ] && ok "НИ одного UPDATE шаблона" || bad "писал UPDATE: $(cat "$STATE/setsetting.log")"
[ ! -s "$STATE/restarts.log" ] && ok "НИ одного restart (нечего менять)" || bad "рестартил впустую"

echo "== только инбаунд без to-exit в шаблоне: удаляем инбаунд, шаблон не меняем =="
reset
export FAKE_CNT=2 FAKE_TMPL='{"outbounds":[{"tag":"direct"}],"routing":{"rules":[{"outboundTag":"direct"}]}}'
out=$(run_del 9)
echo "$out" | jq -e '.ok==true and .deleted_inbounds==2 and .template_changed==false and .restarted==true' >/dev/null && ok "инбаунд удалён, шаблон цел, рестарт" || bad "$out"
[ ! -s "$STATE/setsetting.log" ] && ok "шаблон НЕ переписан (нет to-exit-9)" || bad "лишний UPDATE шаблона"

echo "== плохой exit_id (не число) → ошибка, ничего не трогаем =="
reset
export FAKE_CNT=1 FAKE_TMPL="$TMPL"
out=$(bash "$AGENT" origin-del-exit "$(b64 '{"exit_id":"abc"}')")
echo "$out" | jq -e '.ok==false' >/dev/null && ok "ok=false (eid не число)" || bad "$out"
[ ! -s "$STATE/deletes.log" ] && [ ! -s "$STATE/setsetting.log" ] && ok "ничего не записано" || bad "трогал БД при плохом eid"

echo
[ "$FAILED" = 0 ] && { echo "ВСЕ ТЕСТЫ ПРОЙДЕНЫ"; exit 0; } || { echo "ЕСТЬ ПАДЕНИЯ"; exit 1; }
