#!/bin/bash
# ============================================================================
# test-set-panel-proxy.sh — offline-тест глагола `set-panel-proxy` node-agent.sh
# (panel-over-443: location /<proxy_path>/ на 443 → локальная панель 3x-ui) без
# реального nginx, без SSH и без БД панели.
#
# Фейковые nginx/systemctl в PATH (jq/base64 — реальные), пути сниппета и
# site-config — временные (APPAZ_PANEL_PROXY_SNIP / APPAZ_NGINX_SITE), порт панели
# задаётся APPAZ_PANEL_PORT (обход БД 3x-ui). Проверяет:
#   1) dry_run=true → НИ записи сниппета, НИ reload, changed:true;
#   2) live → сниппет записан (proxy_pass на 127.0.0.1:<порт>), include добавлен, reload;
#   3) повторный live → changed:false, без reload (идемпотентность);
#   4) nginx -t ПРОВАЛ → ОТКАТ, ok:false;
#   5) битый proxy_path (коротко) → ok:false, ничего не тронуто;
#   6) allow_ip → в сниппете allow <ip>; deny all;
#   7) remove=true → сниппет удалён, include убран, reload (откат фичи).
# Запуск:  bash deploy/tests/test-set-panel-proxy.sh   (0 = все PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../node-agent.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq для теста"; exit 1; }
command -v base64 >/dev/null 2>&1 || { echo "нужен base64 для теста"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"

cat > "$BIN/nginx" <<'FAKE'
#!/bin/bash
echo "nginx $*" >> "$FAKE_STATE/nginx.log"
[ "${1:-}" = "-t" ] && exit "${FAKE_NGINX_RC:-0}"
exit 0
FAKE
cat > "$BIN/systemctl" <<'FAKE'
#!/bin/bash
echo "systemctl $*" >> "$FAKE_STATE/systemctl.log"
exit 0
FAKE
chmod +x "$BIN"/*

export PATH="$BIN:$PATH" FAKE_STATE="$STATE"
export SCRIPT_DIR="$HERE/.." AGENT_LOG="$STATE/agent.log" AGENT_LOCK="$STATE/agent.lock"
SNIP="$STATE/siha-panel-proxy.conf"
SITE="$STATE/appaz-site.conf"
export APPAZ_PANEL_PROXY_SNIP="$SNIP" APPAZ_NGINX_SITE="$SITE"
export APPAZ_PANEL_PORT="2083"     # обход чтения webPort из БД панели

seed_site(){ cat > "$SITE" <<'CONF'
server {
    listen 443 ssl default_server;
    server_name _;
    location = /api/render/stream { proxy_pass http://127.0.0.1:10000; }

    # 3x-ui панель за nginx (как isolate_panel_behind_nginx) — HTTPS, локальный порт 2096.
    location ^~ /abcd/ { proxy_pass https://127.0.0.1:2096/abcd/; }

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
run(){ bash "$AGENT" set-panel-proxy "$(b64 "$1")" 2>/dev/null; }

PP="aB3xK9m2Qw7zLp0r"       # 16 символов — валидный proxy_path
SPEC_DRY="{\"proxy_path\":\"$PP\",\"dry_run\":true}"
SPEC_LIVE="{\"proxy_path\":\"$PP\",\"dry_run\":false}"
SPEC_IP="{\"proxy_path\":\"$PP\",\"allow_ip\":\"203.0.113.9\",\"dry_run\":false}"
SPEC_RM='{"remove":true,"dry_run":false}'

echo "== 1) dry_run=true — ничего не пишем, changed:true =="
reset
OUT=$(run "$SPEC_DRY")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
[ ! -f "$SNIP" ] && ok "сниппет НЕ создан" || bad "сниппет создан в dry-run"
! grep -q 'siha-panel-proxy' "$SITE" && ok "include НЕ добавлен" || bad "include добавлен в dry-run"
[ ! -s "$STATE/systemctl.log" ] && ok "reload НЕ вызван" || bad "reload вызван в dry-run"

echo "== 2) live — сниппет + include + reload, proxy на локальную панель =="
reset
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
grep -q "location /$PP/ {" "$SNIP" && ok "сниппет с нашим location" || bad "нет location в сниппете"
grep -q 'proxy_pass https://127.0.0.1:2083/;' "$SNIP" && ok "proxy_pass на локальную панель" || bad "нет proxy_pass на 127.0.0.1:2083"
grep -q "include $SNIP;" "$SITE" && ok "include добавлен в site" || bad "include не добавлен"
grep -q 'reload nginx' "$STATE/systemctl.log" && ok "nginx reload вызван" || bad "reload не вызван"

echo "== 3) повторный live — идемпотентно, changed:false, без reload =="
: > "$STATE/systemctl.log"; : > "$STATE/nginx.log"
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = false ] && ok "changed:false" || bad "changed:false ($OUT)"
[ ! -s "$STATE/systemctl.log" ] && ok "reload НЕ вызван повторно" || bad "лишний reload"
[ "$(grep -c 'siha-panel-proxy.conf' "$SITE")" = 1 ] && ok "include не задублирован" || bad "include задублирован"

echo "== 4) nginx -t ПРОВАЛ — откат, ok:false =="
reset
export FAKE_NGINX_RC=1
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false" || bad "ok:false ($OUT)"
[ ! -f "$SNIP" ] && ok "сниппет откатан" || bad "сниппет остался при провале"
! grep -q 'siha-panel-proxy' "$SITE" && ok "include откатан" || bad "include остался при провале"
! grep -q 'reload nginx' "$STATE/systemctl.log" && ok "reload НЕ вызван при провале" || bad "reload при провале"
export FAKE_NGINX_RC=0

echo "== 5) битый proxy_path (коротко) — ok:false, ничего не тронуто =="
reset
OUT=$(run '{"proxy_path":"short","dry_run":false}')
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false на коротком пути" || bad "принял битый proxy_path ($OUT)"
[ ! -f "$SNIP" ] && ok "сниппет не создан" || bad "сниппет создан на битом пути"

echo "== 6) allow_ip — в сниппете allow/deny =="
reset
OUT=$(run "$SPEC_IP")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
grep -q 'allow 203.0.113.9;' "$SNIP" && ok "allow <master-ip> в сниппете" || bad "нет allow"
grep -q 'deny all;' "$SNIP" && ok "deny all в сниппете" || bad "нет deny all"

echo "== 8) порт панели из nginx (без APPAZ_PANEL_PORT) — берём https://127.0.0.1:<port>, НЕ http-декой =="
reset
OLD_PP="$APPAZ_PANEL_PORT"; unset APPAZ_PANEL_PORT    # убираем override → детект из nginx
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
grep -q 'proxy_pass https://127.0.0.1:2096/;' "$SNIP" && ok "порт 2096 взят из nginx" || bad "не взял порт из nginx ($(grep proxy_pass "$SNIP" 2>/dev/null))"
! grep -q '127.0.0.1:10000' "$SNIP" && ok "http-декой (10000) проигнорён" || bad "подхватил http-декой"
! grep -q ':2083' "$SNIP" && ok "дефолт 2083 не использован (nginx победил)" || bad "скатился на дефолт 2083"
export APPAZ_PANEL_PORT="$OLD_PP"

echo "== 7) remove=true — снять фичу (откат) =="
reset
run "$SPEC_LIVE" >/dev/null
: > "$STATE/systemctl.log"
OUT=$(run "$SPEC_RM")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
[ ! -f "$SNIP" ] && ok "сниппет удалён" || bad "сниппет остался после remove"
! grep -q 'siha-panel-proxy' "$SITE" && ok "include убран" || bad "include остался после remove"
grep -q 'reload nginx' "$STATE/systemctl.log" && ok "nginx reload при remove" || bad "нет reload при remove"
: > "$STATE/systemctl.log"
OUT=$(run "$SPEC_RM")
[ "$(jq -r .changed <<<"$OUT")" = false ] && ok "повторный remove: changed:false" || bad "повторный remove не идемпотентен ($OUT)"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ PASS" || echo "ЕСТЬ ПРОВАЛЫ"
exit "$FAILED"
