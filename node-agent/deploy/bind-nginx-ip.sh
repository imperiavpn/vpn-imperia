#!/bin/bash
# ============================================================================
# bind-nginx-ip.sh — Фаза 2, шаг 1: привязать nginx к ОДНОМУ IP (HTTP-IP).
#
# ПРОБЛЕМА, которую чиним: nginx слушает 0.0.0.0:443 (ВСЕ IP), поэтому xray
# не может занять свой <REALITY-IP>:443 (или любой инбаунд на конкретном
# IP:443) → xray-core падает ЦЕЛИКОМ (exit 255) и все инбаунды ноды лежат.
#
# ЧТО ДЕЛАЕТ: находит свободный IP (не занятый инбаундами), привязывает к
# нему nginx (listen <IP>:443), рестартит x-ui — освобождённые IP:443
# занимают REALITY/Hysteria/прочие инбаунды. Бэкап + nginx -t + авто-откат.
#
# ВЫБОР IP:
#   • 1 свободный  → берётся автоматически;
#   • ≥2 свободных → меню 1) .. 2) .. ; ввод цифры; пусто → случайный;
#   • 0 свободных  → отказ + подсказка освободить IP (ничего не меняет).
#
# Единый выход в интернет (single-egress) здесь НЕ трогается — отдельный шаг.
# IPv6 (listen [::]:443) не трогаем — конфликтов по IPv6 нет.
#
# Запуск на ноде (root):  bash bind-nginx-ip.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log(){ echo -e "${GREEN}[+]${NC} $*"; }
warn(){ echo -e "${YELLOW}[!]${NC} $*"; }
err(){ echo -e "${RED}[✗]${NC} $*" >&2; }
hdr(){ echo -e "\n${BLUE}══════ $* ══════${NC}"; }
ask(){ local p="$1" d="${2:-}" a; read -r -p "$p" a </dev/tty || a=""; echo "${a:-$d}"; }

# Неинтерактив (запуск С МАСТЕРА через node-agent `set-ingress-ip`): HTTP_IP задаёт
# IP явно (пропускает меню), IMPERIA_NONINTERACTIVE=1 запрещает любые вопросы (вместо
# ask → варнинг/отказ, не виснем в curl|bash), DRY_RUN=1 — только показать план.
WANT_IP="${HTTP_IP:-}"; NONINT="${IMPERIA_NONINTERACTIVE:-0}"; DRY="${DRY_RUN:-0}"

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }
command -v jq >/dev/null 2>&1 || { warn "ставлю jq"; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq </dev/null >/dev/null 2>&1 || { err "нужен jq"; exit 1; }; }

AP=/etc/nginx/sites-available/imperia
[ -f "$AP" ] || { err "нет $AP"; exit 1; }

# xray config
CFG=""
for c in /usr/local/x-ui/bin/config.json /etc/x-ui/config.json \
         /usr/local/x-ui/config.json /usr/local/etc/xray/config.json; do
  [ -f "$c" ] && { CFG="$c"; break; }
done
[ -n "$CFG" ] || { err "не нашёл xray config.json — покажи: ls -l /usr/local/x-ui/bin/"; exit 1; }
jq -e . "$CFG" >/dev/null 2>&1 || { err "$CFG не парсится jq"; exit 1; }
log "xray config: $CFG"

# 1) все глобальные IPv4
mapfile -t ALL < <(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u)
[ "${#ALL[@]}" -ge 1 ] || { err "нет глобальных IPv4"; exit 1; }

# 2) IP, занятые инбаундами (конкретные listen, не loopback/any)
mapfile -t TAKEN < <(jq -r '.inbounds[]?.listen // empty' "$CFG" | grep -E '^[0-9]+\.' | grep -vE '^(127\.|0\.0\.0\.0$)' | sort -u)
# инбаунды на 0.0.0.0 (любой IP) — для multi-IP это неоднозначно
ANY=$(jq -r '.inbounds[]? | select((.listen//"0.0.0.0")=="0.0.0.0") | "  \(.tag//"-") :\(.port//"-")"' "$CFG")

hdr "IP сервера и инбаунды"
echo "Все IPv4:"; printf '  %s\n' "${ALL[@]}"
echo "Заняты инбаундами:"; [ "${#TAKEN[@]}" -gt 0 ] && printf '  %s\n' "${TAKEN[@]}" || echo "  (нет привязок к конкретному IP)"
[ -n "$ANY" ] && { warn "Инбаунды на 0.0.0.0 (любой IP) — им лучше задать конкретный listen в 3x-ui:"; echo "$ANY"; }

