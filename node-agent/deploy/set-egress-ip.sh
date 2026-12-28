#!/bin/bash
# ============================================================================
# set-egress-ip.sh — единый выходной IP для ВСЕХ инбаундов ноды (single egress).
#
# Задача: клиент входит через любой из каналов (WS/gRPC/xHTTP на HTTP-IP,
# REALITY на своём IP, Hysteria на своём IP), но в интернет нода выходит
# ВСЕГДА с одного IP (IP1) — чтобы сервисы (Instagram и т.п.) не видели
# «скачущий» source при переключении каналов в клиенте.
#
# КАК: выставляем `src <IP1>` у маршрута по умолчанию. Тогда все исходящие
# соединения ноды (xray freedom-outbound всех каналов) уходят с IP1.
# Входящие (REALITY/Hysteria на своих IP, SSH) НЕ затрагиваются — их сокеты
# привязаны к своим адресам. Никакого SNAT (тот переписал бы и ответы на
# входящие → порвал бы REALITY/Hysteria). Ничего не перегружает.
#
# Идемпотентно, проверка через IMPERIA_IP_PROBES, персист (systemd-oneshot), откат.
# Запуск на ноде (root):  bash set-egress-ip.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
G='\033[0;32m'; Y='\033[1;33m'; R='\033[0;31m'; B='\033[0;34m'; N='\033[0m'
log(){ echo -e "${G}[+]${N} $*"; }
warn(){ echo -e "${Y}[!]${N} $*"; }
err(){ echo -e "${R}[✗]${N} $*" >&2; }
hdr(){ echo -e "\n${B}══════ $* ══════${N}"; }
ask(){ local p="$1" d="${2:-}" a; read -r -p "$p" a </dev/tty || a=""; echo "${a:-$d}"; }

# Неинтерактив (запуск С МАСТЕРА через node-agent `set-egress-ip`): EGRESS задаёт
# выходной IP явно (пропускает меню), IMPERIA_NONINTERACTIVE=1 запрещает вопросы,
# DRY_RUN=1 — только показать план, маршрут не трогать.
WANT_EGRESS="${EGRESS:-}"; NONINT="${IMPERIA_NONINTERACTIVE:-0}"; DRY="${DRY_RUN:-0}"

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }

DEF="$(ip route show default 2>/dev/null | head -1)"
[ -n "$DEF" ] || { err "нет маршрута по умолчанию"; exit 1; }
GW="$(awk '{for(i=1;i<=NF;i++) if($i=="via") print $(i+1)}' <<<"$DEF")"
DEV="$(awk '{for(i=1;i<=NF;i++) if($i=="dev") print $(i+1)}' <<<"$DEF")"
CUR_SRC="$(awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}' <<<"$DEF")"
log "default route: ${DEF}"
log "gw=$GW dev=$DEV текущий src=${CUR_SRC:-'(не задан → ядро выбирает primary)'}"

# ── IP сервера ──────────────────────────────────────────────────────────────
hdr "IP сервера (кандидаты для выходного IP)"
mapfile -t IPS < <(ip -4 -o addr show scope global dev "$DEV" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | sort -u)
[ "${#IPS[@]}" -ge 1 ] || { err "нет глобальных IPv4 на $DEV"; exit 1; }
i=1; for x in "${IPS[@]}"; do
  mark=""; [ "$x" = "$CUR_SRC" ] && mark=" (текущий выход)"
  echo "  $i) $x$mark"; i=$((i+1)); done

# ── выбор egress ────────────────────────────────────────────────────────────
if [ -n "$WANT_EGRESS" ]; then
  # Явный IP (env, с мастера): должен быть на интерфейсе дефолт-маршрута.
  ok=0; for x in "${IPS[@]}"; do [ "$x" = "$WANT_EGRESS" ] && ok=1; done
  [ "$ok" = 1 ] || { err "IP $WANT_EGRESS не найден на $DEV. Есть: ${IPS[*]}"; exit 2; }
  EGRESS="$WANT_EGRESS"; log "Явный выходной IP (env): $EGRESS"
