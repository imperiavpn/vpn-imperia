#!/usr/bin/env bash
# Общие хелперы для deploy.sh / rollback.sh (sihavpn backend).
#
# Источник правды о прод-топологии бэкенда: где лежит чекаут, venv, какие юниты
# рестартить, какой health-URL. Правится ЗДЕСЬ, оба скрипта подключают (source).
# Все значения можно перекрыть переменными окружения (SIHA_ROOT=… ./deploy.sh).
#
# ⚠️ Запускать от ROOT (сервисы и venv сейчас под root — см. CLAUDE.md «Сервисы
# проекта»). sudo -u siha НЕ используем (такого юзера нет).
set -euo pipefail

# ── Топология (перекрывается env'ом) ────────────────────────────────────────
# Корень git-чекаута монорепы на проде. По умолчанию вычисляем от расположения
# скрипта (ops → scripts → siha-billing → КОРЕНЬ = три уровня вверх), с фолбэком
# на канонический прод-путь. git-способ надёжнее символических ссылок.
_this_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SIHA_ROOT="${SIHA_ROOT:-$(git -C "$_this_dir" rev-parse --show-toplevel 2>/dev/null || echo "/opt/vpn_billing/backend")}"
SIHA_BILLING="${SIHA_BILLING:-$SIHA_ROOT/siha-billing}"
SIHA_VENV="${SIHA_VENV:-$SIHA_ROOT/venv}"
SIHA_PIP="$SIHA_VENV/bin/pip"
SIHA_REQ="$SIHA_BILLING/requirements.txt"

# Директория состояния деплоя (точка отката). Внутри чекаута, но под .deploy/
# (в .gitignore не обязателен — файл не трекается, т.к. вне индекса; на всякий
# случай держим вне siha-billing, чтобы checkout его не трогал).
SIHA_STATE_DIR="${SIHA_STATE_DIR:-$SIHA_ROOT/.deploy}"
SIHA_ROLLBACK_FILE="$SIHA_STATE_DIR/rollback_point"

# Health-проба sihaweb (readiness: проверяет Postgres+Redis, 200/503).
SIHA_HEALTH_URL="${SIHA_HEALTH_URL:-http://127.0.0.1:8000/health/ready}"
SIHA_HEALTH_TIMEOUT="${SIHA_HEALTH_TIMEOUT:-60}"   # сек ждать готовности после рестарта

# ТОЛЬКО ДОЛГОЖИВУЩИЕ юниты. one-shot'ы по таймеру (sihanotify-*, sihacleanup,
# sihaautodelete, sihabypass, sihabonus, sihapartner-convert, sihageo-update,
# sihamigrate, sihabilling) сюда НЕ попадают: `systemctl restart` ONE-SHOT'а его
# ЗАПУСКАЕТ (напр. sihanotify-balance = `python -m workers.notify_balance` →
# разослал бы юзерам уведомления о балансе на КАЖДЫЙ деплой!). Они подхватят новый
# код сами на следующем срабатывании таймера; им хватает daemon-reload.
# sihaworker@ — arq-воркеры (долгоживущие), sihasupport — polling-бот (долгоживущий).
SIHA_SERVICES_DEFAULT="sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 sihasupport"
SIHA_SERVICES="${SIHA_SERVICES:-$SIHA_SERVICES_DEFAULT}"

# ── Логирование ──────────────────────────────────────────────────────────────
_c_reset=$'\033[0m'; _c_red=$'\033[31m'; _c_grn=$'\033[32m'; _c_ylw=$'\033[33m'; _c_cyn=$'\033[36m'
log()  { printf '%s[%s]%s %s\n' "$_c_cyn" "$(date +%H:%M:%S)" "$_c_reset" "$*"; }
ok()   { printf '%s✓%s %s\n' "$_c_grn" "$_c_reset" "$*"; }
warn() { printf '%s⚠%s %s\n' "$_c_ylw" "$_c_reset" "$*" >&2; }
die()  { printf '%s✗ %s%s\n' "$_c_red" "$*" "$_c_reset" >&2; exit 1; }

# ── Проверки окружения ───────────────────────────────────────────────────────
require_root() {
  [ "$(id -u)" = "0" ] || die "Запускать от root (сервисы/venv под root). Используй sudo."
}

