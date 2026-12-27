#!/bin/bash
# ============================================================================
# test-set-sub-proxy.sh — offline-тест глагола `set-sub-proxy` node-agent.sh
# (Часть 2: location /<SUB_PATH>/ на origin → proxy на мастер) без реального
# nginx и без SSH.
#
# Фейковые nginx/systemctl в PATH (jq/base64 — реальные), пути сниппета и
# site-config — временные (APPAZ_SUB_PROXY_SNIP / APPAZ_NGINX_SITE). Проверяет:
#   1) dry_run=true → НИ записи сниппета, НИ reload, changed:true;
#   2) live → сниппет записан, include добавлен в site-config, nginx reload;
#   3) повторный live (та же спека) → changed:false, без reload (идемпотентность);
#   4) nginx -t ПРОВАЛ → ОТКАТ (сниппет снят/восстановлен, include убран), ok:false;
#   5) битый sub_path → ok:false, ничего не тронуто;
#   6) remove=true → сниппет удалён, include убран, reload (откат фичи).
# Запуск:  bash deploy/tests/test-set-sub-proxy.sh   (0 = все PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../node-agent.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq для теста"; exit 1; }
command -v base64 >/dev/null 2>&1 || { echo "нужен base64 для теста"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"

# Фейковый nginx: `nginx -t` → rc из FAKE_NGINX_RC (деф. 0). Лог вызовов.
cat > "$BIN/nginx" <<'FAKE'
#!/bin/bash
echo "nginx $*" >> "$FAKE_STATE/nginx.log"
[ "${1:-}" = "-t" ] && exit "${FAKE_NGINX_RC:-0}"
exit 0
FAKE
# Фейковый systemctl: считаем reload nginx.
cat > "$BIN/systemctl" <<'FAKE'
#!/bin/bash
echo "systemctl $*" >> "$FAKE_STATE/systemctl.log"
exit 0
FAKE
chmod +x "$BIN"/*

export PATH="$BIN:$PATH" FAKE_STATE="$STATE"
export SCRIPT_DIR="$HERE/.." AGENT_LOG="$STATE/agent.log" AGENT_LOCK="$STATE/agent.lock"
SNIP="$STATE/siha-sub-proxy.conf"
SITE="$STATE/appaz-site.conf"
export APPAZ_SUB_PROXY_SNIP="$SNIP" APPAZ_NGINX_SITE="$SITE"

# Начальный site-config с `location / {` (куда верб вставит include).
seed_site(){ cat > "$SITE" <<'CONF'
server {
    listen 443 ssl default_server;
    server_name _;
    location = /api/render/stream { proxy_pass http://127.0.0.1:10000; }

    location / {
        root /var/www/appaz;
    }
}
CONF
}

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
reset(){ : > "$STATE/nginx.log"; : > "$STATE/systemctl.log"; rm -f "$SNIP" "$SNIP".bak.* "$SITE".bak.* 2>/dev/null; seed_site; export FAKE_NGINX_RC=0; }
b64(){ printf '%s' "$1" | base64 | tr -d '\n'; }
run(){ bash "$AGENT" set-sub-proxy "$(b64 "$1")" 2>/dev/null; }

SPEC_DRY='{"sub_path":"Ab3xK9m2","master":"sihavpn.site","dry_run":true}'
SPEC_LIVE='{"sub_path":"Ab3xK9m2","master":"sihavpn.site","dry_run":false}'
SPEC_RM='{"remove":true,"dry_run":false}'

echo "== 1) dry_run=true — ничего не пишем, changed:true =="
reset
OUT=$(run "$SPEC_DRY")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
[ ! -f "$SNIP" ] && ok "сниппет НЕ создан" || bad "сниппет создан в dry-run"
! grep -q 'siha-sub-proxy' "$SITE" && ok "include НЕ добавлен" || bad "include добавлен в dry-run"
[ ! -s "$STATE/systemctl.log" ] && ok "reload НЕ вызван" || bad "reload вызван в dry-run"

echo "== 2) live — сниппет + include + reload =="
reset
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
grep -q 'location /Ab3xK9m2/ {' "$SNIP" && ok "сниппет с нашим location" || bad "нет location в сниппете"
grep -q 'proxy_pass https://sihavpn.site;' "$SNIP" && ok "proxy_pass на мастер" || bad "нет proxy_pass"
grep -q "include $SNIP;" "$SITE" && ok "include добавлен в site" || bad "include не добавлен"
grep -q 'reload nginx' "$STATE/systemctl.log" && ok "nginx reload вызван" || bad "reload не вызван"

echo "== 3) повторный live — идемпотентно, changed:false, без reload =="
# не сбрасываем состояние (сниппет+include уже есть от шага 2); чистим только логи
: > "$STATE/systemctl.log"; : > "$STATE/nginx.log"
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = false ] && ok "changed:false" || bad "changed:false ($OUT)"
[ ! -s "$STATE/systemctl.log" ] && ok "reload НЕ вызван повторно" || bad "лишний reload"
# include не задублировался
[ "$(grep -c 'siha-sub-proxy.conf' "$SITE")" = 1 ] && ok "include не задублирован" || bad "include задублирован"

echo "== 4) nginx -t ПРОВАЛ — откат, ok:false =="
reset
export FAKE_NGINX_RC=1
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false" || bad "ok:false ($OUT)"
[ ! -f "$SNIP" ] && ok "сниппет откатан (удалён, бэкапа не было)" || bad "сниппет остался при провале"
! grep -q 'siha-sub-proxy' "$SITE" && ok "include откатан (site восстановлен)" || bad "include остался при провале"
! grep -q 'reload nginx' "$STATE/systemctl.log" && ok "reload НЕ вызван при провале" || bad "reload при провале"
export FAKE_NGINX_RC=0

echo "== 5) битый sub_path — ok:false, ничего не тронуто =="
reset
OUT=$(run '{"sub_path":"bad","master":"sihavpn.site","dry_run":false}')
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false на коротком пути" || bad "принял битый sub_path ($OUT)"
[ ! -f "$SNIP" ] && ok "сниппет не создан" || bad "сниппет создан на битом пути"

echo "== 6) remove=true — снять фичу (откат) =="
reset
run "$SPEC_LIVE" >/dev/null           # сначала поставить
: > "$STATE/systemctl.log"
OUT=$(run "$SPEC_RM")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
[ ! -f "$SNIP" ] && ok "сниппет удалён" || bad "сниппет остался после remove"
! grep -q 'siha-sub-proxy' "$SITE" && ok "include убран" || bad "include остался после remove"
grep -q 'reload nginx' "$STATE/systemctl.log" && ok "nginx reload при remove" || bad "нет reload при remove"
# повторный remove — идемпотентно, changed:false
: > "$STATE/systemctl.log"
OUT=$(run "$SPEC_RM")
[ "$(jq -r .changed <<<"$OUT")" = false ] && ok "повторный remove: changed:false" || bad "повторный remove не идемпотентен ($OUT)"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ PASS" || echo "ЕСТЬ ПРОВАЛЫ"
exit "$FAILED"
