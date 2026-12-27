#!/bin/bash
# test-net-stabilize.sh — offline-тест net-stabilize.sh (без root/сети).
# Фейковые ip/sysctl/systemctl/ufw/fallocate/dd/mkswap/swapon в PATH (логируют argv),
# файловые пути через STAB_*; RAM/swap — через STAB_RAM_MB/STAB_SWAP_MB. Проверяет:
#   1) detect: репорт полей + needs_stabilize;
#   2) apply (шлюз НЕ permanent, swap нет, RAM мала): пин permanent + sysctl v4+v6 (без
#      accept_ra) + pin-скрипт + systemd-юнит + enable + swap + ufw off;
#   3) accept_ra_off=1 → в sysctl есть accept_ra=0;
#   4) идемпотентность: шлюз УЖЕ permanent → НЕ пинит; swap есть → НЕ создаёт;
#   5) PIN_ONLY: только re-pin permanent;
#   6–10) логи: nginx access.log → только 4xx/5xx (map + if=, формат combined/свой), reload,
#      logrotate nginx (если нет), journald-лимит; идемпотентность; откат при nginx -t fail;
#      чужой logrotate уже есть → свой не создаём; nginx нет → пропуск; detect-поля;
#   11) logrotate.timer: inactive → enable --now, masked → unmask+enable, active → не трогаем;
#   12) лог node-agent: свой logrotate создаётся, повтор — без изменений, чужой — не дублируем;
#   13) rsyslog: fail2ban [sshd] на journald (или fail2ban нет) → off + ForwardToSyslog=no;
#       [sshd] на файлах → НЕ трогаем; уже выключен → ок;
#   14) apt: Keep-Downloaded-Packages=false + apt-get clean, повтор — без clean;
#   15) DRY_RUN: план по шагам 9–12, ничего не меняется;
#   16–22) snapd: нет → только apt-pin; чистый (lxd/core20/snapd) → purge + остатки + pin;
#       certbot в snap / контейнер в LXD / apt удалил бы ещё пакет → НЕ трогаем; фоном
#       (SNAPD_PURGE_BG=1) → systemd-run, pin внутри фоновой команды; dry-run; detect.
# Герметично: nginx.conf/logrotate/journald — во временных путях (STAB_*), nginx — фейк.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../net-stabilize.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
TMP="$(mktemp -d)"; BIN="$TMP/bin"; mkdir -p "$BIN"; trap 'rm -rf "$TMP"' EXIT
LOG="$TMP/cmd.log"

GW_PERM="${GW_PERM:-STALE}"   # STALE | PERMANENT (переопределяется per-кейс через env ниже)
cat > "$BIN/ip" <<'EOF'
#!/bin/bash
echo "ip $*" >> "$FAKE_LOG"
case "$*" in
  "-4 route show default") echo "default via 185.92.183.1 dev eth0 proto dhcp src 185.92.183.225 metric 1024" ;;
  "-6 route show default") : ;;
  "-6 neigh show") for i in $(seq 1 120); do echo "fe80::$i dev eth0 lladdr fa:16:3e:00:00:$i STALE"; done ;;
  "neigh show 185.92.183.1 dev eth0") echo "185.92.183.1 dev eth0 lladdr 00:1c:73:3b:41:9d ${FAKE_GW_NUD:-STALE}" ;;
  "neigh replace"*) : ;;
esac
exit 0
EOF
cat > "$BIN/nginx" <<'EOF'
#!/bin/bash
echo "nginx $*" >> "$FAKE_LOG"
[ "${FAKE_NGINX_T:-ok}" = ok ] && exit 0 || exit 1
EOF
for b in sysctl systemctl ufw fallocate dd mkswap swapon; do
  cat > "$BIN/$b" <<EOF
#!/bin/bash
echo "$b \$*" >> "\$FAKE_LOG"
case "$b" in
  ufw) case "\$*" in *"status verbose"*) echo "Logging: ${FAKE_UFW_LOG:-on} (low)";; esac ;;
  fallocate|dd) : ;;  # НЕ создаём реальный файл
esac
exit 0
EOF
done
# systemctl с ответами на is-enabled/is-active (logrotate.timer, rsyslog) — через FAKE_* env
cat > "$BIN/systemctl" <<'EOF'
#!/bin/bash
echo "systemctl $*" >> "$FAKE_LOG"
case "$*" in
  "is-enabled logrotate.timer") echo "${FAKE_LR_EN:-enabled}" ;;
  "is-active logrotate.timer")  echo "${FAKE_LR_AC:-active}" ;;
  "is-enabled rsyslog")         [ -n "${FAKE_RS_EN:-}" ] && echo "$FAKE_RS_EN" ;;
  "is-active rsyslog")          echo "${FAKE_RS_AC:-inactive}" ;;
