#!/bin/bash
# test-disk-audit.sh — offline: deploy/disk-audit.sh (1) остаётся ТОЛЬКО ЧТЕНИЕ (статика:
# нет rm/truncate/vacuum/apt-get clean/restart/записи в файлы), (2) отрабатывает с exit 0 и
# печатает все секции, (3) выравнивает колонки по СИМВОЛАМ (кириллица — 2 байта в UTF-8).
set -uo pipefail
export LC_ALL=C.UTF-8
HERE="$(cd "$(dirname "$0")" && pwd)"; S="$HERE/../disk-audit.sh"
pass=0; fail=0
ok(){ echo "  ✓ $*"; pass=$((pass+1)); }
bad(){ echo "  ✗ $*"; fail=$((fail+1)); }

echo "== 1) статика: в скрипте нет меняющих команд"
hits=$(grep -nE '(^|[^-[:alnum:]_])(rm|truncate|shred|mv|dd)[[:space:]]|--vacuum|apt-get[[:space:]]+(install|remove|purge|clean|autoclean|autoremove)|systemctl[[:space:]]+(restart|stop|start|reload|enable|disable|daemon-reload)|>>|>[[:space:]]*/(etc|var|root|opt|usr|tmp|swap|run)' "$S" \
       | grep -vE '^[0-9]+:[[:space:]]*#')
[ -z "$hits" ] && ok "только чтение" || bad "меняющие команды: $hits"

echo "== 2) прогон: exit 0 и все секции"
out="$(timeout 300 bash "$S" 2>&1)"; rc=$?
[ "$rc" = 0 ] && ok "exit 0" || bad "rc=$rc"
for sec in "Крупнейшие каталоги" "Файлы больше 50 МБ" "== Логи" "== Настройки логов" \
           "== Кэши и остатки" "== БД панели и swap" "Ничего не изменено"; do
    printf '%s\n' "$out" | grep -qF -- "$sec" && ok "секция: $sec" || bad "нет секции: $sec"
done

echo "== 3) выравнивание по символам"
l1=$(printf '%s\n' "$out" | grep -m1 '^  /var/log всего')
l2=$(printf '%s\n' "$out" | grep -m1 '^  btmp (неудачные входы SSH)')
# строка без заметки = 2 + 38 (метка+паддинг) + 7 (значение) + 2 = 49 символов
[ "${#l1}" = 49 ] && [ "${#l2}" = 49 ] && ok "колонки ровные (49/49)" || bad "длины ${#l1}/${#l2}: [$l1] [$l2]"

echo
echo "ИТОГ: pass=$pass fail=$fail"
[ "$fail" = 0 ]