elif [ "${#IPS[@]}" -eq 1 ]; then
  EGRESS="${IPS[0]}"; log "IP один — беру его: $EGRESS"
elif [ "$NONINT" = 1 ]; then
  err "Несколько IP (${IPS[*]}), а EGRESS не задан — в неинтерактивном режиме не угадываю. Передай EGRESS=<ip>."
  exit 2
else
  sel=$(ask "Каким IP выходить в интернет? номер (Enter = 1): " "1")
  if [[ "$sel" =~ ^[0-9]+$ ]] && [ "$sel" -ge 1 ] && [ "$sel" -le "${#IPS[@]}" ]; then
    EGRESS="${IPS[$((sel-1))]}"
  else err "неверный ввод '$sel'"; exit 1; fi
  log "выбран выходной IP: $EGRESS"
fi

# ── применяем: src у default-route ──────────────────────────────────────────
hdr "Ставлю src=$EGRESS на маршрут по умолчанию"
# сохраняем текущий маршрут для отката; строим новый (убираем старый src, ставим наш)
NEWDEF="$(sed -E 's/ src [0-9.]+//' <<<"$DEF") src $EGRESS"
echo "  было:  $DEF"
echo "  стало: $NEWDEF"
if [ "$DRY" = 1 ]; then
  log "DRY-RUN: маршрут не трогал (текущий src=${CUR_SRC:-'(ядро выбирает)'} → стало бы $EGRESS). Повтор без DRY_RUN применит."
  exit 0
fi
# shellcheck disable=SC2086
if ip route replace $NEWDEF; then log "маршрут обновлён"; else err "ip route replace упал"; exit 1; fi

# ── проверка: с какого IP реально выходим ───────────────────────────────────
hdr "Проверка реального выходного IP (IMPERIA_IP_PROBES)"
REAL=""
for u in ${IMPERIA_IP_PROBES:-}; do
  [[ "$u" == https://* ]] || continue
  REAL="$(curl -s --max-time 8 "$u" 2>/dev/null | tr -d '[:space:]')"
  [[ "$REAL" =~ ^[0-9.]+$ ]] && break
done
echo "  нода выходит с: ${REAL:-'?'}"
if [ "$REAL" = "$EGRESS" ]; then
  log "УСПЕХ: выход строго с $EGRESS"
elif [ -z "$REAL" ]; then
  warn "не смог определить внешний IP (нет сети?) — проверь вручную: curl <IP_PROBE>"
else
  err "выход с $REAL, а не $EGRESS! Откатываю маршрут."
  # shellcheck disable=SC2086
  ip route replace $DEF
  err "Откат выполнен. Возможно провайдер жёстко привязывает src — пришли вывод, разберёмся."
  exit 1
fi

# ── персист (systemd-oneshot) ───────────────────────────────────────────────
hdr "Персистентность (переживёт ребут)"
cat > /etc/systemd/system/imperia-egress.service <<EOF
[Unit]
Description=imperia: единый выходной IP $EGRESS (src у default-route)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
# на всякий: ждём появления маршрута, потом ставим src
ExecStart=/bin/sh -c 'ip route replace \$(ip route show default | head -1 | sed -E "s/ src [0-9.]+//") src $EGRESS'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable imperia-egress.service >/dev/null 2>&1 && log "imperia-egress.service включён"

hdr "Готово"
echo "Единый выходной IP: $EGRESS. Все каналы (WS/gRPC/xHTTP/REALITY/Hysteria)"
echo "выходят в интернет с него. Входящие на .196/.198 и SSH не затронуты."
echo "Проверка в любой момент: curl -s <IP_PROBE>"
echo "Откат: systemctl disable --now imperia-egress.service; ip route replace $DEF"
