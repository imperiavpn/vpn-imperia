#!/usr/bin/env bash
# Безопасный деплой бэкенда sihavpn с автооткатом по health-check.
#
# Что делает (по шагам, с подтверждением):
#   1. Проверяет root + чистое рабочее дерево.
#   2. ЗАПОМИНАЕТ текущий коммит как точку отката (.deploy/rollback_point + тег
#      prod-rollback-<ts>) — чтобы rollback.sh мог мгновенно вернуться.
#   3. git fetch + checkout целевого ref (по умолчанию — upstream текущей ветки).
#   4. pip install, ТОЛЬКО если изменился requirements.txt.
#   5. Миграция БД — штатно: sudo systemctl start sihamigrate.service (блокирующе,
#      проверяем успех). НИКОГДА не вызываем migrate.py напрямую (см. CLAUDE.md).
#   6. daemon-reload + рестарт сервисов.
#   7. Health-check readiness. Если НЕ поднялся — АВТООТКАТ на точку отката.
#   8. Успех → тег prod-ok-<ts> на новый коммит (история известно-рабочих).
#
# ⚠️ Не трогает .env / business_settings.json / routing.json (они gitignored) и
#    не делает DB-бэкап сам — БД бэкапит pgBackRest (см. docs/runbooks/
#    pgbackrest-restore.md). Миграции проекта идемпотентны и аддитивны
#    (ADD COLUMN IF NOT EXISTS), поэтому откат КОДА безопасен и без отката схемы.
#
# Использование:
#   sudo ./deploy.sh                 # деплой upstream текущей ветки
#   sudo ./deploy.sh origin/main     # деплой конкретного ref/ветки/тега/sha
#   sudo ./deploy.sh --yes main      # без интерактивного подтверждения
#   sudo ./deploy.sh --no-migrate …  # пропустить шаг миграции (если точно не нужна)
#   sudo ./deploy.sh --help
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/_deploy_common.sh"

RUN_MIGRATE=1
TARGET=""
while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y)      ASSUME_YES=1 ;;
    --no-migrate)  RUN_MIGRATE=0 ;;
    --help|-h)     sed -n '2,33p' "$0"; exit 0 ;;
    -*)            die "Неизвестный флаг: $1 (см. --help)" ;;
    *)             TARGET="$1" ;;
  esac
  shift
done

require_root
require_repo
assert_clean_tree

cd "$SIHA_ROOT"
log "Корень: $SIHA_ROOT"

# Цель деплоя: аргумент, иначе upstream текущей ветки (@{u}), иначе origin/main.
git fetch --tags --prune origin || die "git fetch упал (сеть?)."
if [ -z "$TARGET" ]; then
  TARGET="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo origin/main)"
fi
git rev-parse --verify "$TARGET^{commit}" >/dev/null 2>&1 || die "Не нашёл ref: $TARGET"

PREV="$(git rev-parse HEAD)"
TARGET_SHA="$(git rev-parse "$TARGET^{commit}")"
if [ "$PREV" = "$TARGET_SHA" ]; then
  warn "Целевой коммит уже развёрнут ($(cur_commit)). Нечего деплоить."
  exit 0
fi

echo
log "Текущий : $(commit_line HEAD)"
log "Целевой : $(commit_line "$TARGET_SHA")"
echo
confirm "Деплоим на этот коммит?" || die "Отменено пользователем."

# ── Точка отката ─────────────────────────────────────────────────────────────
mkdir -p "$SIHA_STATE_DIR"
printf '%s\n' "$PREV" > "$SIHA_ROLLBACK_FILE"
_ts="$(date +%Y%m%d-%H%M%S)"
git tag -f "prod-rollback-$_ts" "$PREV" >/dev/null 2>&1 || true
ok "Точка отката сохранена: $(git rev-parse --short "$PREV") → $SIHA_ROLLBACK_FILE (+тег prod-rollback-$_ts)"

# ── Выкат кода ───────────────────────────────────────────────────────────────
# Единый автооткат: любой сбой после checkout → возврат на PREV + рестарт.
auto_rollback() {
  warn "СБОЙ деплоя — выполняю автооткат на $(git rev-parse --short "$PREV")…"
  git checkout --quiet --force "$PREV" || warn "checkout отката не удался — откатывай вручную: rollback.sh"
  pip_install_if_changed "$TARGET_SHA" "$PREV" || true
  daemon_reload || true
  restart_services || true
  if wait_healthy; then ok "Автооткат успешен — прод на прежнем коммите."; else
    warn "Автооткат выполнен, но health всё ещё красный — проверь journalctl -u sihaweb."; fi
  die "Деплой откатан. Разберись с причиной и повтори."
}

log "git checkout $TARGET …"
# Если TARGET — ветка-отслеживание (origin/main), переносим ЛОКАЛЬНУЮ ветку и
# встаём на неё (ff-only), иначе detached HEAD на sha/тег — обоим прод рад.
if git show-ref --verify --quiet "refs/remotes/$TARGET" 2>/dev/null; then
  _branch="${TARGET#origin/}"
  git checkout --quiet "$_branch" 2>/dev/null || git checkout --quiet -B "$_branch" "$TARGET"
  git merge --ff-only "$TARGET" || { warn "ff-only merge не удался"; auto_rollback; }
else
  git checkout --quiet --force "$TARGET_SHA" || auto_rollback
fi
ok "Код переключён на $(cur_commit)."

pip_install_if_changed "$PREV" "$TARGET_SHA" || auto_rollback

# ── Миграция БД (штатным юнитом) ─────────────────────────────────────────────
if [ "$RUN_MIGRATE" = "1" ]; then
  if git diff --quiet "$PREV" "$TARGET_SHA" -- siha-billing/scripts/migrate.py 2>/dev/null; then
    log "migrate.py не менялся — миграция не требуется (пропускаю)."
  else
    log "migrate.py изменился → sudo systemctl start sihamigrate.service …"
    if systemctl start sihamigrate.service; then
      ok "Миграция применена."
      journalctl -u sihamigrate --since "2 min ago" --no-pager 2>/dev/null | tail -8 || true
    else
      warn "sihamigrate упал — смотри: journalctl -u sihamigrate --since '2 min ago'"
      auto_rollback
    fi
  fi
else
  warn "Шаг миграции пропущен (--no-migrate)."
fi

# ── Рестарт + health ─────────────────────────────────────────────────────────
daemon_reload
restart_services
wait_healthy || auto_rollback

# ── Успех: пометить новый коммит известно-рабочим ────────────────────────────
git tag -f "prod-ok-$_ts" "$TARGET_SHA" >/dev/null 2>&1 || true
echo
ok "ДЕПЛОЙ УСПЕШЕН: $(cur_commit)  (откат: rollback.sh → $(git rev-parse --short "$PREV"))"
log "Тег рабочего состояния: prod-ok-$_ts"

# ── Прунинг архива отката: держим последние ${ROLLBACK_KEEP:-5} prod-ok тегов +
#    ВСЕ закреплённые ⭐ (.deploy/pinned). Чистая логика — stores/deploy_versions,
#    запуск standalone (credstore НЕ нужен → можно прямым python, не sihabackfill@).
#    Не критично для деплоя: сбой → warn, деплой остаётся успешным. ──
if [ -x "$SIHA_VENV/bin/python" ]; then
  ( cd "$SIHA_BILLING" && "$SIHA_VENV/bin/python" -m scripts.prune_rollback_tags \
      --keep "${ROLLBACK_KEEP:-5}" --apply ) \
    || warn "Прунинг старых prod-ok тегов не удался (не критично — архив просто не ужался)."
fi
