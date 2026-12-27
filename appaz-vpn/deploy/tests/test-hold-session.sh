#!/bin/bash
# ============================================================================
# test-hold-session.sh — offline-тест hold-session.sh (удержание tmux-сессии
# установки + АВТО-ЗАКРЫТИЕ через час). Без tmux/сети. Проверяет:
#   1) HOLD_SESSION_TIMEOUT=1 без ввода (pipe открыт) → авто-закрытие ~1с;
#   2) ввод `close` → мгновенный выход (0);
#   3) вечный режим (timeout=0) → строки авто-закрытия НЕТ, EOF → выход;
#   4) таймаут-режим печатает «закроется САМА через N мин».
# Запуск:  bash deploy/tests/test-hold-session.sh   (0 = PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
H="$HERE/../hold-session.sh"
[ -f "$H" ] || { echo "нет $H"; exit 1; }

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }

echo "== 1) дедлайн 1с, ввода нет (pipe держим открытым) → авто-закрытие =="
out="$( (sleep 4) | HOLD_SESSION_TIMEOUT=1 timeout 6 bash "$H" 2>&1 )"
printf '%s' "$out" | grep -q 'закрываю сессию автоматически' && ok "авто-закрытие сработало" || bad "нет авто-закрытия: $out"

echo "== 2) ввод close → выход rc=0 =="
printf 'close\n' | HOLD_SESSION_TIMEOUT=3600 timeout 5 bash "$H" >/dev/null 2>&1 && ok "close → rc=0" || bad "close не вышел чисто"

echo "== 3) таймаут-режим печатает «закроется САМА через N мин» =="
out="$( (sleep 2) | HOLD_SESSION_TIMEOUT=1 timeout 4 bash "$H" 2>&1 )"
printf '%s' "$out" | grep -q 'закроется САМА через 0 мин' && ok "показан обратный отсчёт (1с→0 мин)" || bad "нет строки отсчёта: $out"

echo "== 4) вечный режим (timeout=0): НЕТ строки авто-закрытия, EOF → выход =="
out="$( printf '' | HOLD_SESSION_TIMEOUT=0 timeout 4 bash "$H" 2>&1 )"
printf '%s' "$out" | grep -q 'закроется САМА' && bad "в вечном режиме показал авто-строку: $out" || ok "вечный режим без авто-строки"
printf '%s' "$out" | grep -q 'закрываю сессию автоматически' && bad "вечный режим авто-закрылся" || ok "вечный режим не авто-закрылся (EOF-выход)"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ ПРОЙДЕНЫ" || { echo "ЕСТЬ ПРОВАЛЫ"; exit 1; }
