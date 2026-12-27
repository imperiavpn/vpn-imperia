#!/usr/bin/env bash
# update_geo_files.sh — обновляет geoip.dat / geosite.dat в GEO_FILES_DIR.
#
# Зачем: клиент на чистой ОС не может скачать гео-файлы с github (блок в РФ),
# из-за чего ломается routing внутри VPN-конфига. Мы качаем гео НА СЕРВЕРЕ
# (где зеркало/github доступны) и раздаём клиентам с /geo/*.dat (см.
# api/web.geo_file). Этот скрипт держит локальную копию свежей.
#
# Источники (по порядку): GEO_MIRROR_BASE (fastly/jsdelivr) → github releases.
# Запись атомарная (скачиваем во временный файл, потом install).
#
# Рядом с каждым .dat кладём <file>.sha256 (та же hex-строка, что отдаёт
# GET /geo/<file>.sha256). Зачем: INCY сначала качает .sha256 (несколько байт)
# и при совпадении НЕ качает полный файл; плюс сам прогон НЕ перезаписывает
# файл, если содержимое не изменилось — mtime остаётся прежним, а значит и
# LastUpdated в подписке, и клиенты не тянут те же 12-16 МБ заново.
#
# Установка автопрогона (раз в сутки), см. scripts/systemd/sihageo-update.*:
#   sudo cp scripts/systemd/sihageo-update.{service,timer} /etc/systemd/system/
#   sudo systemctl daemon-reload
#   sudo systemctl enable --now sihageo-update.timer
#   sudo systemctl start sihageo-update.service   # первый прогон сразу
#
# Ручной прогон: bash scripts/update_geo_files.sh
set -euo pipefail

DEST="${GEO_FILES_DIR:-/opt/vpn_billing/backend/siha-billing/geo}"
PRIMARY="${GEO_MIRROR_BASE:-https://fastly.jsdelivr.net/gh/Loyalsoldier/v2ray-rules-dat@release}"
FALLBACK="https://github.com/Loyalsoldier/v2ray-rules-dat/releases/latest/download"
# Мастер-сервер в РФ может не доставать github/зеркало напрямую → curl через прокси.
# ЕДИНЫЙ ИСТОЧНИК ИСТИНЫ — PROXY_URL (бот-прокси): GEO_FETCH_PROXY падает на него.
# Юнит .env не грузит, поэтому если прокси нет в env — читаем прямо из .env
# (сначала GEO_FETCH_PROXY — override, иначе PROXY_URL). Оба пусты → напрямую.
ENVF="${SIHA_ENV_FILE:-/opt/vpn_billing/backend/siha-billing/.env}"
env_val() {                     # значение ключа из .env (без кавычек); нет файла → пусто
  local v=""
  [ -f "$ENVF" ] || return 0
  v="$(grep -E "^$1=" "$ENVF" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
  printf '%s' "$v"
}

PROXY="${GEO_FETCH_PROXY:-${PROXY_URL:-}}"
if [ -z "$PROXY" ]; then
  PROXY="$(env_val GEO_FETCH_PROXY)"
  [ -n "$PROXY" ] || PROXY="$(env_val PROXY_URL)"
fi

