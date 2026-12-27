#!/bin/bash
# ============================================================================
# test-xui-db.sh — offline-тест lib/xui-db.sh без реальной БД панели.
#
# Подставляет ФЕЙКОВЫЕ sqlite3/psql/sudo в PATH (эмулируют минимальную схему
# 3x-ui), поэтому РЕАЛЬНЫЙ код xui-db.sh исполняется без изменений. Проверяет:
#   1) db_insert_inbound берёт user_id у ДРУГИХ инбаундов (не хардкод 1);
#   2) идемпотентность: инбаунд на порту есть, владелец верный → rc=2, без UPDATE;
#   3) само-ремонт: инбаунд есть, но с ЧУЖИМ user_id → UPDATE + rc=3 (боевой #2/#3:
#      создан старой версией с user_id=1, панель его скрывала);
#   4) ground-truth-детект типа БД (postgres/sqlite/дефолт/явный env).
# Запуск:  bash deploy/tests/test-xui-db.sh   (0 = все PASS; 1 = есть FAIL).
# sqlite3/psql на машине НЕ нужны — всё фейково. CI (pytest) это не гоняет.
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="$HERE/../lib/xui-db.sh"
[ -f "$LIB" ] || { echo "нет $LIB"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"

cat > "$BIN/sqlite3" <<'FAKE'
#!/bin/bash
sql="${@: -1}"
case "$sql" in
  *"PRAGMA table_info(inbounds)"*)
    i=0; for c in id user_id up down total remark enable expiry_time listen port protocol settings stream_settings tag sniffing allocate; do echo "$i|$c|TEXT|0||0"; i=$((i+1)); done ;;
  *"PRAGMA table_info(client_traffics)"*)
    i=0; for c in id inbound_id enable email up down expiry_time total reset; do echo "$i|$c|TEXT|0||0"; i=$((i+1)); done ;;
  *"SELECT email FROM client_traffics WHERE inbound_id="*) printf '%s\n' ${FAKE_CT_EMAILS:-} ;;
  *"user_id FROM inbounds WHERE user_id IS NOT NULL"*) echo "${FAKE_OTHER_UID:-7}" ;;   # владелец других инбаундов
  *"user_id FROM inbounds WHERE port="*) [ -n "${FAKE_EXISTING_UID:-}" ] && echo "$FAKE_EXISTING_UID" ;;  # владелец нашего порта
  *"SELECT enable FROM inbounds WHERE port="*) echo "${FAKE_ENABLE:-1}" ;;   # enable существующего (1=вкл по умолч.)
  *"SELECT 1 FROM inbounds WHERE port="*) { [ "${FAKE_EXISTS:-0}" = 1 ] || [ -f "$FAKE_STATE/inserted" ]; } && echo 1 ;;
  *"SELECT id FROM users"*) echo "${FAKE_USERS_ID:-7}" ;;
  *"count(*) FROM inbounds"*) echo "${FAKE_SQLITE_COUNT:-0}" ;;
  *"UPDATE inbounds SET user_id="*) echo "$sql" >> "$FAKE_STATE/updates.log" ;;
  *"UPDATE inbounds SET enable="*) echo "$sql" >> "$FAKE_STATE/updates.log" ;;
  *"INSERT INTO inbounds"*) echo "$sql" >> "$FAKE_STATE/inserts.log"; : > "$FAKE_STATE/inserted" ;;
  *"SELECT settings FROM inbounds WHERE port="*) printf '%s' "${FAKE_SETTINGS:-}" ;;
  *"SELECT id FROM inbounds WHERE port<>"*) printf '%s\n' ${FAKE_OTHER_IDS:-} ;;
  *"SELECT id FROM inbounds WHERE port="*) [ -n "${FAKE_KEEP_ID:-}" ] && echo "$FAKE_KEEP_ID" ;;
  *"SELECT settings FROM inbounds WHERE id="*)
    idnum=$(printf '%s' "$sql" | grep -oE 'id=[0-9]+' | grep -oE '[0-9]+' | head -1)
    v="FAKE_SET_${idnum}"; printf '%s' "${!v:-}" ;;
  *"DELETE FROM client_traffics"*) echo "$sql" >> "$FAKE_STATE/deletes.log" ;;
  *"UPDATE inbounds SET settings="*) echo "$sql" >> "$FAKE_STATE/settings_updates.log" ;;
  *"SELECT 1 FROM settings WHERE key='xrayTemplateConfig'"*) { [ "${FAKE_HAS_TEMPLATE:-0}" = 1 ] || [ -f "$FAKE_STATE/settings_seeded" ]; } && echo 1 ;;
  *"SELECT key FROM settings WHERE value LIKE"*) printf '%s' "${FAKE_TEMPLATE_KEY:-}" ;;
  *"SELECT value FROM settings WHERE key="*) printf '%s' "${FAKE_SETTING_VALUE:-}" ;;
  *"INSERT INTO settings"*) echo "$sql" >> "$FAKE_STATE/settings_inserts.log"; : > "$FAKE_STATE/settings_seeded" ;;