# 3) свободные = ALL - TAKEN
declare -A T; for x in "${TAKEN[@]}"; do T["$x"]=1; done
FREE=(); for x in "${ALL[@]}"; do [ -z "${T[$x]:-}" ] && FREE+=("$x"); done

hdr "Свободные IP (кандидаты для nginx)"
[ "${#FREE[@]}" -gt 0 ] && printf '  %s\n' "${FREE[@]}" || echo "  (нет)"

# 4) выбор HTTP-IP
HTTP_IP=""
if [ -n "$WANT_IP" ]; then
  # Явный IP (env, с мастера): ДОЛЖЕН существовать на ноде и НЕ быть занят инбаундом
  # (иначе nginx отнимет IP:443 у инбаунда). Идемпотентно: если nginx уже на нём — ок
  # (он не в TAKEN, т.к. TAKEN считается по инбаундам, не по nginx).
  in_all=0; for x in "${ALL[@]}"; do [ "$x" = "$WANT_IP" ] && in_all=1; done
  [ "$in_all" = 1 ] || { err "IP $WANT_IP не найден на ноде. Есть: ${ALL[*]}"; exit 2; }
  if [ -n "${T[$WANT_IP]:-}" ]; then
    err "IP $WANT_IP занят инбаундом — для nginx нужен СВОБОДНЫЙ. Свободные: ${FREE[*]:-нет}"; exit 2; fi
  HTTP_IP="$WANT_IP"; log "Явный HTTP-IP (env): $HTTP_IP"
elif [ "${#FREE[@]}" -eq 0 ]; then
  err "Свободных IP нет — nginx не к чему привязать, не поломав инбаунд. Ничего не менял."
  echo "Освободи IP одним из способов и запусти снова:"
  echo "  (а) добавь ещё один IP на сервер;"
  echo "  (б) в 3x-ui поменяй listen одного инбаунда (или выключи его), освободив IP."
  exit 1
elif [ "${#FREE[@]}" -eq 1 ]; then
  HTTP_IP="${FREE[0]}"; log "Свободный IP один — беру автоматически: $HTTP_IP"
elif [ "$NONINT" = 1 ]; then
  err "Несколько свободных IP (${FREE[*]}), а HTTP_IP не задан — в неинтерактивном режиме не угадываю. Передай HTTP_IP=<ip>."
  exit 2
else
  echo "Несколько свободных IP. Какой отдать nginx? (Enter = случайный)"
  i=1; for x in "${FREE[@]}"; do echo "  $i) $x"; i=$((i+1)); done
  sel=$(ask "Номер: " "")
  if [ -z "$sel" ]; then
    HTTP_IP="${FREE[$((RANDOM % ${#FREE[@]}))]}"; log "Пусто → случайный: $HTTP_IP"
  elif [[ "$sel" =~ ^[0-9]+$ ]] && [ "$sel" -ge 1 ] && [ "$sel" -le "${#FREE[@]}" ]; then
    HTTP_IP="${FREE[$((sel-1))]}"; log "Выбран: $HTTP_IP"
  else
    err "Неверный ввод '$sel' — отмена."; exit 1
  fi
fi

# 4b) DNS-страховка: домен(ы) сайта должны вести на HTTP_IP (иначе WS-клиенты отвалятся)
mapfile -t DOMS < <(grep -oP 'server_name\s+\K[^;]+' "$AP" | tr ' ' '\n' | grep -vE '^_$' | sort -u)
if [ "${#DOMS[@]}" -gt 0 ]; then
  hdr "Проверка DNS (A-запись сайта должна вести на $HTTP_IP)"
  mismatch=1
  for d in "${DOMS[@]}"; do
    a=$(getent ahostsv4 "$d" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ')
    echo "  $d -> ${a:-нет A-записи}"
    echo " $a " | grep -q " $HTTP_IP " && mismatch=0
  done
  if [ "$mismatch" = 1 ]; then
    warn "Ни один домен из server_name не указывает на $HTTP_IP."
    warn "NB: server_name в imperia.conf может быть шаблонным (www.example.invalid…), а не"
    warn "реальным доменом ноды (напр. nl.example.invalid) — тогда это ложная тревога."
    warn "Проверь сам: dig +short <домен-этой-ноды> должен вернуть $HTTP_IP."
    warn "Если клиенты ходят по IPv4 на IP, отличный от $HTTP_IP — они отвалятся,"
    warn "пока не поправишь A-запись. IPv6 не затрагивается."
    if [ "$NONINT" = 1 ]; then
      warn "Неинтерактивный режим — продолжаю (проверь A-запись домена ноды сам)."
    else
      yn=$(ask "Всё равно привязать nginx к $HTTP_IP? (y/N): " "n")
      case "$yn" in y|Y) ;; *) err "Отмена."; exit 1;; esac
    fi
  fi
