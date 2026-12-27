#!/bin/bash
# ============================================================================
# test-issue-sub-cert.sh — offline-тест scripts/issue_sub_cert.sh (Часть 2)
# без реального certbot/nginx. Фейки certbot/nginx/systemctl в PATH, пути —
# временные (NGX_SITES_DIR, CERTBOT_CF_INI). Проверяет:
#   1) dry-run с фейк-certbot + CF-ini → ok:true, method:dns-cloudflare, НИ записи;
#   2) live → certbot вызван, блок установлен в NGX_SITES_DIR, nginx reload;
#   3) nginx -t ПРОВАЛ → откат (новый блок удалён), ok:false;
#   4) битый домен → ok:false, ничего не тронуто;
#   5) нет метода (ни CF-ini, ни webroot) в live → ok:false.
# Запуск:  bash scripts/tests/test-issue-sub-cert.sh   (0 = PASS; 1 = FAIL). Не в CI.
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/../issue_sub_cert.sh"
[ -f "$SCRIPT" ] || { echo "нет $SCRIPT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; SITES="$TMP/sites"; mkdir -p "$BIN" "$STATE" "$SITES"

cat > "$BIN/certbot" <<'FAKE'
#!/bin/bash
echo "certbot $*" >> "$FAKE_STATE/certbot.log"; exit "${FAKE_CERTBOT_RC:-0}"
FAKE
cat > "$BIN/nginx" <<'FAKE'
#!/bin/bash
echo "nginx $*" >> "$FAKE_STATE/nginx.log"
[ "${1:-}" = "-t" ] && exit "${FAKE_NGINX_RC:-0}"; exit 0
FAKE
cat > "$BIN/systemctl" <<'FAKE'
#!/bin/bash
echo "systemctl $*" >> "$FAKE_STATE/systemctl.log"; exit 0
FAKE
chmod +x "$BIN"/*

CFINI="$TMP/cloudflare.ini"; printf 'dns_cloudflare_api_token=TEST\n' > "$CFINI"
BLK="$TMP/block.conf"; printf 'server { server_name cdn7.example.net; }\n' > "$BLK"

export PATH="$BIN:$PATH" FAKE_STATE="$STATE"
export NGX_SITES_DIR="$SITES" CERTBOT_CF_INI="$CFINI"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
reset(){ : > "$STATE/certbot.log"; : > "$STATE/nginx.log"; : > "$STATE/systemctl.log"; rm -f "$SITES"/*.conf "$SITES"/*.bak.* 2>/dev/null; export FAKE_NGINX_RC=0 FAKE_CERTBOT_RC=0; }
run(){ bash "$SCRIPT" "$@" 2>/dev/null; }
TARGET="$SITES/siha-sub-cdn7.example.net.conf"

echo "== 1) dry-run — готово (certbot+CF), без записи =="
reset
OUT=$(run --domain cdn7.example.net --block-file "$BLK" --dry-run)
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .method <<<"$OUT")" = "dns-cloudflare" ] && ok "method dns-cloudflare" || bad "method ($OUT)"
[ ! -s "$STATE/certbot.log" ] && ok "certbot НЕ вызван в dry-run" || bad "certbot вызван в dry-run"
[ ! -f "$TARGET" ] && ok "блок НЕ установлен" || bad "блок установлен в dry-run"

echo "== 2) live — certbot + установка блока + reload =="
reset
OUT=$(run --domain cdn7.example.net --block-file "$BLK")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
grep -q 'certonly' "$STATE/certbot.log" && ok "certbot certonly вызван" || bad "certbot не вызван"
[ -f "$TARGET" ] && grep -q 'cdn7.example.net' "$TARGET" && ok "блок установлен" || bad "блок не установлен"
grep -q 'reload nginx' "$STATE/systemctl.log" && ok "nginx reload" || bad "нет reload"

echo "== 3) nginx -t ПРОВАЛ (новый блок) → откат =="
reset
export FAKE_NGINX_RC=1
OUT=$(run --domain cdn7.example.net --block-file "$BLK")
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false" || bad "ok:false ($OUT)"
[ ! -f "$TARGET" ] && ok "новый блок удалён (откат)" || bad "блок остался при провале"
! grep -q 'reload nginx' "$STATE/systemctl.log" && ok "reload НЕ вызван" || bad "reload при провале"
export FAKE_NGINX_RC=0

echo "== 4) битый домен → ok:false =="
reset
OUT=$(run --domain "bad host" --block-file "$BLK")
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false" || bad "принял битый домен ($OUT)"
[ ! -s "$STATE/certbot.log" ] && ok "certbot не вызван" || bad "certbot вызван на битом домене"

echo "== 5) live без метода (нет CF-ini, нет webroot) → ok:false =="
reset
CERTBOT_CF_INI="$TMP/nope.ini" run --domain cdn7.example.net --block-file "$BLK" > "$STATE/o5" 2>/dev/null
OUT=$(cat "$STATE/o5")
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false без метода" || bad "выпустил без метода ($OUT)"
[ ! -s "$STATE/certbot.log" ] && ok "certbot не вызван без метода" || bad "certbot вызван без метода"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ PASS" || echo "ЕСТЬ ПРОВАЛЫ"
exit "$FAILED"
