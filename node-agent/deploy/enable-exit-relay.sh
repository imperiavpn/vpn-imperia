#!/bin/bash
# ============================================================================
# enable-exit-relay.sh — включает fast-путь origin→exit по VLESS+TCP+TLS+Vision
# на ВЫХОДНОЙ (exit) ноде: трафик именно от IP origin, приходящий на :443,
# заворачивается DNAT'ом на локальный xray-инбаунд :10443 (Vision) В ОБХОД nginx.
# Для всех остальных :443 остаётся обычным nginx-сайтом (маскировка цела).
#
# ЗАЧЕМ: Vision требует сырого TLS и не может жить за nginx. Раньше тоннель
# origin→exit шёл по WS (nginx проксировал) — аплоад упирался в HTTP/2-окно.
# DNAT по source-IP отдаёт трафик origin напрямую в xray → полноценный Vision.
#
# УНИВЕРСАЛЬНО для 1-IP и N-IP нод: DNAT — чистая kernel-операция, разницы с
# «отдельный IP под Vision» по скорости нет (см. docs/runbooks/…-fastpath.md).
#
# ЧТО ДЕЛАЕТ (идемпотентно, с бэкапом и откатом):
#   1) читает список origin-IP из /etc/imperia/fastpath-origins.conf (root-only);
#   2) в /etc/ufw/before.rules (*nat) кладёт per-origin DNAT
#      -s <ORIGIN> -d <EXIT_IP> -p tcp --dport 443 -j DNAT --to <EXIT_IP>:<PORT>;
#   3) ufw allow from <ORIGIN> to any port <PORT> proto tcp (не общий allow);
#   4) ufw reload + зачистка «висящих» в ядре старых fast-правил (reload их не
#      сбрасывает — та же проблема, что в fix-hysteria-hopping.sh).
#
# ПРЕДВАРИТЕЛЬНО (руками, в панели 3x-ui exit-ноды — см. runbook, Шаг A):
#   создать VLESS+TCP+TLS инбаунд flow=xtls-rprx-vision, listen 0.0.0.0:10443,
#   серт из файла /etc/ssl/private/{cert.crt,private.key}. Скрипт это НЕ делает
#   (инбаунды на боевых нодах живут в 3x-ui), но предупредит, если :10443 молчит.
#
# ENV (все опциональны):
#   VISION_PORT   — порт Vision-инбаунда (дефолт 10443)
#   VISION_EXIT_IP— публичный IP, в который резолвится домен exit'а (куда бьёт
#                   origin). Если не задан — автоопределение из nginx `listen` /
#                   default-route. ЭТО ЖЕ адрес в `-d` и `--to-destination`.
#   ORIGINS_FILE  — путь к списку origin-IP (дефолт /etc/imperia/fastpath-origins.conf)
#
# Запуск на EXIT-ноде (root):   bash enable-exit-relay.sh [--dry-run]
# Откат:                        bash enable-exit-relay.sh --disable
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log(){ echo -e "${GREEN}[+]${NC} $*"; }
warn(){ echo -e "${YELLOW}[!]${NC} $*"; }
err(){ echo -e "${RED}[✗]${NC} $*" >&2; }
hdr(){ echo -e "\n${BLUE}══════ $* ══════${NC}"; }

DRY_RUN=0; DISABLE=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY_RUN=1;;
    --disable) DISABLE=1;;
    -h|--help) sed -n '2,40p' "$0"; exit 0;;
    *) err "неизвестный аргумент: $a"; exit 1;;
  esac
done

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }

VISION_PORT="${VISION_PORT:-10443}"
ORIGINS_FILE="${ORIGINS_FILE:-/etc/imperia/fastpath-origins.conf}"
BR=/etc/ufw/before.rules
[ -f "$BR" ] || { err "$BR не найден (ufw не настроен?)."; exit 1; }

# ── Определяем публичный IP exit'а (куда origin шлёт :443) ────────────────────
detect_exit_ip() {
  # 1) явный env
  if [ -n "${VISION_EXIT_IP:-}" ]; then echo "$VISION_EXIT_IP"; return; fi
  # 2) из nginx `listen <IP>:443` (multi-IP после bind-nginx-ip)
  local ip
  ip=$(grep -rhoE 'listen[[:space:]]+([0-9]{1,3}\.){3}[0-9]{1,3}:443' \
         /etc/nginx/sites-available/imperia /etc/nginx/sites-enabled/ 2>/dev/null \
       | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1)
  if [ -n "$ip" ]; then echo "$ip"; return; fi
  # 3) default-route source IP (single-IP нода: nginx на 0.0.0.0)
  ip route get 192.0.2.1 2>/dev/null | grep -oP 'src \K[0-9.]+' | head -1
}
EXIT_IP="$(detect_exit_ip)"
[ -n "$EXIT_IP" ] || { err "Не смог определить публичный IP exit'а — задай VISION_EXIT_IP=<IP>."; exit 1; }

