#!/bin/bash
# ============================================================================
# test-token-auth.sh — offline-тест блока «пароль токена» из bootstrap-шаблона.
# Извлекаем функции между маркерами `# >>> token-auth`/`# <<< token-auth` (единый
# источник истины — сам шаблон), подменяем `_ta_curl` фейком и проверяем разбор
# ответа мастера (OK/NEED/BAD/SKIP) и извлечение тикета.
# Запуск:  bash deploy/tests/test-token-auth.sh   (0 = PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TPL="$HERE/../master/bootstrap-node.sh.template"
[ -f "$TPL" ] || { echo "нет $TPL"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
FN="$TMP/fn.sh"
sed -n '/# >>> token-auth/,/# <<< token-auth/p' "$TPL" > "$FN"
grep -q 'token_auth_try' "$FN" || { echo "не извлёк функции из шаблона"; exit 1; }
# shellcheck source=/dev/null
. "$FN"

# Фейковый _ta_curl: печатает $FAKE_CODE, пишет $FAKE_BODY в bodyfile ($3).
_ta_curl(){ printf '%s' "${FAKE_BODY:-}" > "$3"; printf '%s' "${FAKE_CODE:-000}"; }

FAILED=0
ok(){  echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
eq(){ [ "$1" = "$2" ] && ok "$3" || bad "$3 (ждал '$2', получил '$1')"; }

echo "== _ta_ticket (разбор JSON) =="
eq "$(printf '%s' '{"ok": true, "ticket": "aaa.bbb.ccc", "ttl": 7200}' | _ta_ticket)" \
   "aaa.bbb.ccc" "ticket с пробелами"
eq "$(printf '%s' '{"ok":true,"ticket":"x.y.z"}' | _ta_ticket)" "x.y.z" "ticket без пробелов"
eq "$(printf '%s' '{"ok":true,"ticket":""}' | _ta_ticket)" "" "пустой ticket"
eq "$(printf '%s' '{"ok":true}' | _ta_ticket)" "" "нет ticket → пусто"

echo "== token_auth_try (классификация) =="
BF="$TMP/body"
FAKE_CODE=200 FAKE_BODY='{"ok": true, "ticket": "t1.t2.t3"}' \
    eqres="$(token_auth_try http://m/x tok secret "$BF")"; eq "$eqres" "OK t1.t2.t3" "200+ticket → OK <ticket>"
FAKE_CODE=200 FAKE_BODY='{"ok":true,"ticket":""}' \
    r="$(token_auth_try http://m/x tok "" "$BF")"; eq "$r" "OK " "200 без пароля → OK пусто"
FAKE_CODE=401 FAKE_BODY='{"ok":false,"password_required":true}' \
    r="$(token_auth_try http://m/x tok "" "$BF")"; eq "$r" "NEED" "401 → NEED"
FAKE_CODE=403 FAKE_BODY='{"ok":false,"msg":"bad_password"}' \
    r="$(token_auth_try http://m/x tok wrong "$BF")"; eq "$r" "BAD" "403 → BAD"
FAKE_CODE=429 FAKE_BODY='{}' \
    r="$(token_auth_try http://m/x tok wrong "$BF")"; eq "$r" "BAD" "429 → BAD"
FAKE_CODE=404 FAKE_BODY='{}' \
    r="$(token_auth_try http://m/x tok "" "$BF")"; eq "$r" "SKIP" "404 → SKIP (старый мастер/неизвестный)"
FAKE_CODE=000 FAKE_BODY='' \
    r="$(token_auth_try http://m/x tok "" "$BF")"; eq "$r" "SKIP" "000 (сеть) → SKIP"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ ПРОШЛИ" || echo "ЕСТЬ ПАДЕНИЯ"
exit "$FAILED"