require_repo() {
  [ -d "$SIHA_ROOT/.git" ] || die "Не git-чекаут: $SIHA_ROOT (задай SIHA_ROOT=…)."
  [ -f "$SIHA_REQ" ] || warn "requirements.txt не найден ($SIHA_REQ) — pip-шаг пропустится."
}

# Рабочее дерево чистое по ТРЕКАЕМЫМ файлам? (gitignored .env/business_settings/
# routing.json не считаются — они вне индекса и checkout их не тронет.)
assert_clean_tree() {
  local dirty
  dirty="$(git -C "$SIHA_ROOT" status --porcelain --untracked-files=no)"
  if [ -n "$dirty" ]; then
    warn "В рабочем дереве есть незакоммиченные правки трекаемых файлов:"
    git -C "$SIHA_ROOT" status --short --untracked-files=no >&2
    die "Закоммить/спрячь (git stash) их перед деплоем/откатом — checkout их затрёт."
  fi
}

# Текущий коммит (короткий sha).
cur_commit() { git -C "$SIHA_ROOT" rev-parse --short HEAD; }

# Однострочное описание коммита для вывода пользователю.
commit_line() { git -C "$SIHA_ROOT" log -1 --format='%h %s (%ci)' "${1:-HEAD}" 2>/dev/null || echo "$1 (?)"; }

# ── Шаги деплоя/отката (переиспользуются обоими скриптами) ────────────────────

# pip install, ТОЛЬКО если requirements.txt отличается между $1 (старый) и $2
# (новый) коммитами. Экономит минуты и не трогает venv зря.
pip_install_if_changed() {
  local from="$1" to="$2"
  [ -f "$SIHA_REQ" ] || return 0
  if ! [ -x "$SIHA_PIP" ]; then warn "venv pip не найден ($SIHA_PIP) — пропускаю pip."; return 0; fi
  if git -C "$SIHA_ROOT" diff --quiet "$from" "$to" -- siha-billing/requirements.txt 2>/dev/null; then
    log "requirements.txt не менялся — pip install не нужен."
    return 0
  fi
  log "requirements.txt изменился → pip install…"
  "$SIHA_PIP" install -r "$SIHA_REQ" || die "pip install упал."
  ok "Зависимости обновлены."
}

daemon_reload() { log "systemctl daemon-reload…"; systemctl daemon-reload; }

restart_services() {
  log "Рестарт сервисов: $SIHA_SERVICES"
  local u
  for u in $SIHA_SERVICES; do
    # Юнит может отсутствовать (напр. sihasupport не заведён) — не падаем.
    # `systemctl cat` надёжно: non-zero, если юнита нет (list-unit-files врёт по версиям).
    if systemctl cat "${u}.service" >/dev/null 2>&1; then
      systemctl restart "$u" && ok "  restart $u" || warn "  restart $u — НЕ удалось (смотри journalctl -u $u)"
    else
      warn "  $u — юнита нет, пропуск."
    fi
  done
}

# Ждать readiness sihaweb: 200 на health-URL в пределах таймаута. 0=готов, 1=нет.
wait_healthy() {
  local deadline=$(( $(date +%s) + SIHA_HEALTH_TIMEOUT )) code
  log "Жду готовности: $SIHA_HEALTH_URL (до ${SIHA_HEALTH_TIMEOUT}с)…"
  while [ "$(date +%s)" -lt "$deadline" ]; do
    code="$(curl -fsS -o /dev/null -w '%{http_code}' --max-time 5 "$SIHA_HEALTH_URL" 2>/dev/null || echo 000)"
    if [ "$code" = "200" ]; then ok "sihaweb готов (200 $SIHA_HEALTH_URL)."; return 0; fi
    sleep 2
  done
  warn "sihaweb НЕ отдал 200 за ${SIHA_HEALTH_TIMEOUT}с (последний код: ${code:-?})."
  return 1
}

confirm() {
  # confirm "вопрос" — требует ввода 'yes', если не задан ASSUME_YES=1 / --yes.
  [ "${ASSUME_YES:-0}" = "1" ] && return 0
  local ans
  printf '%s [введи yes для продолжения]: ' "$1"
  read -r ans
  [ "$ans" = "yes" ]
}