# Маркер наших правил в before.rules и в живом ядре — по (dport 443, DNAT, :PORT)
fast_pat() { grep -E -- "--dport 443 " | grep -E -- '-j DNAT' | grep -E -- ":${VISION_PORT}([[:space:]]|$)"; }

hdr "Параметры"
echo "  EXIT_IP (dst/to): $EXIT_IP"
echo "  Vision port:      $VISION_PORT"
echo "  origins file:     $ORIGINS_FILE"
[ "$DRY_RUN" = 1 ] && warn "DRY-RUN: только показываю, ничего не применяю."

# ── Список origin-IP ─────────────────────────────────────────────────────────
ORIGINS=()
if [ "$DISABLE" != 1 ]; then
  [ -f "$ORIGINS_FILE" ] || {
    err "Нет $ORIGINS_FILE. Создай его (root:600), по одному origin-IP в строке:"
    echo "    install -m 600 -o root -g root /dev/null $ORIGINS_FILE"
    echo "    echo '203.0.113.7   # VDSina-Origin-ru-1' >> $ORIGINS_FILE"
    exit 1
  }
  mapfile -t ORIGINS < <(grep -oE '^[[:space:]]*([0-9]{1,3}\.){3}[0-9]{1,3}' "$ORIGINS_FILE" | tr -d ' ')
  [ "${#ORIGINS[@]}" -gt 0 ] || { err "$ORIGINS_FILE не содержит ни одного IP."; exit 1; }
  log "origin-IP: ${ORIGINS[*]}"
fi

# ── Проверка, что Vision-инбаунд слушает :PORT (не фатально) ──────────────────
if [ "$DISABLE" != 1 ]; then
  if ss -tlnH 2>/dev/null | grep -qE "[:.]${VISION_PORT}([[:space:]]|$)"; then
    log "xray слушает :${VISION_PORT} — ок."
  else
    warn "Никто не слушает :${VISION_PORT}. Сначала создай Vision-инбаунд в 3x-ui"
    warn "(runbook, Шаг A), иначе DNAT будет заворачивать в закрытый порт."
  fi
fi

# ── Желаемый набор DNAT-строк ────────────────────────────────────────────────
DESIRED=()
for o in "${ORIGINS[@]:-}"; do
  [ -n "$o" ] || continue
  DESIRED+=("-A PREROUTING -s $o -d $EXIT_IP -p tcp --dport 443 -j DNAT --to-destination $EXIT_IP:$VISION_PORT")
done

hdr "DNAT-правила (before.rules, *nat)"
if [ "${#DESIRED[@]}" -eq 0 ]; then
  echo "  (пусто — режим --disable: fast-правила будут сняты)"
else
  printf '  %s\n' "${DESIRED[@]}"
fi

if [ "$DRY_RUN" = 1 ]; then
  hdr "ufw-правила (что было бы добавлено)"
  for o in "${ORIGINS[@]:-}"; do [ -n "$o" ] && echo "  ufw allow from $o to any port $VISION_PORT proto tcp"; done
  warn "DRY-RUN завершён. Ничего не менял."
  exit 0
fi

# ── Правка before.rules (python3, как в fix-hysteria-hopping.sh) ─────────────
BK="$BR.bak.fastpath.$(date +%Y%m%d-%H%M%S)"
cp -a "$BR" "$BK"; log "бэкап: $BK"

hdr "Правка $BR"
python3 - "$BR" "$VISION_PORT" "${DESIRED[@]}" <<'PY'
import sys, re
br, port = sys.argv[1], sys.argv[2]
desired = sys.argv[3:]
lines = open(br, encoding='utf-8').read().split('\n')

def is_fast(l):
    return ('PREROUTING' in l and '--dport 443 ' in l
            and '-j DNAT' in l and (':%s' % port) in l)

# выкинуть все прежние fast-строки (идемпотентность / --disable)
lines = [l for l in lines if not is_fast(l)]

if desired:
    if '*nat' in lines:
        inat = lines.index('*nat')
        icommit = next(i for i in range(inat, len(lines)) if lines[i].strip() == 'COMMIT')
        lines[icommit:icommit] = desired
    else:
        ifilter = next((i for i, l in enumerate(lines) if l.strip() == '*filter'), 0)
        lines[ifilter:ifilter] = ['*nat', ':PREROUTING ACCEPT [0:0]'] + desired + ['COMMIT', '']