esac
FAKE
cat > "$BIN/psql" <<'FAKE'
#!/bin/bash
sql="${@: -1}"
case "$sql" in *"count(*) FROM inbounds"*) echo "${FAKE_PG_COUNT:-0}";; esac
FAKE
cat > "$BIN/sudo" <<'FAKE'
#!/bin/bash
while [ "$1" = "-u" ]; do shift 2; done
exec "$@"
FAKE
chmod +x "$BIN"/*

export PATH="$BIN:$PATH" FAKE_STATE="$STATE" XDB="$STATE/x-ui.db" XUI_RESULT="/nonexistent"
touch "$XDB"
# shellcheck source=/dev/null
. "$LIB"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
reset(){ rm -f "$STATE/inserted" "$STATE/settings_seeded" "$STATE/ct_inserted"; : > "$STATE/inserts.log"; : > "$STATE/updates.log"; : > "$STATE/settings_updates.log"; : > "$STATE/settings_inserts.log"; : > "$STATE/deletes.log"; : > "$STATE/ct_inserts.log"; unset FAKE_EXISTS FAKE_EXISTING_UID FAKE_ENABLE FAKE_SETTINGS FAKE_HAS_TEMPLATE FAKE_TEMPLATE_KEY FAKE_SETTING_VALUE FAKE_KEEP_ID FAKE_OTHER_IDS FAKE_SET_2 FAKE_SET_3 FAKE_SET_4 FAKE_SET_5 FAKE_SET_8 FAKE_CT_EMAILS; }

spec='{"port":10443,"protocol":"vless","remark":"from-origin-vision","listen":"","tag":"inbound-10443","settings":{"clients":[]},"stream_settings":{"network":"tcp"}}'
export XUI_DBTYPE=sqlite FAKE_OTHER_UID=2   # у ДРУГИХ инбаундов ноды владелец = 2 (как в проде #2/#3)

echo "== db_insert_inbound: свежий INSERT берёт user_id других инбаундов (=2, не 1) =="
reset
db_insert_inbound "$spec"; rc=$?
[ "$rc" = 0 ] && ok "первый insert rc=0" || bad "первый insert rc=$rc (ждали 0)"
grep -q 'VALUES (2,' "$STATE/inserts.log" && ok "user_id=2 (не хардкод 1)" || bad "user_id не 2: $(cat "$STATE/inserts.log")"

echo "== идемпотентность: есть, владелец верный (2) → rc=2, без UPDATE =="
reset; export FAKE_EXISTS=1 FAKE_EXISTING_UID=2
db_insert_inbound "$spec"; rc=$?
[ "$rc" = 2 ] && ok "rc=2 (exists)" || bad "rc=$rc (ждали 2)"
[ ! -s "$STATE/updates.log" ] && ok "UPDATE не звался" || bad "лишний UPDATE: $(cat "$STATE/updates.log")"

echo "== само-ремонт: есть, но user_id=1 (чужой) → UPDATE на 2 + rc=3 (боевой #2/#3) =="
reset; export FAKE_EXISTS=1 FAKE_EXISTING_UID=1
db_insert_inbound "$spec"; rc=$?
[ "$rc" = 3 ] && ok "rc=3 (repaired)" || bad "rc=$rc (ждали 3)"
grep -q 'SET user_id=2 WHERE port=10443' "$STATE/updates.log" && ok "UPDATE user_id=2" || bad "нет корректного UPDATE: $(cat "$STATE/updates.log")"

echo "== само-ремонт enable: есть, владелец ок, но ВЫКЛЮЧЕН (enable=0) → UPDATE enable + rc=3 =="
# Боевой кейс ноя-2026: churn clean-exits оставил disabled from-cdn инбаунд → нет сокета →
# «связан, но мёртв». db_insert должен включить его (а не молча вернуть rc=2 «exists»).
reset; export FAKE_EXISTS=1 FAKE_EXISTING_UID=2 FAKE_ENABLE=0
db_insert_inbound "$spec"; rc=$?
[ "$rc" = 3 ] && ok "rc=3 (включили выключенный)" || bad "rc=$rc (ждали 3)"
grep -q 'SET enable=1 WHERE port=10443' "$STATE/updates.log" && ok "UPDATE enable=1" || bad "нет UPDATE enable: $(cat "$STATE/updates.log")"

echo "== идемпотентность enable: есть, владелец ок, ВКЛючён (enable=1) → rc=2, без UPDATE enable =="
reset; export FAKE_EXISTS=1 FAKE_EXISTING_UID=2 FAKE_ENABLE=1
db_insert_inbound "$spec"; rc=$?
[ "$rc" = 2 ] && ok "rc=2 (exists, вкл)" || bad "rc=$rc (ждали 2)"
grep -q 'SET enable=' "$STATE/updates.log" && bad "лишний UPDATE enable: $(cat "$STATE/updates.log")" || ok "enable не трогали (уже вкл)"

echo "== само-ремонт enable: токены 'f'/'false'/'no' тоже считаются выключенным → rc=3 =="
for tok in f false FALSE no; do
  reset; export FAKE_EXISTS=1 FAKE_EXISTING_UID=2 FAKE_ENABLE="$tok"
  db_insert_inbound "$spec"; rc=$?
  { [ "$rc" = 3 ] && grep -q 'SET enable=1 WHERE port=10443' "$STATE/updates.log"; } \
    && ok "enable='$tok' → включили (rc=3)" || bad "enable='$tok': rc=$rc upd=$(cat "$STATE/updates.log")"
done
[ ! -s "$STATE/inserts.log" ] && ok "дубль НЕ вставлен" || bad "лишний INSERT: $(cat "$STATE/inserts.log")"

echo "== xui_dbtype: ground-truth-детект =="
unset XUI_DBTYPE
r=$(FAKE_PG_COUNT=3 FAKE_SQLITE_COUNT=0 xui_dbtype); [ "$r" = postgres ] && ok "postgres с инбаундами → postgres" || bad "→ $r (ждали postgres)"
r=$(FAKE_PG_COUNT=0 FAKE_SQLITE_COUNT=2 xui_dbtype); [ "$r" = sqlite ] && ok "postgres пуст, sqlite с инбаундами → sqlite" || bad "→ $r (ждали sqlite)"
r=$(FAKE_PG_COUNT=0 FAKE_SQLITE_COUNT=0 xui_dbtype); [ "$r" = sqlite ] && ok "обе пусты → дефолт sqlite" || bad "→ $r (ждали sqlite)"
RES="$STATE/install-result.env"; echo 'XUI_DB_TYPE=postgres' > "$RES"
r=$(XUI_RESULT="$RES" FAKE_PG_COUNT=0 FAKE_SQLITE_COUNT=9 xui_dbtype); [ "$r" = postgres ] && ok "явный XUI_DB_TYPE главнее пробы" || bad "→ $r (ждали postgres из env)"

echo "== db_ensure_template_key: строка есть → возвращает ключ, без seed =="
reset
r=$(FAKE_HAS_TEMPLATE=1 db_ensure_template_key); rc=$?
{ [ "$rc" = 0 ] && [ "$r" = xrayTemplateConfig ]; } && ok "нашёл xrayTemplateConfig" || bad "rc=$rc r=$r (ждали xrayTemplateConfig)"
[ ! -s "$STATE/settings_inserts.log" ] && ok "seed НЕ звался" || bad "лишний INSERT settings: $(cat "$STATE/settings_inserts.log")"

echo "== db_ensure_template_key: строки нет (ванильная нода) → seed из живого конфига =="
reset
LIVE="$STATE/live.json"
cat > "$LIVE" <<'LJ'
{"log":{},"api":{"tag":"api"},"inbounds":[{"tag":"api","protocol":"dokodemo-door","port":62789},{"tag":"in-10000-ws","protocol":"vless","port":10000}],"outbounds":[{"tag":"direct","protocol":"freedom"}],"routing":{"rules":[]}}
LJ
r=$(XUI_LIVE_CONFIGS="$LIVE" db_ensure_template_key); rc=$?
{ [ "$rc" = 0 ] && [ "$r" = xrayTemplateConfig ]; } && ok "засидил + вернул ключ" || bad "rc=$rc r=$r (ждали xrayTemplateConfig)"
grep -q 'INSERT INTO settings' "$STATE/settings_inserts.log" && ok "INSERT settings был" || bad "нет INSERT: $(cat "$STATE/settings_inserts.log")"
grep -q 'dokodemo-door' "$STATE/settings_inserts.log" && ok "api-инбаунд сохранён в шаблоне" || bad "api-инбаунд потерян: $(cat "$STATE/settings_inserts.log")"
grep -q 'in-10000-ws' "$STATE/settings_inserts.log" && bad "клиентский инбаунд НЕ вырезан (дубль)" || ok "клиентский инбаунд вырезан"
grep -q '"outbounds"' "$STATE/settings_inserts.log" && ok "outbounds сохранены" || bad "нет outbounds в seed"

echo "== db_ensure_template_key: нет строки И нет живого конфига → rc=1 =="
reset
r=$(XUI_LIVE_CONFIGS="/nonexistent/nope.json" db_ensure_template_key); rc=$?
[ "$rc" = 1 ] && ok "rc=1 (не нашёл, не засидил)" || bad "rc=$rc (ждали 1)"


echo "== db_drop_orphan_clients: settings-only орфан (нет client_traffics) → удаляется =="
reset; export XUI_DBTYPE=sqlite
export FAKE_SET_8='{"clients":[{"id":"aac45b7a","email":"lifeline"}],"decryption":"none"}'
export FAKE_CT_EMAILS=""                       # реестр ПУСТ → lifeline это орфан
n=$(db_drop_orphan_clients 8)
[ "$n" = 1 ] && ok "снят 1 орфан" || bad "dropped=$n (ждали 1)"
grep -q "UPDATE inbounds SET settings=" "$STATE/settings_updates.log" && ok "UPDATE settings был" || bad "нет UPDATE"
grep -q 'aac45b7a' "$STATE/settings_updates.log" && bad "орфан НЕ удалён из settings" || ok "орфан вычищен из settings"

echo "== db_drop_orphan_clients: клиент ЕСТЬ в реестре → НЕ трогаем (healthy no-op) =="
reset; export XUI_DBTYPE=sqlite
export FAKE_SET_8='{"clients":[{"id":"aac45b7a","email":"lifeline"}],"decryption":"none"}'
export FAKE_CT_EMAILS="lifeline"              # реестр есть → здоровый клиент
n=$(db_drop_orphan_clients 8)
[ "$n" = 0 ] && ok "dropped=0 (здоровый клиент сохранён)" || bad "dropped=$n (ждали 0 — снесли живого!)"
[ ! -s "$STATE/settings_updates.log" ] && ok "UPDATE не звался" || bad "лишний UPDATE: $(cat "$STATE/settings_updates.log")"

echo "== db_drop_orphan_clients: смешанно — орфан снят, реестровый сохранён =="
reset; export XUI_DBTYPE=sqlite
export FAKE_SET_8='{"clients":[{"id":"aac45b7a","email":"lifeline"},{"id":"dev-id","email":"dev1"}],"decryption":"none"}'
export FAKE_CT_EMAILS="dev1"                  # dev1 в реестре, lifeline — орфан
n=$(db_drop_orphan_clients 8)
[ "$n" = 1 ] && ok "снят 1 орфан (lifeline)" || bad "dropped=$n (ждали 1)"
grep -q '"email":"dev1"' "$STATE/settings_updates.log" && ok "реестровый dev1 сохранён" || bad "потеряли реестрового клиента"
grep -q 'aac45b7a' "$STATE/settings_updates.log" && bad "орфан lifeline НЕ удалён" || ok "орфан lifeline вычищен"

# NB: un-smear (снятие lifeline с ЧУЖИХ инбаундов) больше НЕ в xui-db.sh — его делает
# бэкенд через 3x-ui API delClient (_purge_email_from_others). Тесты на это — в
# siha-billing/tests/test_xray_purge.py (чистая логика на моках 3x-ui API).

echo "== db_unhide_inbounds: есть скрытые → UPDATE user_id на большинство (баг «id 1 скрыт») =="
reset; export XUI_DBTYPE=sqlite FAKE_OTHER_UID=2 FAKE_SQLITE_COUNT=1
out=$(db_unhide_inbounds); uid="${out%% *}"; changed="${out##* }"
[ "$uid" = 2 ] && ok "uid большинства = 2" || bad "uid=$uid (ждали 2)"
[ "$changed" = 1 ] && ok "changed=1 (скрытый найден)" || bad "changed=$changed (ждали 1)"
grep -q 'SET user_id=2 WHERE user_id <> 2 OR user_id IS NULL' "$STATE/updates.log" \
  && ok "UPDATE портабельный (<> OR IS NULL)" || bad "нет корректного UPDATE: $(cat "$STATE/updates.log")"

echo "== db_unhide_inbounds: всё уже видно (changed=0) → без UPDATE (read-only) =="
reset; export XUI_DBTYPE=sqlite FAKE_OTHER_UID=2 FAKE_SQLITE_COUNT=0
out=$(db_unhide_inbounds); changed="${out##* }"
[ "$changed" = 0 ] && ok "changed=0" || bad "changed=$changed (ждали 0)"
[ ! -s "$STATE/updates.log" ] && ok "UPDATE не звался" || bad "лишний UPDATE: $(cat "$STATE/updates.log")"

echo
[ "$FAILED" = 0 ] && { echo "ВСЕ ТЕСТЫ ПРОЙДЕНЫ"; exit 0; } || { echo "ЕСТЬ ПАДЕНИЯ"; exit 1; }
