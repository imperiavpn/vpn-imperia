#!/bin/bash
# ============================================================================
# issue_sub_cert.sh — Часть 2: выпустить сертификат на CDN-домен подписки на
# МАСТЕРЕ + установить изолированный nginx server-блок (для фолбэка «CF→мастер»).
#
#   issue_sub_cert.sh --domain <d> --block-file <F> [--dry-run]
#
# Привилегированная часть (certbot + установка файла + nginx -t + reload/откат).
# server-блок РЕНДЕРИТ бэкенд (чистая stores.sub_cert.nginx_server_block, тест=бой)
# и передаёт сюда файлом (--block-file) — тут дублирования логики нет.
#
# Метод выпуска: DNS-01 Cloudflare (certbot --dns-cloudflare) — работает БЕЗ того,
# чтобы домен резолвился на мастер (можно пред-выпустить серты заранее, не трогая
# A-записи). Нужен CF-токен в $CERTBOT_CF_INI (деф. /etc/letsencrypt/cloudflare.ini,
# chmod 600). Фолбэк — webroot ($CERTBOT_WEBROOT), если DNS-креды не заданы.
#
# ENV (для тестов переопределяемы): NGX_SITES_DIR (куда класть блок),
#   CERTBOT_CF_INI, CERTBOT_WEBROOT, CERTBOT_EXTRA (доп. флаги certbot).
# Вывод — ОДНОЙ JSON-строкой; exit 0 = ok. Идемпотентно: certbot не перевыпускает
# валидный серт; установка блока — overwrite + nginx -t.
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"

NGX_SITES_DIR="${NGX_SITES_DIR:-/etc/nginx/sites-enabled}"
CERTBOT_CF_INI="${CERTBOT_CF_INI:-/etc/letsencrypt/cloudflare.ini}"
CERTBOT_WEBROOT="${CERTBOT_WEBROOT:-}"
CERTBOT_EXTRA="${CERTBOT_EXTRA:-}"

domain=""; block_file=""; dry=0; cert_only=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --domain) domain="${2:-}"; shift 2 ;;
    --block-file) block_file="${2:-}"; shift 2 ;;
    --dry-run) dry=1; shift ;;
    --cert-only) cert_only=1; shift ;;   # только certbot, без nginx-блока (edge-домены)
    *) shift ;;
  esac
done

json_esc(){ local s; s=$(printf '%s' "$1" | tr '\000-\037\177' ' '); s="${s//\\/\\\\}"; s="${s//\"/\\\"}"; printf '%s' "$s"; }
emit(){ printf '{"ok":%s,"msg":"%s"%s}\n' "$1" "$(json_esc "$2")" "${3:+,$3}"; }

# валидация домена (буквы/цифры/.-, с точкой) — защита от инъекции в пути/команды
case "$domain" in
  ""|*[!A-Za-z0-9.-]*) emit false "невалидный домен: $(json_esc "$domain")"; exit 2 ;;
esac
case "$domain" in *.*) : ;; *) emit false "домен без точки"; exit 2 ;; esac

TARGET="$NGX_SITES_DIR/siha-sub-$domain.conf"
have_certbot=0; command -v certbot >/dev/null 2>&1 && have_certbot=1
have_nginx=0;   command -v nginx   >/dev/null 2>&1 && have_nginx=1
have_cf=0;      [ -f "$CERTBOT_CF_INI" ] && have_cf=1
method="none"; { [ "$have_cf" = 1 ] && method="dns-cloudflare"; } || { [ -n "$CERTBOT_WEBROOT" ] && method="webroot"; }

extra="\"domain\":\"$(json_esc "$domain")\",\"target\":\"$(json_esc "$TARGET")\",\"certbot\":$([ "$have_certbot" = 1 ] && echo true || echo false),\"nginx\":$([ "$have_nginx" = 1 ] && echo true || echo false),\"method\":\"$method\",\"cert_only\":$([ "$cert_only" = 1 ] && echo true || echo false),\"dry_run\":$([ "$dry" = 1 ] && echo true || echo false)"

