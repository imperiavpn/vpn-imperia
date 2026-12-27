#!/bin/bash
# ============================================================================
# finalize-node.sh — ОДНА команда пост-настройки ноды (после создания
# инбаундов в 3x-ui). Гоняет по порядку все шаги, которые раньше делались
# вручную по одному:
#   1) net-tune.sh          — BBR + авто-MTU (стабильность/видео)
#   2) bind-nginx-ip.sh     — nginx на один HTTP-IP (освобождает REALITY/HY IP)
#   3) fix-hysteria-hopping.sh — DNAT вместо REDIRECT (хоппинг на multi-IP)
#   4) mask-hysteria-ip.sh  — TCP:443-заглушка на Hysteria-IP (камуфляж)
#   5) set-egress-ip.sh     — единый выходной IP
#
# ЗАПУСКАТЬ ОДИН РАЗ, ПОСЛЕ того как в 3x-ui созданы инбаунды и им назначены
# IP (REALITY/Hysteria — на свои IP), а в админке биллинга выставлен port_hop.
# Шаги 2-5 читают конфиг xray, поэтому инбаунды должны уже существовать.
#
# Скрипты берутся: сначала рядом (on-disk клон deploy/), иначе — с мастера,
# если задан BASE (URL каталога раздачи). Пример:
#   BASE=https://sihavpn.site/appaz-deploy/<TOKEN> bash finalize-node.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; B='\033[0;34m'; NC='\033[0m'
hdr(){ echo -e "\n${B}########## $* ##########${NC}"; }
log(){ echo -e "${G}[finalize]${NC} $*"; }
warn(){ echo -e "${Y}[finalize]${NC} $*"; }
err(){ echo -e "${R}[finalize]${NC} $*" >&2; }

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE="${BASE:-}"

# получить путь к sibling-скрипту: on-disk рядом, иначе скачать с мастера
_fetch(){
  local name="$1"
  if [ -f "$SELF_DIR/$name" ]; then echo "$SELF_DIR/$name"; return 0; fi
  if [ -n "$BASE" ]; then
    local dst="/root/$name"
    if curl -fsSL "${BASE%/}/$name" -o "$dst" 2>/dev/null; then echo "$dst"; return 0; fi
  fi
  return 1
}

run_step(){
  local name="$1" title="$2"
  hdr "$title  ($name)"
  local path; path="$(_fetch "$name")" || {
    err "не нашёл $name (ни рядом в $SELF_DIR, ни на мастере). Задай BASE=<url-раздачи> или запусти из клона deploy/."
    return 1; }
  bash "$path"
  local rc=$?
  [ $rc -eq 0 ] && log "$name — OK" || warn "$name завершился с кодом $rc (см. вывод выше)"
  return 0
}

cat <<EOF
${B}╔══════════════════════════════════════════════════════════════════╗
║  finalize-node.sh — пост-настройка ноды в 5 шагов                 ║
║  Запускать ПОСЛЕ создания инбаундов в 3x-ui (с назначенными IP)   ║
╚══════════════════════════════════════════════════════════════════╝${NC}
Порядок: net-tune → bind-nginx-ip → fix-hopping → mask → egress.
Шаги интерактивны там, где нужен выбор IP.
EOF
read -r -p "Инбаунды уже созданы и IP назначены? Продолжить? [y/N] " a </dev/tty || a=""
case "$a" in y|Y) ;; *) err "Отмена. Сначала создай инбаунды в 3x-ui."; exit 1;; esac

run_step net-tune.sh            "1/5 · BBR + авто-MTU"
run_step bind-nginx-ip.sh       "2/5 · nginx на один HTTP-IP"
run_step fix-hysteria-hopping.sh "3/5 · DNAT для хоппинга Hysteria"
run_step mask-hysteria-ip.sh    "4/5 · маскировка Hysteria-IP"
run_step set-egress-ip.sh       "5/5 · единый выходной IP"

hdr "ГОТОВО"
echo "Нода донастроена. Проверь: видео (стабильность), пинг по каналам,"
echo "curl -s https://api.ipify.org (единый выход), скан портов на Hysteria-IP."
echo "Каждый шаг делал бэкап и умеет откат — см. его вывод выше."