open(br, 'w', encoding='utf-8').write('\n'.join(lines))
print('  fast-строк в файле: %d' % len(desired))
PY

# ── ufw allow-from для origin (не общий allow) ───────────────────────────────
if [ "$DISABLE" = 1 ]; then
  hdr "ufw: снимаю allow на :$VISION_PORT"
  # удаляем все правила, ведущие на VISION_PORT (по номеру, с конца)
  while true; do
    n=$(ufw status numbered 2>/dev/null | grep -E "(^|[^0-9])${VISION_PORT}(/tcp)?[[:space:]]" | grep -oE '^\[[ 0-9]+\]' | head -1 | tr -dc '0-9')
    [ -n "$n" ] || break
    yes | ufw delete "$n" >/dev/null 2>&1 || break
  done
  log "ufw allow на :$VISION_PORT снят (если были)."
else
  hdr "ufw allow-from"
  for o in "${ORIGINS[@]}"; do
    ufw allow from "$o" to any port "$VISION_PORT" proto tcp comment 'imperia origin fastpath' >/dev/null 2>&1 \
      && log "ufw: from $o → :$VISION_PORT" || warn "ufw: правило from $o уже есть / не добавилось"
  done
fi

# ── Применяем ────────────────────────────────────────────────────────────────
hdr "ufw reload"
if ufw reload >/dev/null 2>&1; then
  log "ufw reload OK."
else
  err "ufw reload ПРОВАЛ — откатываю $BR."
  cp -a "$BK" "$BR"; ufw reload >/dev/null 2>&1
  err "Откат выполнен. Пришли вывод — разберёмся."; exit 1
fi

# ── Зачистка СТУХШИХ живых fast-правил (ufw reload их не сбрасывает).
# ВАЖНО: ядро печатает правило нормализованно (`-s IP/32`, `-m tcp`), поэтому
# СРАВНИВАТЬ ПО СТРОКЕ с DESIRED нельзя — не совпадёт и снесёт нужное правило.
# Матчим семантически: source-IP правила должен быть среди текущих origin
# (в режиме --disable ORIGINS пуст → сносим все fast-правила, что и требуется).
hdr "Сверка живых правил (nat PREROUTING)"
CLEANED=0
declare -A _seen_fast
while read -r rule; do
  [ -n "$rule" ] || continue
  src=$(grep -oE -- '-s [0-9.]+' <<<"$rule" | awk '{print $2}' | cut -d/ -f1)
  keep=0
  for o in "${ORIGINS[@]:-}"; do [ -n "$o" ] && [ "$src" = "$o" ] && { keep=1; break; }; done
  del="${rule/#-A /-D }"
  if [ "$keep" = 0 ]; then
    # shellcheck disable=SC2086
    iptables -t nat $del 2>/dev/null && { CLEANED=1; warn "снял стухшее живое (src '$src' не в origins): $del"; }
  elif [ -n "${_seen_fast[$rule]:-}" ]; then
    # ДУБЛЬ валидного origin-правила: накопился за несколько прогонов (ufw reload
    # его не схлопывает — раньше зачистка трогала только чужие src). Оставляем одно,
    # лишние снимаем (снимок фиксирован → N дублей = N-1 удалений → остаётся одно).
    # shellcheck disable=SC2086
    iptables -t nat $del 2>/dev/null && { CLEANED=1; warn "снял дубль fast-правила: $del"; }
  else
    _seen_fast[$rule]=1
  fi
done < <(iptables -t nat -S PREROUTING 2>/dev/null | fast_pat)
[ "$CLEANED" = 0 ] && log "стухших/дублей живых fast-правил нет."

iptables -t nat -S PREROUTING 2>/dev/null | fast_pat | sed 's/^/  /' || true

hdr "Готово"
if [ "$DISABLE" = 1 ]; then
  echo "Fast-путь origin→exit ВЫКЛЮЧЕН. origin снова пойдёт по WS (если аутбаунд там)."
  echo "Откат отката: bash $0"
else
  echo "Fast-путь включён: трафик от ${ORIGINS[*]} на :443 → xray :$VISION_PORT (в обход nginx)."
  echo "Дальше — переключи origin-аутбаунд на Vision (runbook, Шаг C) и проверь сквозняк."
  echo "Откат: bash $0 --disable   (или cp -a $BK $BR && ufw reload)"
fi