esac
exit 0
EOF
cat > "$BIN/apt-get" <<'EOF'
#!/bin/bash
echo "apt-get $*" >> "$FAKE_LOG"
case "$*" in "-s purge snapd") printf '%b\n' "${FAKE_APT_SIM:-Purg snapd [2.76]}" ;; esac
exit 0
EOF
cat > "$BIN/dpkg-query" <<'EOF'
#!/bin/bash
echo "dpkg-query $*" >> "$FAKE_LOG"
[ "${FAKE_SNAPD:-absent}" = installed ] && printf 'install ok installed' || printf 'unknown ok not-installed'
exit 0
EOF
cat > "$BIN/systemd-run" <<'EOF'
#!/bin/bash
printf 'systemd-run'; printf ' [%s]' "$@"; echo
{ printf 'systemd-run'; printf ' [%s]' "$@"; echo; } >> "$FAKE_LOG"; exit 0
EOF
chmod +x "$BIN"/*
export PATH="$BIN:$PATH" FAKE_LOG="$LOG"
export STAB_SYSCTL_FILE="$TMP/99-siha-neigh.conf" STAB_SYSTEMD_DIR="$TMP/systemd" \
       STAB_PIN_SCRIPT="$TMP/siha-neigh-pin.sh" STAB_FSTAB="$TMP/fstab" STAB_SWAPFILE="$TMP/swapfile"
# nginx.conf по умолчанию НЕТ (кейсы 1–5 = «nginx не установлен»), кейс 6 его создаёт.
export STAB_NGINX_CONF="$TMP/nginx/nginx.conf" STAB_NGINX_LOG_DIR="$TMP/nginx-log" \
       STAB_LOGROTATE_DIR="$TMP/logrotate.d" STAB_JOURNALD_DIR="$TMP/journald.conf.d"
# fail2ban/apt — во временных путях (по умолчанию НЕТ: fail2ban не стоит, apt-шаг пропускается)
export STAB_NGINX_SITE_FILES="$TMP/nginx/appaz"
export STAB_F2B_DIR="$TMP/fail2ban" STAB_APT_CONF_DIR="$TMP/apt.conf.d" STAB_APT_GET="$BIN/apt-get" \
       STAB_AGENT_LOG="/var/log/appaz-node-agent.log"
# snapd — фейковый dpkg-query (деф. snapd НЕТ), каталоги snap/LXD/apt-pin во временных путях
export STAB_DPKG_QUERY="$BIN/dpkg-query" STAB_SNAPS_DIR="$TMP/snaps" STAB_LXD_DIR="$TMP/lxd" \
       STAB_APT_PREF_DIR="$TMP/preferences.d" STAB_SNAP_LEFTOVERS="$TMP/snapcache $TMP/rootsnap" \
       STAB_SYSTEMD_RUN="$BIN/systemd-run"
mkdir -p "$TMP/systemd" "$TMP/nginx" "$TMP/nginx-log" "$TMP/logrotate.d"; : > "$TMP/fstab"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }

echo "== 1) detect — репорт полей =="
OUT=$(FAKE_GW_NUD=STALE STAB_RAM_MB=1900 STAB_SWAP_MB=0 DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'gw4=185.92.183.1' && ok "gw4" || bad "нет gw4: $OUT"
echo "$OUT" | grep -q 'gw4_mac=00:1c:73:3b:41:9d' && ok "gw4_mac" || bad "нет mac"
echo "$OUT" | grep -q 'gw4_permanent=0' && ok "permanent=0 (STALE)" || bad "permanent не 0"
echo "$OUT" | grep -q 'needs_stabilize=1' && ok "needs_stabilize=1" || bad "needs не 1: $OUT"

echo "== 2) apply (STALE, swap нет, RAM мала) — пин+sysctl+unit+swap+ufw =="
: > "$LOG"; rm -f "$STAB_SYSCTL_FILE" "$STAB_PIN_SCRIPT" "$STAB_SYSTEMD_DIR/siha-neigh-pin.service"
OUT=$(FAKE_GW_NUD=STALE FAKE_UFW_LOG=on STAB_RAM_MB=1900 STAB_SWAP_MB=0 bash "$AGENT" 2>&1); rc=$?
[ "$rc" = 0 ] && ok "rc=0" || bad "rc=$rc"
grep -q 'ip neigh replace 185.92.183.1 lladdr 00:1c:73:3b:41:9d dev eth0 nud permanent' "$LOG" && ok "пин шлюза permanent" || bad "нет пина"
grep -q 'net.ipv4.neigh.default.gc_thresh3 = 4096' "$STAB_SYSCTL_FILE" && ok "sysctl v4 gc_thresh" || bad "нет v4 thresh"
grep -q 'net.ipv6.neigh.default.gc_thresh3 = 4096' "$STAB_SYSCTL_FILE" && ok "sysctl v6 gc_thresh" || bad "нет v6 thresh"
grep -q 'accept_ra' "$STAB_SYSCTL_FILE" && bad "accept_ra НЕ должен быть (деф)" || ok "accept_ra НЕ трогаем (IPv6 жив)"
[ -f "$STAB_PIN_SCRIPT" ] && ok "pin-скрипт создан" || bad "нет pin-скрипта"
[ -f "$STAB_SYSTEMD_DIR/siha-neigh-pin.service" ] && ok "systemd-юнит создан" || bad "нет юнита"
grep -q 'systemctl enable siha-neigh-pin.service' "$LOG" && ok "юнит enable" || bad "не enable"
grep -qE 'mkswap|fallocate|dd ' "$LOG" && ok "swap создаётся" || bad "swap не создаётся"
grep -qF "$STAB_SWAPFILE none swap sw 0 0" "$STAB_FSTAB" && ok "swap в fstab" || bad "нет в fstab"
grep -q 'ufw logging off' "$LOG" && ok "ufw-логи off" || bad "ufw не off"

echo "== 3) accept_ra_off=1 → accept_ra=0 в sysctl =="
: > "$LOG"; rm -f "$STAB_SYSCTL_FILE"
FAKE_GW_NUD=STALE STAB_RAM_MB=1900 STAB_SWAP_MB=0 STABILIZE_ACCEPT_RA_OFF=1 bash "$AGENT" >/dev/null 2>&1
grep -q 'net.ipv6.conf.eth0.accept_ra = 0' "$STAB_SYSCTL_FILE" && ok "accept_ra=0 по запросу" || bad "нет accept_ra=0"

echo "== 4) идемпотентность: шлюз PERMANENT + swap есть → без пина/swap =="
: > "$LOG"
OUT=$(FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048 bash "$AGENT" 2>&1)
grep -q 'ip neigh replace' "$LOG" && bad "пинит хотя уже permanent" || ok "не пинит (уже permanent)"
grep -qE 'mkswap|fallocate' "$LOG" && bad "создаёт swap хотя есть" || ok "swap не трогает (уже есть)"
echo "$OUT" | grep -q 'уже permanent' && ok "сообщение 'уже permanent'" || bad "нет сообщения"

echo "== 5) PIN_ONLY — только re-pin permanent =="
: > "$LOG"
FAKE_GW_NUD=STALE PIN_ONLY=1 bash "$AGENT" >/dev/null 2>&1
grep -q 'ip neigh replace 185.92.183.1 lladdr 00:1c:73:3b:41:9d dev eth0 nud permanent' "$LOG" && ok "re-pin permanent" || bad "нет re-pin"
grep -qE 'sysctl|systemctl|mkswap' "$LOG" && bad "PIN_ONLY трогает лишнее" || ok "PIN_ONLY только пин"

echo "== 6) логи: nginx access.log → только 4xx/5xx + logrotate + journald =="
NGX="$STAB_NGINX_CONF"; LR="$STAB_LOGROTATE_DIR"; JD="$STAB_JOURNALD_DIR/90-siha.conf"
printf 'http {\n\t##\n\taccess_log /var/log/nginx/access.log;\n\terror_log /var/log/nginx/error.log;\n}\n' > "$NGX"
rm -f "$LR"/* "$JD"
OUT=$(FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048 DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'nginx_log_filtered=0' && ok "detect: nginx пишет всё (filtered=0)" || bad "detect filtered: $OUT"
echo "$OUT" | grep -q 'nginx_logrotate=none' && ok "detect: logrotate нет" || bad "detect logrotate"
echo "$OUT" | grep -q 'needs_stabilize=1' && ok "detect: needs=1 из-за логов" || bad "needs не 1"
: > "$LOG"
OUT=$(FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048 bash "$AGENT" 2>&1)
grep -qF 'map $status $appaz_loggable { ~^[45] 1; default 0; }' "$NGX" && ok "map 4xx/5xx" || bad "нет map: $(cat "$NGX")"
grep -qF 'access_log /var/log/nginx/access.log combined if=$appaz_loggable;' "$NGX" && ok "access_log combined if=" || bad "нет if=: $(cat "$NGX")"
grep -qE '^[[:space:]]*access_log /var/log/nginx/access.log;' "$NGX" && bad "старая строка осталась" || ok "старая строка заменена"
grep -q 'error_log /var/log/nginx/error.log;' "$NGX" && ok "error_log не тронут" || bad "error_log пропал"
grep -q 'nginx -t' "$LOG" && ok "nginx -t" || bad "нет nginx -t"
grep -q 'systemctl reload nginx' "$LOG" && ok "reload nginx" || bad "нет reload"
grep -qs 'maxsize 100M' "$LR/appaz-nginx" && ok "logrotate nginx создан (maxsize)" || bad "нет logrotate"
grep -qs 'SystemMaxUse=300M' "$JD" && ok "journald 300M" || bad "нет journald"
grep -q 'systemctl restart systemd-journald' "$LOG" && ok "journald restart" || bad "нет restart journald"

echo "== 7) идемпотентность логов: повтор ничего не меняет =="
: > "$LOG"; cp "$NGX" "$TMP/ngx.before"
OUT=$(FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048 bash "$AGENT" 2>&1)
cmp -s "$NGX" "$TMP/ngx.before" && ok "nginx.conf без изменений" || bad "nginx.conf изменён повторно"
grep -q 'reload nginx' "$LOG" && bad "лишний reload" || ok "без reload"
grep -q 'restart systemd-journald' "$LOG" && bad "лишний restart journald" || ok "journald не трогаем"
echo "$OUT" | grep -q 'уже только 4xx/5xx' && ok "сообщение 'уже только 4xx/5xx'" || bad "нет сообщения"

echo "== 8) nginx -t провалился → откат nginx.conf =="
printf 'http {\n\taccess_log /var/log/nginx/access.log;\n}\n' > "$NGX"; cp "$NGX" "$TMP/ngx.orig"; : > "$LOG"
OUT=$(FAKE_NGINX_T=fail FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048 bash "$AGENT" 2>&1)
cmp -s "$NGX" "$TMP/ngx.orig" && ok "nginx.conf откатан" || bad "не откатан: $(cat "$NGX")"
grep -q 'reload nginx' "$LOG" && bad "reload при провале" || ok "reload не было"
echo "$OUT" | grep -q 'откат nginx.conf' && ok "сообщение об откате" || bad "нет сообщения об откате"

echo "== 9) свой формат лога сохраняется + чужой logrotate уже есть =="
printf 'http {\n    access_log  /var/log/nginx/access.log  main;\n}\n' > "$NGX"
rm -f "$LR"/*; printf '%s/*.log {\n    weekly\n}\n' "$STAB_NGINX_LOG_DIR" > "$LR/nginx"
FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048 bash "$AGENT" >/dev/null 2>&1
grep -qF 'access_log /var/log/nginx/access.log main if=$appaz_loggable;' "$NGX" && ok "формат main сохранён" || bad "формат: $(cat "$NGX")"
[ -f "$LR/appaz-nginx" ] && bad "создал свой logrotate при чужом" || ok "чужой logrotate — свой не создаём"

echo "== 10) nginx не установлен → лог-шаги nginx пропущены =="
rm -f "$NGX" "$LR"/*
OUT=$(FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'nginx не установлен' && ok "пропуск nginx" || bad "нет пропуска"
[ -f "$LR/appaz-nginx" ] && bad "logrotate без nginx" || ok "logrotate без nginx не создан"

BASE=(env FAKE_GW_NUD=PERMANENT STAB_RAM_MB=1900 STAB_SWAP_MB=2048)

echo "== 11) logrotate.timer: inactive → enable --now; masked → unmask; active → не трогаем =="
OUT=$("${BASE[@]}" FAKE_LR_EN=disabled FAKE_LR_AC=inactive DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'logrotate_timer=inactive' && ok "detect: timer inactive" || bad "detect timer: $OUT"
echo "$OUT" | grep -q 'needs_stabilize=1' && ok "detect: needs=1 из-за logrotate" || bad "needs не 1"
: > "$LOG"; OUT=$("${BASE[@]}" FAKE_LR_EN=disabled FAKE_LR_AC=inactive bash "$AGENT" 2>&1)
grep -q 'systemctl enable --now logrotate.timer' "$LOG" && ok "enable --now logrotate.timer" || bad "не включил timer"
echo "$OUT" | grep -q 'logrotate.timer включён' && ok "сообщение о включении" || bad "нет сообщения"
: > "$LOG"; "${BASE[@]}" FAKE_LR_EN=masked bash "$AGENT" >/dev/null 2>&1
grep -q 'systemctl unmask logrotate.timer' "$LOG" && ok "masked → unmask" || bad "нет unmask"
: > "$LOG"; "${BASE[@]}" bash "$AGENT" >/dev/null 2>&1
grep -qE 'enable --now logrotate|unmask logrotate' "$LOG" && bad "трогает активный timer" || ok "активный timer не трогаем"
: > "$LOG"; "${BASE[@]}" FAKE_LR_EN="" bash "$AGENT" >/dev/null 2>&1
grep -q 'enable --now logrotate' "$LOG" && bad "включает несуществующий timer" || ok "нет юнита → пропуск"

echo "== 12) лог node-agent: свой logrotate, повтор без изменений, чужой не дублируем =="
AG="$STAB_LOGROTATE_DIR/appaz-agent"; rm -f "$STAB_LOGROTATE_DIR"/*
"${BASE[@]}" bash "$AGENT" >/dev/null 2>&1
grep -qs '/var/log/appaz-node-agent.log {' "$AG" && grep -qs 'maxsize 10M' "$AG" && ok "appaz-agent создан" || bad "нет appaz-agent"
cp "$AG" "$TMP/ag.before"; OUT=$("${BASE[@]}" bash "$AGENT" 2>&1)
cmp -s "$AG" "$TMP/ag.before" && echo "$OUT" | grep -q 'ротация лога node-agent — ок' && ok "повтор — без изменений" || bad "повтор изменил"
rm -f "$AG"; printf '/var/log/appaz-node-agent.log {\n    daily\n}\n' > "$STAB_LOGROTATE_DIR/custom"
"${BASE[@]}" bash "$AGENT" >/dev/null 2>&1
[ -f "$AG" ] && bad "задублировал чужую ротацию" || ok "чужая ротация — свою не создаём"
rm -f "$STAB_LOGROTATE_DIR"/*

echo "== 13) rsyslog: off при [sshd] на journald / без fail2ban; НЕ трогаем при [sshd] на файлах =="
NS="$STAB_JOURNALD_DIR/91-siha-nosyslog.conf"; rm -rf "$STAB_F2B_DIR" "$NS"
OUT=$("${BASE[@]}" FAKE_RS_AC=active FAKE_RS_EN=enabled DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'rsyslog=on' && ok "detect: rsyslog=on" || bad "detect rsyslog: $OUT"
: > "$LOG"; "${BASE[@]}" FAKE_RS_AC=active FAKE_RS_EN=enabled bash "$AGENT" >/dev/null 2>&1
grep -q 'systemctl disable --now rsyslog.service' "$LOG" && ok "fail2ban нет → rsyslog off" || bad "rsyslog не выключен"
grep -qs 'ForwardToSyslog=no' "$NS" && ok "journald ForwardToSyslog=no" || bad "нет ForwardToSyslog=no"
grep -q 'systemctl restart systemd-journald' "$LOG" && ok "restart journald" || bad "нет restart journald"
mkdir -p "$STAB_F2B_DIR"; rm -f "$NS"
printf '[DEFAULT]\nbantime = 1h\n\n[sshd]\nenabled = true\nlogpath = /var/log/auth.log\n\n[nginx-x]\nbackend = systemd\n' > "$STAB_F2B_DIR/jail.local"
: > "$LOG"; OUT=$("${BASE[@]}" FAKE_RS_AC=active FAKE_RS_EN=enabled bash "$AGENT" 2>&1)
grep -q 'disable --now rsyslog' "$LOG" && bad "выключил rsyslog при [sshd] на файлах" || ok "[sshd] на файлах → rsyslog НЕ трогаем"
echo "$OUT" | grep -q 'rsyslog оставлен' && ok "сообщение 'rsyslog оставлен'" || bad "нет сообщения"
printf '[DEFAULT]\nbantime = 1h\n\n[sshd]\nenabled = true\nlogpath = /var/log/auth.log\nbackend = systemd\n' > "$STAB_F2B_DIR/jail.local"
: > "$LOG"; "${BASE[@]}" FAKE_RS_AC=active FAKE_RS_EN=enabled bash "$AGENT" >/dev/null 2>&1
grep -q 'systemctl disable --now rsyslog.service' "$LOG" && ok "[sshd] backend=systemd → rsyslog off" || bad "не выключил при systemd-бэкенде"
: > "$LOG"; OUT=$("${BASE[@]}" FAKE_RS_AC=inactive FAKE_RS_EN=disabled bash "$AGENT" 2>&1)
grep -q 'disable --now rsyslog' "$LOG" && bad "повторно выключает" || ok "уже выключен → не трогаем"
rm -rf "$STAB_F2B_DIR" "$NS"

echo "== 14) apt: не хранить .deb + разовый clean; повтор без clean =="
mkdir -p "$STAB_APT_CONF_DIR"; AC="$STAB_APT_CONF_DIR/99-siha-no-deb-cache"
OUT=$("${BASE[@]}" DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'apt_deb_cache=keep' && ok "detect: apt_deb_cache=keep" || bad "detect apt: $OUT"
: > "$LOG"; "${BASE[@]}" bash "$AGENT" >/dev/null 2>&1
grep -qsF 'APT::Keep-Downloaded-Packages "false";' "$AC" && ok "apt-conf записан" || bad "нет apt-conf"
grep -q 'apt-get clean' "$LOG" && ok "apt-get clean" || bad "нет apt-get clean"
: > "$LOG"; "${BASE[@]}" bash "$AGENT" >/dev/null 2>&1
grep -q 'apt-get clean' "$LOG" && bad "повторный clean" || ok "повтор — без clean"

echo "== 15) DRY_RUN: план по шагам 9–12, без изменений =="
rm -f "$AC" "$STAB_LOGROTATE_DIR"/*; : > "$LOG"
OUT=$("${BASE[@]}" FAKE_LR_EN=disabled FAKE_LR_AC=inactive FAKE_RS_AC=active FAKE_RS_EN=enabled DRY_RUN=1 bash "$AGENT" 2>&1)
for w in 'logrotate.timer (inactive)' 'appaz-agent' 'rsyslog off' '99-siha-no-deb-cache'; do
  echo "$OUT" | grep -qF "[plan]" && echo "$OUT" | grep -F "[plan]" | grep -qF "$w" && ok "план: $w" || bad "нет плана: $w"
done
grep -qE 'enable --now|disable --now|apt-get clean' "$LOG" && bad "dry-run что-то поменял" || ok "dry-run ничего не меняет"
[ -f "$AC" ] || [ -f "$STAB_LOGROTATE_DIR/appaz-agent" ] && bad "dry-run создал файлы" || ok "dry-run без файлов"

PIN="$STAB_APT_PREF_DIR/siha-no-snapd"
snap_reset(){ rm -rf "$STAB_SNAPS_DIR" "$STAB_LXD_DIR" "$STAB_APT_PREF_DIR" "$TMP/snapcache" "$TMP/rootsnap"
  mkdir -p "$STAB_SNAPS_DIR/partial" "$STAB_APT_PREF_DIR" "$TMP/snapcache" "$TMP/rootsnap"
  : > "$STAB_SNAPS_DIR/core20_2318.snap"; : > "$STAB_SNAPS_DIR/lxd_29351.snap"; : > "$STAB_SNAPS_DIR/snapd_21759.snap"; }

echo "== 16) snapd нет → только apt-pin; повтор — без записи =="
snap_reset; rm -f "$STAB_SNAPS_DIR"/*.snap
OUT=$("${BASE[@]}" bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'snapd нет — ок' && ok "snapd нет — ок" || bad "нет сообщения: $OUT"
grep -qx 'Package: snapd' "$PIN" && grep -qx 'Pin: release a=\*' "$PIN" && grep -qx 'Pin-Priority: -10' "$PIN" \
  && ok "apt-pin записан" || bad "pin: $(cat "$PIN" 2>/dev/null)"
OUT=$("${BASE[@]}" bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'apt-pin:' && bad "pin переписан повторно" || ok "повтор — pin не трогаем"

echo "== 17) snapd чистый (lxd/core20/snapd) → purge + остатки + pin =="
snap_reset; : > "$LOG"
OUT=$("${BASE[@]}" FAKE_SNAPD=installed bash "$AGENT" 2>&1)
grep -q 'apt-get -s purge snapd' "$LOG" && ok "сначала симуляция apt" || bad "нет симуляции"
grep -q '^apt-get -o DPkg::Lock::Timeout=120 -y purge snapd' "$LOG" && ok "purge snapd (ждёт lock)" || bad "нет purge: $(cat "$LOG")"
[ ! -e "$TMP/snapcache" ] && [ ! -e "$TMP/rootsnap" ] && ok "остатки удалены" || bad "остатки на месте"
grep -qx 'Package: snapd' "$PIN" && ok "pin после удаления" || bad "нет pin после удаления"
echo "$OUT" | grep -q 'snapd удалён (snap: core20 lxd snapd' && ok "сообщение со списком snap" || bad "сообщение: $OUT"

echo "== 18) в snap есть certbot → НЕ трогаем =="
snap_reset; : > "$STAB_SNAPS_DIR/certbot_4242.snap"; : > "$LOG"
OUT=$("${BASE[@]}" FAKE_SNAPD=installed bash "$AGENT" 2>&1)
grep -q '^apt-get .*-y purge snapd' "$LOG" && bad "удалил при certbot" || ok "certbot → не трогаем"
echo "$OUT" | grep -q 'snap используется (certbot)' && ok "причина: certbot" || bad "причина: $OUT"
[ -f "$PIN" ] && bad "pin при живом snapd" || ok "pin не пишем (snapd остаётся)"

echo "== 19) в LXD есть контейнер → НЕ трогаем =="
snap_reset; mkdir -p "$STAB_LXD_DIR/containers/web1"; : > "$LOG"
OUT=$("${BASE[@]}" FAKE_SNAPD=installed bash "$AGENT" 2>&1)
grep -q '^apt-get .*-y purge snapd' "$LOG" && bad "удалил при контейнере" || ok "контейнер LXD → не трогаем"
echo "$OUT" | grep -q 'в LXD есть контейнеры' && ok "причина: LXD" || bad "причина: $OUT"

echo "== 20) apt удалил бы ещё ubuntu-server → НЕ трогаем =="
snap_reset; : > "$LOG"
OUT=$("${BASE[@]}" FAKE_SNAPD=installed FAKE_APT_SIM='Purg snapd [2.76]\nRemv ubuntu-server [1.0]' bash "$AGENT" 2>&1)
grep -q '^apt-get .*-y purge snapd' "$LOG" && bad "удалил вместе с ubuntu-server" || ok "лишний пакет → не трогаем"
echo "$OUT" | grep -q 'apt удалил бы ещё ubuntu-server' && ok "причина: ubuntu-server" || bad "причина: $OUT"

echo "== 21) фоном (с мастера) → systemd-run, pin — внутри фоновой команды =="
snap_reset; : > "$LOG"
OUT=$("${BASE[@]}" FAKE_SNAPD=installed SNAPD_PURGE_BG=1 bash "$AGENT" 2>&1)
grep -q 'systemd-run \[--unit=siha-snapd-purge\]' "$LOG" && ok "systemd-run siha-snapd-purge" || bad "нет systemd-run: $(cat "$LOG")"
grep 'systemd-run' "$LOG" | grep -q 'purge snapd' && grep 'systemd-run' "$LOG" | grep -q 'siha-no-snapd' \
  && ok "фоновая команда: purge + pin" || bad "фоновая команда неполная"
grep -q '^apt-get -o DPkg::Lock::Timeout=120 -y purge snapd' "$LOG" && bad "purge синхронно в фоне-режиме" || ok "синхронного purge нет"
[ -f "$PIN" ] && bad "pin до удаления" || ok "pin не пишем до конца удаления"
echo "$OUT" | grep -q 'удаление запущено в фоне' && ok "сообщение про фон" || bad "сообщение: $OUT"
cmd=$(grep 'systemd-run' "$LOG" | sed 's/.*\[-c\] \[//; s/\]$//')
mkdir -p "$TMP/snapcache"; : > "$LOG"; bash -c "$cmd" 2>/dev/null
grep -q '^apt-get .*-y purge snapd' "$LOG" && grep -qx 'Pin-Priority: -10' "$PIN" && ok "фоновая команда исполнима: purge + pin" || bad "фоновая команда не работает: $cmd"

echo "== 22) DRY_RUN и DETECT =="
snap_reset; : > "$LOG"
OUT=$("${BASE[@]}" FAKE_SNAPD=installed DRY_RUN=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q '\[plan\] snapd purge' && ok "план: snapd purge" || bad "нет плана: $OUT"
grep -q '^apt-get .*-y purge snapd' "$LOG" && bad "dry-run удалил" || ok "dry-run не удаляет"
[ -f "$PIN" ] && bad "dry-run записал pin" || ok "dry-run без pin"
OUT=$("${BASE[@]}" FAKE_SNAPD=installed DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'snapd=installed' && echo "$OUT" | grep -q 'needs_stabilize=1' && ok "detect: snapd=installed, needs=1" || bad "detect: $OUT"
snap_reset; rm -rf "$STAB_APT_PREF_DIR"

echo "== 23) шаг 14: X-Forwarded-For не уходит в xray (панель и обход — не трогаем) =="
SITE="$TMP/nginx/appaz"; mkdir -p "$TMP/nginx"
write_site(){ cat > "$SITE" <<'SITEEOF'
server {
    location = /api/render/stream {
        proxy_pass http://127.0.0.1:10000;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    location ^~ /chri-grpc {
        grpc_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        grpc_pass grpc://127.0.0.1:2053;
    }
    location ^~ /secret-panel/ {
        proxy_pass https://127.0.0.1:2083/;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    location ^~ /exit-7 {
        proxy_pass http://unix:/run/xray/from-cdn-7.sock:;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Siha-Secret-Key "1";
    }
    location = /access {
        if ($request_method = POST) { set $m 1; }
        proxy_pass https://api.appaz.xyz/access;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
SITEEOF
}
write_site; : > "$LOG"
OUT=$("${BASE[@]}" bash "$AGENT" 2>&1)
grep -q 'proxy_set_header X-Forwarded-For "";' "$SITE" && ok "ws-канал: XFF пустой" || bad "ws не поправлен: $(cat "$SITE")"
grep -q 'grpc_set_header X-Forwarded-For "";' "$SITE" && ok "grpc-канал: XFF пустой" || bad "grpc не поправлен"
awk '/secret-panel/,/^    }/' "$SITE" | grep -q 'X-Forwarded-For \$proxy_add_x_forwarded_for;' \
  && ok "панель НЕ тронута (fail2ban видит реальный IP)" || bad "панель тронули!"
awk '/exit-7/,/^    }/' "$SITE" | grep -q 'X-Forwarded-For \$proxy_add_x_forwarded_for;' \
  && ok "обход (X-Siha-Secret-Key) НЕ тронут — там XFF доверен" || bad "обход тронули!"
awk '/= \/access/,/^    }/' "$SITE" | grep -q 'X-Forwarded-For \$proxy_add_x_forwarded_for;' \
  && ok "внешний upstream не тронут" || bad "заглушку тронули"
echo "$OUT" | grep -q 'X-Forwarded-For больше не уходит в xray' && ok "сообщение о правке" || bad "нет сообщения: $OUT"
grep -q 'nginx -t' "$LOG" && ok "nginx -t вызван" || bad "нет nginx -t"

echo "== 24) идемпотентность + detect + dry-run + откат =="
OUT=$("${BASE[@]}" bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'в xray-локейшны не уходит — ок' && ok "повтор: no-op" || bad "повтор не идемпотентен: $OUT"
OUT=$("${BASE[@]}" DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'nginx_xff_xray=0' && ok "detect: 0 после правки" || bad "detect: $OUT"
write_site
OUT=$("${BASE[@]}" DETECT=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q 'nginx_xff_xray=2' && ok "detect: 2 до правки" || bad "detect до: $OUT"
echo "$OUT" | grep -q 'needs_stabilize=1' && ok "detect: needs=1" || bad "needs: $OUT"
OUT=$("${BASE[@]}" DRY_RUN=1 bash "$AGENT" 2>&1)
echo "$OUT" | grep -q '\[plan\] nginx: убрать X-Forwarded-For' && ok "dry-run: план" || bad "нет плана: $OUT"
grep -q 'X-Forwarded-For "";' "$SITE" && bad "dry-run поправил файл" || ok "dry-run файл не трогает"
OUT=$("${BASE[@]}" FAKE_NGINX_T=bad bash "$AGENT" 2>&1)
grep -q 'X-Forwarded-For \$proxy_add_x_forwarded_for;' "$SITE" && ok "nginx -t упал → откат" || bad "нет отката"
echo "$OUT" | grep -q 'откат' && ok "сообщение об откате" || bad "нет сообщения об откате: $OUT"
OUT=$("${BASE[@]}" NGINX_XFF_XRAY_OFF=0 bash "$AGENT" 2>&1)
grep -q 'X-Forwarded-For \$proxy_add_x_forwarded_for;' "$SITE" && ok "NGINX_XFF_XRAY_OFF=0 → выключается" || bad "флаг не выключает"
rm -f "$SITE"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ PASS" || echo "ЕСТЬ ПРОВАЛЫ"
exit "$FAILED"