fi

# DRY-RUN (с мастера): показать план и выйти, ничего не меняя.
if [ "$DRY" = 1 ]; then
  hdr "DRY-RUN · nginx на $HTTP_IP:443"
  echo "  сейчас: $(grep -nE '^\s*listen .*443 ssl' "$AP" | head -1)"
  echo "  стало бы: listen ${HTTP_IP}:443 ssl default_server;"
  log "DRY-RUN: ничего не менял. Повтор без DRY_RUN применит."
  exit 0
fi

# 5) применяем
hdr "Привязка nginx к $HTTP_IP:443"
echo "  сейчас: $(grep -nE '^\s*listen .*443 ssl' "$AP" | head -1)"
BK="$AP.bak.bindip.$(date +%Y%m%d-%H%M%S)"
cp -a "$AP" "$BK"; log "бэкап: $BK"

# IPv4 ГЛАВНЫЙ listen: переписываем ТОЛЬКО строку с default_server (основной
# блок сайта). НЕЛЬЗЯ трогать маскировочную `listen <HY-IP>:443 ssl;` (у неё
# нет default_server, её ставит mask-hysteria-ip.sh) — иначе она получит тот
# же HTTP_IP → дубликат listen → `nginx -t` падает и всё откатывается. IPv6
# `listen [::]:443 ssl default_server;` тоже не матчится: `([0-9.]+:)?443` не
# ложится на `[::]:443`. (Инцидент: смена IP на P2G-Netherlands-1.)
sed -i -E "s/^([[:space:]]*)listen[[:space:]]+([0-9.]+:)?443 ssl[[:space:]]+default_server;/\1listen ${HTTP_IP}:443 ssl default_server;/" "$AP"
echo "  стало:  $(grep -nE '^\s*listen .*443 ssl' "$AP" | head -1)"

if nginx -t; then
  # ВАЖНО: именно restart, а не reload. При сужении 0.0.0.0:443 → <IP>:443
  # мягкий reload не может забиндить <IP>:443, пока старый мастер держит
  # 0.0.0.0:443 (тот же порт) → пишет 'still could not bind()' в error.log и
  # ОСТАЁТСЯ на старом 0.0.0.0:443. Только stop→start освобождает wildcard.
  systemctl restart nginx; log "nginx перезапущен — IPv4 только на $HTTP_IP:443."
else
  err "nginx -t ПРОВАЛ — откатываю."
  cp -a "$BK" "$AP"; nginx -t && systemctl restart nginx
  err "Откат выполнен. Пришли вывод — разберёмся."; exit 1
fi

# 6) поднимаем xray/инбаунды
hdr "Перезапуск x-ui (xray займёт освобождённые IP:443)"
systemctl restart x-ui 2>/dev/null || warn "не смог рестартнуть x-ui — сделай вручную: systemctl restart x-ui"
sleep 3
echo "--- слушатели :443 (tcp/udp) ---"
{ ss -tlnp 2>/dev/null | grep ':443 '; ss -ulnp 2>/dev/null | grep ':443 '; } || true
echo "--- x-ui лог (хвост) ---"
journalctl -u x-ui --since "40 sec ago" --no-pager 2>/dev/null | tail -n 8

hdr "Готово"
echo "nginx: IPv4 только на $HTTP_IP:443. Остальные IP:443 свободны под инбаунды."
echo "УСПЕХ, если в логе выше НЕТ 'address already in use', а в слушателях виден"
echo "REALITY-IP:443 (tcp) и Hysteria-IP:443 (udp)."
echo "Откат: cp -a $BK $AP && nginx -t && systemctl restart nginx && systemctl restart x-ui"
