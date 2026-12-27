#!/usr/bin/env bash
# Быстрый откат бэкенда sihavpn на предыдущее (или заданное) состояние.
#
# Что делает:
#   1. Проверяет root + чистое рабочее дерево.
#   2. Цель отката: аргумент → .deploy/rollback_point → последний тег prod-ok-*
#      до HEAD. Показывает diff «откуда → куда» и спрашивает подтверждение.
#   3. git checkout цели (detached HEAD — проду нужен лишь правильный код).
#   4. pip install, если requirements.txt у цели отличается.
#   5. daemon-reload + рестарт сервисов + health-check.
#   6. НЕ мигрирует и НЕ откатывает БД: миграции аддитивны/идемпотентны, старый
#      код спокойно живёт с новой схемой (лишние колонки просто не используются).
#      Если откатываешься из-за РАЗРУШИТЕЛЬНОЙ миграции (DROP/битые данные) —
#      БД восстанавливается ОТДЕЛЬНО через pgBackRest (сценарий A — PITR, см.
#      docs/runbooks/pgbackrest-restore.md); скрипт об этом предупредит.
#
# Использование:
#   sudo ./rollback.sh               # откат на точку из .deploy/rollback_point
#   sudo ./rollback.sh prod-ok-20261024-120000   # на конкретный тег
#   sudo ./rollback.sh <sha|ветка|тег>
#   sudo ./rollback.sh --yes …       # без интерактивного подтверждения
#   sudo ./rollback.sh --list        # показать доступные точки отката и выйти
#   sudo ./rollback.sh --help
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/_deploy_common.sh"

TARGET=""
DO_LIST=0
while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y)  ASSUME_YES=1 ;;
    --list|-l) DO_LIST=1 ;;
    --help|-h) sed -n '2,27p' "$0"; exit 0 ;;
    -*)        die "Неизвестный флаг: $1 (см. --help)" ;;
    *)         TARGET="$1" ;;
  esac
  shift
done

require_root
require_repo
cd "$SIHA_ROOT"

if [ "$DO_LIST" = "1" ]; then
  echo "Текущий HEAD: $(commit_line HEAD)"
  echo
  echo "Сохранённая точка отката (.deploy/rollback_point):"
  if [ -f "$SIHA_ROLLBACK_FILE" ]; then
    echo "  $(commit_line "$(cat "$SIHA_ROLLBACK_FILE")")"
  else echo "  (нет — деплой через deploy.sh её создаёт)"; fi
  echo
  echo "Теги рабочих состояний (prod-ok-*, последние 10):"
  git tag -l 'prod-ok-*' --sort=-creatordate | head -10 | while read -r t; do
    echo "  $t → $(commit_line "$t")"; done
  echo
  echo "Теги точек отката (prod-rollback-*, последние 10):"
  git tag -l 'prod-rollback-*' --sort=-creatordate | head -10 | while read -r t; do
    echo "  $t → $(commit_line "$t")"; done
  exit 0
fi

assert_clean_tree

# ── Определить цель ──────────────────────────────────────────────────────────
if [ -z "$TARGET" ]; then
  if [ -f "$SIHA_ROLLBACK_FILE" ] && [ -s "$SIHA_ROLLBACK_FILE" ]; then
    TARGET="$(cat "$SIHA_ROLLBACK_FILE")"
    log "Цель отката из $SIHA_ROLLBACK_FILE"
  else
    # Фолбэк: последний prod-ok-* тег, НЕ совпадающий с HEAD.
    TARGET="$(git tag -l 'prod-ok-*' --sort=-creatordate | while read -r t; do
      [ "$(git rev-parse "$t^{commit}")" != "$(git rev-parse HEAD)" ] && { echo "$t"; break; }; done)"
    [ -n "$TARGET" ] || die "Нет точки отката: ни .deploy/rollback_point, ни prod-ok-* тега. Укажи ref явно (sudo ./rollback.sh <sha>). См. также: git reflog."
    log "Точки отката нет — беру последний prod-ok тег: $TARGET"
  fi
fi
git rev-parse --verify "$TARGET^{commit}" >/dev/null 2>&1 || die "Не нашёл ref для отката: $TARGET"

FROM="$(git rev-parse HEAD)"
TO="$(git rev-parse "$TARGET^{commit}")"
if [ "$FROM" = "$TO" ]; then warn "Уже на этом коммите ($(cur_commit)). Нечего откатывать."; exit 0; fi

echo
log "Откат  ОТКУДА: $(commit_line "$FROM")"
log "Откат    КУДА: $(commit_line "$TO")"
# Предупреждение про миграции: если migrate.py отличается — между состояниями
# была миграция (схема аддитивна → код откатить безопасно; разрушительную чинит
# pgBackRest отдельно).
if ! git diff --quiet "$TO" "$FROM" -- siha-billing/scripts/migrate.py 2>/dev/null; then
  echo
  warn "Между этими коммитами МЕНЯЛСЯ migrate.py — значит применялась миграция."
  warn "Схема аддитивна/идемпотентна → старый код с новой схемой работает (откат КОДА безопасен)."
  warn "Если откат из-за РАЗРУШИТЕЛЬНОЙ миграции (DROP/битые данные) — БД восстанавливай"
  warn "ОТДЕЛЬНО через pgBackRest: docs/runbooks/pgbackrest-restore.md (сценарий A — PITR)."
fi
echo
confirm "Откатываем бэкенд?" || die "Отменено пользователем."

# ── Выкат ────────────────────────────────────────────────────────────────────
# Запоминаем, откуда откатываемся — чтобы можно было «вернуться вперёд».
mkdir -p "$SIHA_STATE_DIR"
printf '%s\n' "$FROM" > "$SIHA_STATE_DIR/rolled_back_from"

log "git checkout $TARGET …"
git checkout --quiet --force "$TO" || die "git checkout не удался."
ok "Код на $(cur_commit)."

pip_install_if_changed "$FROM" "$TO" || warn "pip install при откате не удался — проверь venv вручную."

daemon_reload
restart_services
if wait_healthy; then
  echo; ok "ОТКАТ УСПЕШЕН: прод на $(cur_commit)."
  log "Вернуться вперёд: sudo ./deploy.sh $(git rev-parse --short "$FROM")"
else
  echo; warn "Откат выполнен, но health красный — смотри journalctl -u sihaweb --since '2 min ago'."
  die "Нужна ручная проверка."
fi