# Приложение ходит через ЖИВУЮ ноду ПУЛА (stores/proxy_pool), а не через
# статический PROXY_URL: пул держит выбранную ноду в Redis `proxypool:current`
# (sticky, общий для процессов). Берём ТУ ЖЕ запись и подставляем её хост в
# шаблон — схема/логин/пароль/порт из него, как в чистой
# proxy_pool.proxy_url_for_host. Иначе гео идёт через ноду, которую приложение
# давно считает мёртвой (боевой дек-2026). Нет redis-cli/ключа → шаблон как был.
cfg_escape() {                  # значение для конфига curl: \ и " экранируем
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

pool_proxy() {
  local tpl="$1" host rh rp db
  [ -n "$tpl" ] || return 0
  command -v redis-cli >/dev/null 2>&1 || return 0
  rh="$(env_val REDIS_HOST)"; rp="$(env_val REDIS_PORT)"; db="$(env_val REDIS_DB_SESSIONS)"
  host="$(redis-cli -h "${rh:-127.0.0.1}" -p "${rp:-6379}" -n "${db:-2}" \
            get proxypool:current 2>/dev/null | tr -d '[:space:]' || true)"
  [ -n "$host" ] || return 0
  # Шаблон идёт в python ЧЕРЕЗ stdin, а не аргументом: argv виден в `ps`.
  printf '%s\n%s\n' "$tpl" "$host" | python3 -c '
import sys
from urllib.parse import urlsplit, urlunsplit
parts = (sys.stdin.read().split("\n") + ["", ""])[:2]
tpl, host = parts[0].strip(), parts[1].strip()
if not tpl or not host:
    raise SystemExit(0)
if "://" not in tpl:
    tpl = "http://" + tpl
try:
    u = urlsplit(tpl); port = u.port
except ValueError:
    raise SystemExit(0)
if ":" in host and not host.startswith("["):
    host = "[" + host + "]"
netloc = (host + ":" + str(port)) if port else host
ui = (u.username + ((":" + u.password) if u.password else "") + "@") if u.username else ""
print(urlunsplit((u.scheme or "http", ui + netloc, "", "", "")))
' 2>/dev/null || true
}
# «direct» (а также none/off/no/-) = качать НАПРЯМУЮ, не трогая PROXY_URL
# (он нужен боту и платежам — отключать гео-прокси отдельным значением).
case "$(printf '%s' "$PROXY" | tr '[:upper:]' '[:lower:]')" in
  direct|none|off|no|-) PROXY="" ;;
esac

if [ -n "$PROXY" ]; then
  POOLED="$(pool_proxy "$PROXY")"
  if [ -n "$POOLED" ] && [ "$POOLED" != "$PROXY" ]; then
    # В журнал — БЕЗ кредов (его читают не только мы).
    echo "[info] прокси-нода из пула: $(printf '%s' "$POOLED" | sed -E 's#://[^@]*@#://***@#')"
    PROXY="$POOLED"
  fi
fi
# Базовый curl БЕЗ прокси (прокси добавляется попыткой, см. fetch_one).
# --connect-timeout: мёртвая прокси-нода должна отваливаться за секунды, а не
# держать прогон минутами (боевой дек-2026: в drop-in юнита была прописана
# нода, которой давно нет → каждый ночной прогон висел ~25 мин и падал, базы
# не обновлялись полтора месяца и никто этого не видел).
CURL=(curl -fsSL --retry 2 --max-time 120 --connect-timeout 8)

mkdir -p "$DEST"