if [ "$dry" = 1 ]; then
  msg="dry-run: домен ок; certbot=$([ "$have_certbot" = 1 ] && echo есть || echo НЕТ), метод=$method$([ "$cert_only" = 1 ] && echo ', только серт (без nginx-блока)' || echo ", блок → $TARGET")"
  [ "$have_certbot" = 1 ] && [ "$method" != none ] || msg="$msg ⚠ не готово к живому выпуску (нет certbot или CF-креды/webroot)"
  emit true "$msg" "$extra"; exit 0
fi

if [ "$cert_only" != 1 ]; then
  [ -n "$block_file" ] && [ -f "$block_file" ] || { emit false "нет --block-file (бэкенд рендерит server-блок)" "$extra"; exit 2; }
fi
[ "$have_certbot" = 1 ] || { emit false "certbot не установлен (apt install certbot python3-certbot-dns-cloudflare)" "$extra"; exit 3; }
[ "$cert_only" = 1 ] || [ "$have_nginx" = 1 ] || { emit false "nginx не найден" "$extra"; exit 3; }
[ "$method" != none ]   || { emit false "нет метода выпуска: задай $CERTBOT_CF_INI (CF-токен, chmod 600) или CERTBOT_WEBROOT" "$extra"; exit 3; }

# 1) certbot certonly (идемпотентно: валидный серт не перевыпускается)
if [ "$method" = "dns-cloudflare" ]; then
  certbot certonly --dns-cloudflare --dns-cloudflare-credentials "$CERTBOT_CF_INI" \
    --dns-cloudflare-propagation-seconds 30 -d "$domain" \
    --non-interactive --keep-until-expiring $CERTBOT_EXTRA >/tmp/issue_sub_cert.last 2>&1
else
  certbot certonly --webroot -w "$CERTBOT_WEBROOT" -d "$domain" \
    --non-interactive --keep-until-expiring $CERTBOT_EXTRA >/tmp/issue_sub_cert.last 2>&1
fi
rc=$?
if [ "$rc" != 0 ]; then
  emit false "certbot rc=$rc (см. /tmp/issue_sub_cert.last на мастере)" "$extra"; exit 1
fi

# cert-only (edge-домены): без nginx-блока. Резолвим реальный каталог серта (certbot
# при пересоздании даёт суффикс -0001) → бэкенд проставит master_cert_dir.
if [ "$cert_only" = 1 ]; then
  cert_dir=$(ls -1dt /etc/letsencrypt/live/"$domain" /etc/letsencrypt/live/"$domain"-* 2>/dev/null | head -1)
  [ -n "$cert_dir" ] || cert_dir="/etc/letsencrypt/live/$domain"
  emit true "серт выпущен ($method): $cert_dir" "$extra,\"cert_dir\":\"$(json_esc "$cert_dir")\""
  exit 0
fi

# 2) установить server-блок (overwrite), nginx -t, reload/откат
mkdir -p "$NGX_SITES_DIR" 2>/dev/null || true
had_old=0; [ -f "$TARGET" ] && { had_old=1; cp -a "$TARGET" "$TARGET.bak.$(date +%s)" 2>/dev/null || true; }
cp "$block_file" "$TARGET"
if nginx -t >/dev/null 2>&1; then
  systemctl reload nginx >/dev/null 2>&1 || true
  emit true "серт выпущен ($method) + server-блок установлен; nginx reload" "$extra"; exit 0
else
  if [ "$had_old" = 1 ]; then
    nb=$(ls -1t "$TARGET".bak.* 2>/dev/null | head -1); [ -n "$nb" ] && cp -a "$nb" "$TARGET"
  else
    rm -f "$TARGET"
  fi
  emit false "nginx -t провал после установки блока $domain — откат" "$extra"; exit 1
fi