fetch_one() {
  local file="$1" tmp rc=1 url size new_sum old_sum via crc
  tmp="$(mktemp)"
  # Перебираем источники по очереди и проверяем размер ПОСЛЕ КАЖДОГО: зеркало
  # (fastly/jsdelivr) иногда отдаёт битый файл с HTTP 200 (напр. geoip.dat в
  # 199 байт). Раньше `curl PRIMARY || curl FALLBACK` считал такой ответ
  # успехом и НЕ пробовал github → sanity-check резал 199 байт и весь прогон
  # падал с кодом 1. Теперь битый ответ зеркала = «пробуем следующий источник».
  for url in "${PRIMARY%/}/$file" "$FALLBACK/$file"; do
   # ПРОКСИ — основной путь (зеркало/github из РФ периодически блокируют), но
   # если прокси-нода не отвечает, пробуем ТОТ ЖЕ адрес напрямую: лучше взять
   # базы прямым путём, чем остаться со стухшими. Прокси не задан → только direct.
   for via in proxy direct; do
    [ "$via" = proxy ] && [ -z "$PROXY" ] && continue
    # Прокси отдаём curl КОНФИГОМ ЧЕРЕЗ stdin (-K -), а не флагом --proxy:
    # командная строка процесса видна в `ps` и в `systemctl status`, и пароль
    # прокси утёк именно так (дек-2026). Переменная ALL_PROXY не годится —
    # системный `https_proxy`, если он задан, её перебивает.
    # direct: --noproxy '*' отключает и прокси из переменных окружения.
    if [ "$via" = proxy ]; then
      printf 'proxy = "%s"\n' "$(cfg_escape "$PROXY")" \
        | "${CURL[@]}" -K - "$url" -o "$tmp" && crc=0 || crc=$?
    else
      "${CURL[@]}" --noproxy '*' "$url" -o "$tmp" && crc=0 || crc=$?
    fi
    if [ "$crc" = 0 ]; then
      # sanity-check: файл заметного размера (гео-базы — сотни КБ+), не HTML-ошибка
      size="$(stat -c%s "$tmp" 2>/dev/null || echo 0)"
      if [ "$size" -gt 1024 ]; then
        # Содержимое НЕ изменилось → файл не трогаем ВООБЩЕ (mtime прежний) и
        # .sha256 не переписываем. Иначе ежедневный прогон менял бы mtime и
        # LastUpdated в подписке, а клиенты (INCY/HAPP) качали бы те же 12–16 МБ
        # заново. Хеш — тот же, что отдаём клиенту в <file>.sha256 (INCY качает
        # его первым и при совпадении пропускает полный файл).
        new_sum="$(sha256sum "$tmp" | cut -d" " -f1)"
        old_sum=""
        [ -f "$DEST/$file.sha256" ] && old_sum="$(cut -d" " -f1 < "$DEST/$file.sha256" | tr -d "[:space:]")"
        if [ -z "$old_sum" ] && [ -f "$DEST/$file" ]; then
          old_sum="$(sha256sum "$DEST/$file" | cut -d" " -f1)"
        fi
        if [ -n "$old_sum" ] && [ "$old_sum" = "$new_sum" ] && [ -f "$DEST/$file" ]; then
          # .sha256 мог отсутствовать (первый прогон после обновления) — создаём.
          if [ ! -f "$DEST/$file.sha256" ]; then
            printf "%s\n" "$new_sum" > "$DEST/$file.sha256.tmp"
            chmod 644 "$DEST/$file.sha256.tmp"
            mv -f "$DEST/$file.sha256.tmp" "$DEST/$file.sha256"
          fi
          echo "[same] $DEST/$file не изменился ($size bytes, $new_sum) — ничего не перезаписываю"
          rc=0
          break
        fi
        install -D -m644 "$tmp" "$DEST/$file"
        # .sha256 пишем ПОСЛЕ самого файла и атомарно: если клиент успел забрать
        # старый хеш — он просто перекачает позже, а вот «новый хеш у старого
        # файла» заставил бы его считать протухшее актуальным.
        printf "%s\n" "$new_sum" > "$DEST/$file.sha256.tmp"
        chmod 644 "$DEST/$file.sha256.tmp"
        mv -f "$DEST/$file.sha256.tmp" "$DEST/$file.sha256"
        echo "[ok] $DEST/$file ($size bytes, $new_sum <- $url, $via)"
        rc=0
        break
      fi
      echo "[skip] $file с $url ($via) мал ($size bytes) — пробую дальше" >&2
    else
      echo "[warn] $file: $url через $via не ответил — пробую дальше" >&2
    fi
   done
   [ "$rc" -eq 0 ] && break
  done
  [ "$rc" -ne 0 ] && echo "[err] $file: ни один источник не дал валидный файл — оставляю старую копию" >&2
  rm -f "$tmp"
  return "$rc"
}

status=0
fetch_one geoip.dat   || status=1
fetch_one geosite.dat || status=1
exit "$status"
