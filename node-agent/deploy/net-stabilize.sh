#!/bin/bash
# net-stabilize.sh — стабилизация сети ноды против «шумных соседей» хостера.
#
# Проблема (HostVDS и подобные): общий L2-сегмент заливает neigh-таблицу чужими
# `fe80::` ND-анонсами (сотни STALE) → при переполнении GC вытесняет запись ШЛЮЗА →
# нода теряет default route → IPIP-туннель рвётся, TCP/UDP-сессии сбрасываются
# (у клиентов — обрывы раз в час). Лечение (идемпотентно, авто-детект, без хардкода):
#   1) ПИН MAC IPv4-шлюза `nud permanent` — его НИКОГДА не вытеснит GC;
#   2) поднять лимиты neigh-таблицы ОБЕИХ семей (v4 И v6: gc_thresh/stale/reachable) —
#      запас под флуд; активный шлюз держится REACHABLE и не вытесняется;
#   3) ПЕРСИСТ после ребута — systemd-oneshot `imperia-neigh-pin.service` (re-pin на boot);
#   4) swap если нет и RAM мала (анти-OOM на мелких нодах);
#   5) ufw-логи off (мусор в journal от флуда);
#   6) nginx access.log — ТОЛЬКО 4xx/5xx (их читает fail2ban). Успешные запросы VPN-каналов
#      (xHTTP packet-up — тысячи в минуту) не пишем: иначе лог забивает диск (боевой Riga
#      ноя-2026: access.log 13 ГБ, диск 100% → упал PostgreSQL панели → 401/502). nginx -t + откат;
#   7) logrotate для /var/log/nginx, если своего нет (daily, maxsize 100M, rotate 5);
#   8) лимит journald (SystemMaxUse, деф. 300M);
#   9) logrotate.timer ВКЛЮЧЁН: на образах HostVDS он выключен → не ротируется НИЧЕГО (nginx,
#      syslog, btmp, fail2ban растут до заполнения диска; аудит ноя-2026: access.log 8–17 ГБ);
#  10) ротация лога node-agent (/var/log/imperia-node-agent.log — ротации не было);
#  11) rsyslog off — дубль journald (syslog/kern.log/auth.log = копия журнала; на USA 1 ГБ syslog).
#      Только если fail2ban нет ИЛИ его [sshd] читает journald (backend=systemd), + ForwardToSyslog=no;
#  12) apt не хранит скачанные .deb (APT::Keep-Downloaded-Packages=false) + разовый apt-get clean;
#  13) snapd purge (на образах VDSina/Ubuntu-cloud стоит с LXD «про запас», ~0.4 ГБ, автообновления).
#      ТОЛЬКО если в snap лишь lxd/core*/snapd, в LXD нет контейнеров/VM и apt удаляет лишь snapd
#      (+lxd-installer/lxd-agent-loader); + apt-pin, чтобы не вернулся зависимостью. С кнопки мастера
#      (SNAPD_PURGE_BG=1 от node-agent) — фоном через systemd-run: обрыв SSH по таймауту мастера
#      не должен убить dpkg посреди удаления.
# ⚠️ IPv6-ДРУЖЕСТВЕННО: по умолчанию НЕ трогаем accept_ra (IPv6 остаётся рабочим).
#    `STABILIZE_ACCEPT_RA_OFF=1` — опционально заглушить IPv6 RA на ноде без IPv6.
#
# Режимы:  DETECT=1 — только репорт (key=value), ничего не меняет.
#          DRY_RUN=1 — печатает план ([plan] …), ничего не меняет.
#          PIN_ONLY=1 — только re-pin MAC шлюза (для systemd-oneshot на boot).
#          иначе — apply (идемпотентно).
# Env-оверрайды: SWAP_MB(2048) SWAP_RAM_MAX_MB(4096) SWAP_ENABLE(1)
#                UFW_LOG_OFF(1) NEIGH_PIN(1) STABILIZE_ACCEPT_RA_OFF(0)
#                NGINX_LOG_ERRORS_ONLY(1) JOURNAL_MAX(300M; пусто — не трогать)
#                LOGROTATE_TIMER_ON(1) RSYSLOG_OFF(1) APT_NO_CACHE(1) SNAPD_PURGE(1) SNAPD_PURGE_BG(0)
#                GC_THRESH1/2/3(1024/2048/4096) GC_STALE(240) BASE_REACHABLE_MS(120000)
# Тест-оверрайды (offline): STAB_SYSCTL_FILE STAB_SYSTEMD_DIR STAB_PIN_SCRIPT
#                STAB_FSTAB STAB_SWAPFILE STAB_SYSCTL_BIN STAB_SYSTEMCTL
#                STAB_NGINX_CONF STAB_NGINX_BIN STAB_NGINX_LOG_DIR STAB_LOGROTATE_DIR
#                STAB_JOURNALD_DIR STAB_F2B_DIR STAB_APT_CONF_DIR STAB_APT_GET STAB_AGENT_LOG
#                STAB_DPKG_QUERY STAB_SNAPS_DIR STAB_LXD_DIR STAB_APT_PREF_DIR STAB_SNAP_LEFTOVERS
#                STAB_SYSTEMD_RUN
set -uo pipefail

DETECT="${DETECT:-0}"; DRY_RUN="${DRY_RUN:-0}"; PIN_ONLY="${PIN_ONLY:-0}"
SWAP_MB="${SWAP_MB:-2048}"; SWAP_RAM_MAX_MB="${SWAP_RAM_MAX_MB:-4096}"; SWAP_ENABLE="${SWAP_ENABLE:-1}"
UFW_LOG_OFF="${UFW_LOG_OFF:-1}"; NEIGH_PIN="${NEIGH_PIN:-1}"
ACCEPT_RA_OFF="${STABILIZE_ACCEPT_RA_OFF:-0}"
GC_THRESH1="${GC_THRESH1:-1024}"; GC_THRESH2="${GC_THRESH2:-2048}"; GC_THRESH3="${GC_THRESH3:-4096}"
GC_STALE="${GC_STALE:-240}"; BASE_REACHABLE_MS="${BASE_REACHABLE_MS:-120000}"
NGINX_LOG_ERRORS_ONLY="${NGINX_LOG_ERRORS_ONLY:-1}"; JOURNAL_MAX="${JOURNAL_MAX-300M}"
LOGROTATE_TIMER_ON="${LOGROTATE_TIMER_ON:-1}"; RSYSLOG_OFF="${RSYSLOG_OFF:-1}"; APT_NO_CACHE="${APT_NO_CACHE:-1}"
SNAPD_PURGE="${SNAPD_PURGE:-1}"; SNAPD_PURGE_BG="${SNAPD_PURGE_BG:-0}"
NGINX_XFF_XRAY_OFF="${NGINX_XFF_XRAY_OFF:-1}"

SYSCTL_FILE="${STAB_SYSCTL_FILE:-/etc/sysctl.d/99-imperia-neigh.conf}"
SYSTEMD_DIR="${STAB_SYSTEMD_DIR:-/etc/systemd/system}"
PIN_SCRIPT="${STAB_PIN_SCRIPT:-/usr/local/sbin/imperia-neigh-pin.sh}"
FSTAB="${STAB_FSTAB:-/etc/fstab}"
SWAPFILE="${STAB_SWAPFILE:-/swapfile}"
SYSCTL_BIN="${STAB_SYSCTL_BIN:-sysctl}"
SYSTEMCTL="${STAB_SYSTEMCTL:-systemctl}"
NGINX_CONF="${STAB_NGINX_CONF:-/etc/nginx/nginx.conf}"
NGINX_BIN="${STAB_NGINX_BIN:-nginx}"
NGINX_LOG_DIR="${STAB_NGINX_LOG_DIR:-/var/log/nginx}"
# Файлы с location-блоками каналов (шаг 14). Пробелами; несуществующие пропускаются.
NGINX_SITE_FILES="${STAB_NGINX_SITE_FILES:-/etc/nginx/sites-available/imperia /etc/nginx/conf.d/00-imperia-bridge.conf /etc/nginx/snippets/imperia-bridge-locations.conf}"
LOGROTATE_DIR="${STAB_LOGROTATE_DIR:-/etc/logrotate.d}"
JOURNALD_DIR="${STAB_JOURNALD_DIR:-/etc/systemd/journald.conf.d}"
F2B_DIR="${STAB_F2B_DIR:-/etc/fail2ban}"
APT_CONF_DIR="${STAB_APT_CONF_DIR:-/etc/apt/apt.conf.d}"
APT_GET="${STAB_APT_GET:-apt-get}"
AGENT_LOG_PATH="${STAB_AGENT_LOG:-/var/log/imperia-node-agent.log}"
APT_WANT='APT::Keep-Downloaded-Packages "false";'
DPKG_QUERY="${STAB_DPKG_QUERY:-dpkg-query}"
SNAPS_DIR="${STAB_SNAPS_DIR:-/var/lib/snapd/snaps}"
LXD_DIR="${STAB_LXD_DIR:-/var/snap/lxd/common/lxd}"
APT_PREF_DIR="${STAB_APT_PREF_DIR:-/etc/apt/preferences.d}"
SNAP_LEFTOVERS="${STAB_SNAP_LEFTOVERS:-/var/cache/snapd /root/snap}"
SYSTEMD_RUN="${STAB_SYSTEMD_RUN:-systemd-run}"
SNAPD_PIN_LINES=("Explanation: VPN Imperia net-stabilize: snapd is not needed on VPN nodes; delete this file to allow snap again"
                 "Package: snapd" "Pin: release a=*" "Pin-Priority: -10")
SNAPD_PIN="$(printf '%s\n' "${SNAPD_PIN_LINES[@]}")"
# строка access_log основного лога (с опц. форматом) — её и правит шаг 6
NGX_ACCESS_RE='^[[:space:]]*access_log[[:space:]]+/var/log/nginx/access\.log([[:space:]]+[A-Za-z_]+)?[[:space:]]*;'

# ── шаг 14: X-Forwarded-For в xray-локейшны ─────────────────────────────────
# xray ИГНОРИРУЕТ XFF, пока в инбаунде не задан `sockopt.trustedXForwardedFor`
# (Xray-docs, transports/sockopt), и на КАЖДЫЙ запрос пишет WARNING «received
# X-Forwarded-For … ignoring it and using the real remote address». У xhttp это
# тысячи строк в минуту на клиента → journal/диск. Раз заголовок всё равно
# игнорируется, не шлём его в xray вовсе: `proxy_set_header X-Forwarded-For ""`
# (пустое значение = nginx не передаёт заголовок, в т.ч. присланный клиентом).
# НЕ трогаем: (а) блоки с `X-Imperia-Secret-Key` — там XFF ДОВЕРЕН by design
# (обход, `trustedXForwardedFor:["X-Imperia-Secret-Key"]`); (б) панель
# (`proxy_pass https://127.0.0.1:…`) — её XFF читает fail2ban (бан перебора
# логина); (в) внешние upstream'ы (заглушка/sub-proxy).
_xff_awk(){ cat <<'AWK'
function emit(   i, strip, ind, pfx) {
  strip = (blob !~ /X-Imperia-Secret-Key/) && \
          (blob ~ /proxy_pass[ \t]+http:\/\/127\.0\.0\.1:/ || \
           blob ~ /proxy_pass[ \t]+http:\/\/unix:/ || \
           blob ~ /grpc_pass[ \t]+grpc:\/\//)
  for (i = 1; i <= n; i++) {
    if (strip && buf[i] ~ /^[ \t]*(proxy|grpc)_set_header[ \t]+X-Forwarded-For[ \t]/ &&
        buf[i] !~ /X-Forwarded-For[ \t]+""[ \t]*;/) {
      match(buf[i], /^[ \t]*/); ind = substr(buf[i], 1, RLENGTH)
      pfx = (buf[i] ~ /grpc_set_header/) ? "grpc" : "proxy"
      print ind pfx "_set_header X-Forwarded-For \042\042;"
      hits++
      continue
    }
    print buf[i]
  }
  n = 0; blob = ""
}
{
  line = $0
  if (inloc == 0) {
    if (line ~ /^[ \t]*location[^#]*\{/) {
      inloc = 1; depth = gsub(/\{/, "{", line) - gsub(/\}/, "}", line)
      n = 1; buf[1] = $0; blob = $0
      if (depth <= 0) { emit(); inloc = 0 }
      next
    }
    print; next
  }
  depth += gsub(/\{/, "{", line) - gsub(/\}/, "}", line)
  buf[++n] = $0; blob = blob "\n" $0
  if (depth <= 0) { emit(); inloc = 0 }
}
END { if (inloc) for (i = 1; i <= n; i++) print buf[i]
      if (hits > 0) print "imperia_xff_hits=" hits > "/dev/stderr" }
AWK
}
detect_xff_hits(){ [ -f "$1" ] || { echo 0; return; }
    awk -f <(_xff_awk) "$1" 2>&1 >/dev/null | awk -F= '/imperia_xff_hits=/{print $2; found=1}
                                                       END{if(!found) print 0}'; }

say(){ printf '%s\n' "[stabilize] $*"; }
plan(){ printf '%s\n' "[plan] $*"; }
run(){ if [ "$DRY_RUN" = 1 ]; then plan "$*"; else eval "$*"; fi; }

# ── детект сети ──────────────────────────────────────────────────────────────
detect_dev(){ ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}'; }
detect_gw4(){ ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="via"){print $(i+1); exit}}'; }
detect_gw4_mac(){ # $1=gw $2=dev
  ip neigh show "$1" dev "$2" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="lladdr"){print $(i+1); exit}}'; }
detect_gw4_perm(){ # $1=gw $2=dev → 1 если PERMANENT
  ip neigh show "$1" dev "$2" 2>/dev/null | grep -qiw PERMANENT && echo 1 || echo 0; }
detect_gw6(){ ip -6 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="via"){print $(i+1); exit}}'; }
detect_nd6_count(){ ip -6 neigh show 2>/dev/null | wc -l | tr -d ' '; }
detect_ram_mb(){ awk '/MemTotal/{printf "%d", $2/1024; exit}' /proc/meminfo 2>/dev/null; }
detect_swap_mb(){ awk '/SwapTotal/{printf "%d", $2/1024; exit}' /proc/meminfo 2>/dev/null; }
detect_ufw(){ command -v ufw >/dev/null 2>&1 && echo 1 || echo 0; }
detect_ufw_logging(){ command -v ufw >/dev/null 2>&1 \
    && (ufw status verbose 2>/dev/null | awk '/Logging:/{print $2; exit}') || echo na; }
# 1 — nginx уже пишет только 4xx/5xx; 0 — пишет всё; na — nginx не установлен
detect_nginx_filtered(){ [ -f "$NGINX_CONF" ] || { echo na; return; }
    grep -q 'imperia_loggable' "$NGINX_CONF" && echo 1 || echo 0; }
detect_nginx_access_mb(){ local f="$NGINX_LOG_DIR/access.log"
    [ -f "$f" ] && du -m "$f" 2>/dev/null | awk '{print $1; exit}' || echo 0; }
detect_nginx_logrotate(){ grep -lsF "$NGINX_LOG_DIR" "$LOGROTATE_DIR"/* 2>/dev/null | head -n1; }
detect_disk_use_pct(){ df -P / 2>/dev/null | awk 'NR==2{gsub("%","",$5); print $5; exit}'; }
# logrotate.timer: active (enabled+active) | inactive | masked | na (юнита нет)
detect_logrotate_timer(){ local en ac
    en="$("$SYSTEMCTL" is-enabled logrotate.timer 2>/dev/null)"
    case "$en" in ""|not-found) echo na; return;; masked*) echo masked; return;; esac
    ac="$("$SYSTEMCTL" is-active logrotate.timer 2>/dev/null)"
    if [ "$ac" = active ] && [ "$en" = enabled ]; then echo active; else echo inactive; fi; }
# rsyslog: on (active ИЛИ enabled) | off
detect_rsyslog(){ { [ "$("$SYSTEMCTL" is-active rsyslog 2>/dev/null)" = active ] \
    || [ "$("$SYSTEMCTL" is-enabled rsyslog 2>/dev/null)" = enabled ]; } && echo on || echo off; }
# 0 (можно выключать rsyslog) — fail2ban нет ИЛИ его [sshd] на journald (backend = systemd)
f2b_sshd_on_journal(){ [ -d "$F2B_DIR" ] || return 0
    awk '/^\[sshd\]/{s=1;next} /^\[/{s=0} s && /^[[:space:]]*backend[[:space:]]*=[[:space:]]*systemd/{f=1} END{exit !f}' \
        "$F2B_DIR/jail.local" 2>/dev/null; }
detect_snapd(){ "$DPKG_QUERY" -W -f='${Status}' snapd 2>/dev/null | grep -q 'install ok installed' \
    && echo installed || echo absent; }
# имена установленных snap'ов (по файлам — работает и когда snapd не запущен)
snap_names(){ ls "$SNAPS_DIR"/*.snap 2>/dev/null | sed 's#.*/##; s/_[^_]*\.snap$//' | sort -u | tr '\n' ' '; }
detect_apt_cache(){ [ -d "$APT_CONF_DIR" ] || { echo na; return; }
    [ "$(cat "$APT_CONF_DIR/99-imperia-no-deb-cache" 2>/dev/null)" = "$APT_WANT" ] && echo off || echo keep; }

DEV="$(detect_dev)"; DEV="${DEV:-eth0}"
GW4="$(detect_gw4)"; GW4_MAC="$(detect_gw4_mac "$GW4" "$DEV")"
GW4_PERM="$(detect_gw4_perm "$GW4" "$DEV")"
GW6="$(detect_gw6)"; ND6="$(detect_nd6_count)"
RAM_MB="${STAB_RAM_MB:-$(detect_ram_mb)}"; SWAP_CUR_MB="${STAB_SWAP_MB:-$(detect_swap_mb)}"
UFW="$(detect_ufw)"; UFW_LOG="$(detect_ufw_logging)"
NGX_FILT="$(detect_nginx_filtered)"
PIN_UNIT=0; [ -f "$SYSTEMD_DIR/imperia-neigh-pin.service" ] && PIN_UNIT=1
SYSCTL_DONE=0; [ -f "$SYSCTL_FILE" ] && SYSCTL_DONE=1

# ── PIN_ONLY (boot-oneshot) ──────────────────────────────────────────────────
if [ "$PIN_ONLY" = 1 ]; then
    if [ -n "$GW4" ] && [ -n "$GW4_MAC" ]; then
        ip neigh replace "$GW4" lladdr "$GW4_MAC" dev "$DEV" nud permanent 2>/dev/null \
            && say "re-pin шлюза $GW4 ($GW4_MAC) permanent" || say "re-pin не удался ($GW4)"
    else
        say "re-pin пропущен — шлюз/MAC не определились (gw=$GW4 mac=$GW4_MAC)"
    fi
    exit 0
fi

# ── DETECT (репорт, ничего не меняем) ────────────────────────────────────────
if [ "$DETECT" = 1 ]; then
    # «нужна ли стабилизация»: шлюз не permanent, ИЛИ флуд ND6 велик, ИЛИ нет swap при малой RAM.
    need=0
    [ "$GW4_PERM" = 0 ] && need=1
    [ "${ND6:-0}" -ge 64 ] 2>/dev/null && need=1
    [ "$PIN_UNIT" = 0 ] && need=1
    [ "${SWAP_CUR_MB:-0}" -eq 0 ] 2>/dev/null && [ "${RAM_MB:-0}" -le "$SWAP_RAM_MAX_MB" ] 2>/dev/null && need=1
    [ "$NGINX_LOG_ERRORS_ONLY" = 1 ] && [ "$NGX_FILT" = 0 ] && need=1
    NGX_LR="$(detect_nginx_logrotate)"
    LRT="$(detect_logrotate_timer)"
    [ "$LOGROTATE_TIMER_ON" = 1 ] && { [ "$LRT" = inactive ] || [ "$LRT" = masked ]; } && need=1
    SNAPD_ST="$(detect_snapd)"; [ "$SNAPD_PURGE" = 1 ] && [ "$SNAPD_ST" = installed ] && need=1
    XFF_HITS=0
    for f in $NGINX_SITE_FILES; do
        [ -f "$f" ] || continue
        XFF_HITS=$(( XFF_HITS + $(detect_xff_hits "$f") ))
    done
    [ "$NGINX_XFF_XRAY_OFF" = 1 ] && [ "$XFF_HITS" -gt 0 ] && need=1
    cat <<EOF
dev=$DEV
gw4=$GW4
gw4_mac=$GW4_MAC
gw4_permanent=$GW4_PERM
gw6=$GW6
nd6_count=$ND6
ram_mb=$RAM_MB
swap_mb=$SWAP_CUR_MB
ufw=$UFW
ufw_logging=$UFW_LOG
pin_unit=$PIN_UNIT
sysctl_applied=$SYSCTL_DONE
nginx_log_filtered=$NGX_FILT
nginx_access_mb=$(detect_nginx_access_mb)
nginx_logrotate=${NGX_LR:-none}
disk_use_pct=$(detect_disk_use_pct)
logrotate_timer=$LRT
rsyslog=$(detect_rsyslog)
apt_deb_cache=$(detect_apt_cache)
snapd=$SNAPD_ST
nginx_xff_xray=$XFF_HITS
needs_stabilize=$need
EOF
    exit 0
fi

# ── APPLY ────────────────────────────────────────────────────────────────────
changed=0

# 1) ПИН MAC шлюза permanent (сейчас).
if [ "$NEIGH_PIN" = 1 ]; then
    if [ -n "$GW4" ] && [ -n "$GW4_MAC" ]; then
        if [ "$GW4_PERM" = 1 ]; then say "шлюз $GW4 уже permanent — ок"
        else run "ip neigh replace $GW4 lladdr $GW4_MAC dev $DEV nud permanent"; changed=1; say "шлюз $GW4 ($GW4_MAC) → permanent"; fi
    else say "шлюз/MAC не определились (gw=$GW4 mac=$GW4_MAC) — пин пропущен"; fi
fi

# 2) sysctl-дропин (обе семьи v4+v6; accept_ra НЕ трогаем, если не просили).
build_sysctl(){
    cat <<EOF
# AUTO-GENERATED VPN Imperia net-stabilize (neigh anti-flood). Правит node-agent.
net.ipv4.neigh.$DEV.gc_stale_time = $GC_STALE
net.ipv4.neigh.$DEV.base_reachable_time_ms = $BASE_REACHABLE_MS
net.ipv4.neigh.default.gc_thresh1 = $GC_THRESH1
net.ipv4.neigh.default.gc_thresh2 = $GC_THRESH2
net.ipv4.neigh.default.gc_thresh3 = $GC_THRESH3
net.ipv6.neigh.$DEV.gc_stale_time = $GC_STALE
net.ipv6.neigh.$DEV.base_reachable_time_ms = $BASE_REACHABLE_MS
net.ipv6.neigh.default.gc_thresh1 = $GC_THRESH1
net.ipv6.neigh.default.gc_thresh2 = $GC_THRESH2
net.ipv6.neigh.default.gc_thresh3 = $GC_THRESH3
EOF
    [ "$ACCEPT_RA_OFF" = 1 ] && printf 'net.ipv6.conf.%s.accept_ra = 0\n' "$DEV"
}
new_sysctl="$(build_sysctl)"
if [ -f "$SYSCTL_FILE" ] && [ "$(cat "$SYSCTL_FILE" 2>/dev/null)" = "$new_sysctl" ]; then
    say "sysctl $SYSCTL_FILE уже актуален — ок"
else
    if [ "$DRY_RUN" = 1 ]; then plan "write $SYSCTL_FILE (neigh v4+v6 лимиты$([ "$ACCEPT_RA_OFF" = 1 ] && echo ' + accept_ra=0'))"
    else printf '%s\n' "$new_sysctl" > "$SYSCTL_FILE"; "$SYSCTL_BIN" -p "$SYSCTL_FILE" >/dev/null 2>&1 || true; fi
    changed=1; say "sysctl neigh-лимиты применены (v4+v6$([ "$ACCEPT_RA_OFF" = 1 ] && echo ', accept_ra=0'))"
fi

# 3) Персист: мелкий pin-скрипт + systemd-oneshot (re-pin шлюза на boot).
build_pin_script(){
    cat <<'EOF'
#!/bin/bash
# AUTO-GENERATED VPN Imperia: re-pin MAC IPv4-шлюза permanent после ребута (neigh anti-flood).
set -u
dev=$(ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')
gw=$(ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="via"){print $(i+1); exit}}')
[ -n "$dev" ] && [ -n "$gw" ] || exit 0
for i in 1 2 3 4 5; do
    mac=$(ip neigh show "$gw" dev "$dev" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="lladdr"){print $(i+1); exit}}')
    [ -n "$mac" ] && { ip neigh replace "$gw" lladdr "$mac" dev "$dev" nud permanent; exit 0; }
    sleep 3
done
exit 0
EOF
}
build_pin_unit(){
    cat <<EOF
# AUTO-GENERATED VPN Imperia net-stabilize: re-pin шлюза permanent на boot.
[Unit]
Description=VPN Imperia pin default gateway MAC (neigh anti-flood)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=$PIN_SCRIPT
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
}
if [ "$DRY_RUN" = 1 ]; then
    plan "write $PIN_SCRIPT + $SYSTEMD_DIR/imperia-neigh-pin.service + enable (re-pin на boot)"
else
    mkdir -p "$(dirname "$PIN_SCRIPT")" "$SYSTEMD_DIR"
    build_pin_script > "$PIN_SCRIPT"; chmod 755 "$PIN_SCRIPT"
    build_pin_unit > "$SYSTEMD_DIR/imperia-neigh-pin.service"
    "$SYSTEMCTL" daemon-reload >/dev/null 2>&1 || true
    "$SYSTEMCTL" enable imperia-neigh-pin.service >/dev/null 2>&1 || true
fi
[ "$PIN_UNIT" = 1 ] || changed=1
say "персист boot: imperia-neigh-pin.service (re-pin шлюза)"

# 4) Swap если нет и RAM мала.
if [ "$SWAP_ENABLE" = 1 ]; then
    if [ "${SWAP_CUR_MB:-0}" -gt 0 ] 2>/dev/null; then say "swap уже есть (${SWAP_CUR_MB}MB) — ок"
    elif [ "${RAM_MB:-0}" -gt "$SWAP_RAM_MAX_MB" ] 2>/dev/null; then say "RAM ${RAM_MB}MB > ${SWAP_RAM_MAX_MB}MB — swap не нужен"
    else
        if [ "$DRY_RUN" = 1 ]; then plan "создать swap $SWAPFILE ${SWAP_MB}MB + fstab"
        else
            if fallocate -l "${SWAP_MB}M" "$SWAPFILE" 2>/dev/null \
               || dd if=/dev/zero of="$SWAPFILE" bs=1M count="$SWAP_MB" status=none 2>/dev/null; then
                chmod 600 "$SWAPFILE"; mkswap "$SWAPFILE" >/dev/null 2>&1; swapon "$SWAPFILE" 2>/dev/null || true
                grep -qF "$SWAPFILE" "$FSTAB" 2>/dev/null || printf '%s none swap sw 0 0\n' "$SWAPFILE" >> "$FSTAB"
            fi
        fi
        changed=1; say "swap ${SWAP_MB}MB создан ($SWAPFILE) + в fstab"
    fi
fi

# 5) ufw-логи off.
if [ "$UFW_LOG_OFF" = 1 ] && [ "$UFW" = 1 ]; then
    if [ "$UFW_LOG" = "off" ]; then say "ufw-логи уже off — ок"
    else run "ufw logging off >/dev/null 2>&1 || true"; changed=1; say "ufw-логи → off"; fi
fi

# 6) nginx access.log — ТОЛЬКО 4xx/5xx (fail2ban матчит только их); успешные запросы
#    VPN-каналов не пишем. Правим строку access_log основного лога в nginx.conf:
#    map $status → $imperia_loggable + access_log … if=$imperia_loggable. nginx -t + откат.
if [ "$NGINX_LOG_ERRORS_ONLY" = 1 ]; then
    if [ "$NGX_FILT" = na ]; then say "nginx не установлен — лог-фильтр пропущен"
    elif [ "$NGX_FILT" = 1 ]; then say "nginx access.log уже только 4xx/5xx — ок"
    else
        ngx_line="$(grep -nE "$NGX_ACCESS_RE" "$NGINX_CONF" | head -n1)"
        if [ -z "$ngx_line" ]; then
            say "nginx: не нашёл строку 'access_log /var/log/nginx/access.log' — фильтр пропущен (поправь вручную)"
        elif [ "$DRY_RUN" = 1 ]; then
            plan "nginx: access.log → только 4xx/5xx (map \$imperia_loggable) + nginx -t + reload"
        else
            ngx_num="${ngx_line%%:*}"; ngx_txt="${ngx_line#*:}"
            ngx_ind="$(printf '%s' "$ngx_txt" | sed -E 's/^([[:space:]]*).*/\1/')"
            ngx_fmt="$(printf '%s' "$ngx_txt" | sed -E 's/^[[:space:]]*access_log[[:space:]]+[^[:space:];]+[[:space:]]*([A-Za-z_]*).*/\1/')"
            [ -n "$ngx_fmt" ] || ngx_fmt=combined      # if= требует явный формат
            ngx_bak="$NGINX_CONF.imperia-bak.$(date +%s)"; cp -p "$NGINX_CONF" "$ngx_bak"
            ngx_tmp="$(mktemp)"
            awk -v n="$ngx_num" -v ind="$ngx_ind" -v fmt="$ngx_fmt" \
                'NR==n{print ind "map $status $imperia_loggable { ~^[45] 1; default 0; }";
                       print ind "access_log /var/log/nginx/access.log " fmt " if=$imperia_loggable;"; next}
                 {print}' "$NGINX_CONF" > "$ngx_tmp" && cat "$ngx_tmp" > "$NGINX_CONF"
            rm -f "$ngx_tmp"
            if "$NGINX_BIN" -t >/dev/null 2>&1; then
                "$SYSTEMCTL" reload nginx >/dev/null 2>&1 || true
                changed=1; say "nginx: access.log → только 4xx/5xx (fail2ban работает), reload"
            else
                cat "$ngx_bak" > "$NGINX_CONF"
                say "nginx -t не прошёл — откат nginx.conf (лог-фильтр НЕ применён)"
            fi
        fi
    fi
fi

# 7) logrotate для логов nginx, если своего нет (страховка: иначе файл растёт вечно).
build_nginx_logrotate(){
    cat <<EOF
# AUTO-GENERATED VPN Imperia net-stabilize: ротация логов nginx (на ноде её не было).
$NGINX_LOG_DIR/*.log {
    daily
    maxsize 100M
    rotate 5
    missingok
    notifempty
    compress
    delaycompress
    sharedscripts
    postrotate
        nginx -s reopen >/dev/null 2>&1 || true
    endscript
}
EOF
}
if [ "$NGX_FILT" != na ]; then
    ngx_lr="$(detect_nginx_logrotate)"
    if [ -n "$ngx_lr" ]; then say "logrotate для nginx уже есть ($ngx_lr) — ок"
    elif [ "$DRY_RUN" = 1 ]; then plan "write $LOGROTATE_DIR/imperia-nginx (daily, maxsize 100M, rotate 5)"
    else
        mkdir -p "$LOGROTATE_DIR"; build_nginx_logrotate > "$LOGROTATE_DIR/imperia-nginx"
        changed=1; say "logrotate для nginx создан ($LOGROTATE_DIR/imperia-nginx)"
    fi
fi

# 8) Лимит journald (на мелком диске journal тоже доедает место).
if [ -n "$JOURNAL_MAX" ]; then
    jd_file="$JOURNALD_DIR/90-imperia.conf"
    jd_want="$(printf '[Journal]\nSystemMaxUse=%s' "$JOURNAL_MAX")"
    if [ -f "$jd_file" ] && [ "$(cat "$jd_file" 2>/dev/null)" = "$jd_want" ]; then
        say "journald ≤ $JOURNAL_MAX — ок"
    elif [ "$DRY_RUN" = 1 ]; then plan "write $jd_file (SystemMaxUse=$JOURNAL_MAX) + restart systemd-journald"
    else
        mkdir -p "$JOURNALD_DIR"; printf '%s\n' "$jd_want" > "$jd_file"
        "$SYSTEMCTL" restart systemd-journald >/dev/null 2>&1 || true
        changed=1; say "journald ограничен $JOURNAL_MAX"
    fi
fi

# 9) logrotate ДОЛЖЕН работать. На образах HostVDS logrotate.timer выключен → не ротировалось
#    НИЧЕГО: nginx/syslog/btmp/fail2ban росли до заполнения диска (Riga: 13 ГБ → упал PostgreSQL).
if [ "$LOGROTATE_TIMER_ON" = 1 ]; then
    LRT="$(detect_logrotate_timer)"
    case "$LRT" in
        na)     say "logrotate.timer нет — пропуск" ;;
        active) say "logrotate.timer работает — ок" ;;
        *)  if [ "$DRY_RUN" = 1 ]; then plan "logrotate.timer ($LRT) → unmask + enable --now"
            else
                [ "$LRT" = masked ] && "$SYSTEMCTL" unmask logrotate.timer >/dev/null 2>&1
                if "$SYSTEMCTL" enable --now logrotate.timer >/dev/null 2>&1; then
                    changed=1; say "logrotate.timer включён (был: $LRT) — логи снова ротируются"
                else say "не удалось включить logrotate.timer (был: $LRT) — проверь: systemctl status logrotate.timer"; fi
            fi ;;
    esac
fi

# 10) Ротация лога node-agent: строка на каждый вызов мастера, ротации не было.
build_agent_logrotate(){
    cat <<EOF
# AUTO-GENERATED VPN Imperia net-stabilize: ротация лога node-agent.
$AGENT_LOG_PATH {
    weekly
    rotate 4
    maxsize 10M
    missingok
    notifempty
    compress
    delaycompress
}
EOF
}
if [ -d "$LOGROTATE_DIR" ]; then
    ag_lr="$LOGROTATE_DIR/imperia-agent"
    ag_other="$(grep -lsF "$AGENT_LOG_PATH" "$LOGROTATE_DIR"/* 2>/dev/null | grep -vxF "$ag_lr" | head -n1)"
    if [ -n "$ag_other" ]; then say "ротация лога node-agent уже есть ($ag_other) — ок"
    elif [ -f "$ag_lr" ] && [ "$(cat "$ag_lr")" = "$(build_agent_logrotate)" ]; then say "ротация лога node-agent — ок"
    elif [ "$DRY_RUN" = 1 ]; then plan "write $ag_lr (weekly, rotate 4, maxsize 10M)"
    else build_agent_logrotate > "$ag_lr"; changed=1; say "ротация лога node-agent создана ($ag_lr)"; fi
fi

# 11) rsyslog — ДУБЛЬ journald: syslog/kern.log/auth.log копируют тот же журнал (на USA 1 ГБ syslog
#     от болтливого warp-svc). Единый журнал — journald (≤ JOURNAL_MAX). fail2ban [sshd] у нас
#     читает journald (backend=systemd в jail.local), nginx-jail'ы — access.log, 3x-ipl — /var/log/x-ui.
#     Если [sshd] настроен на файлы — rsyslog НЕ трогаем (иначе бан SSH-перебора ослепнет).
#     ForwardToSyslog=no — journald не будит выключенный rsyslog через syslog.socket.
#     Вернуть rsyslog: rm 91-imperia-nosyslog.conf + systemctl enable --now rsyslog + restart journald.
if [ "$RSYSLOG_OFF" = 1 ]; then
    if [ "$(detect_rsyslog)" = off ]; then say "rsyslog выключен/не установлен — ок"
    elif ! f2b_sshd_on_journal; then say "rsyslog оставлен: fail2ban [sshd] читает файлы, а не journald"
    elif [ "$DRY_RUN" = 1 ]; then plan "rsyslog off (дубль journald) + journald ForwardToSyslog=no"
    else
        "$SYSTEMCTL" disable --now rsyslog.service >/dev/null 2>&1 || true
        "$SYSTEMCTL" stop syslog.socket >/dev/null 2>&1 || true
        mkdir -p "$JOURNALD_DIR"; printf '[Journal]\nForwardToSyslog=no\n' > "$JOURNALD_DIR/91-imperia-nosyslog.conf"
        "$SYSTEMCTL" restart systemd-journald >/dev/null 2>&1 || true
        changed=1; say "rsyslog выключен — единый журнал journald (journalctl); старые syslog/kern.log можно удалить"
    fi
fi

# 12) apt не хранит скачанные .deb (после установки/upgrade на нодах 200–420 МБ кэша).
if [ "$APT_NO_CACHE" = 1 ] && [ -d "$APT_CONF_DIR" ]; then
    if [ "$(detect_apt_cache)" = off ]; then say "apt не хранит .deb — ок"
    elif [ "$DRY_RUN" = 1 ]; then plan "write $APT_CONF_DIR/99-imperia-no-deb-cache + apt-get clean"
    else
        printf '%s\n' "$APT_WANT" > "$APT_CONF_DIR/99-imperia-no-deb-cache"
        "$APT_GET" clean >/dev/null 2>&1 || true
        changed=1; say "apt: кэш .deb очищен и больше не копится"
    fi
fi

# 13) snapd не нужен на VPN-ноде (наш стек — apt + свои скрипты, серты — acme.sh). На образах
#     VDSina/Ubuntu-cloud он стоит с LXD «про запас»: ~0.4 ГБ + автообновления + фоновый демон.
#     Защиты: в snap ТОЛЬКО lxd/core*/snapd/bare (certbot и пр. → не трогаем), в LXD нет
#     контейнеров/VM, apt удаляет лишь snapd (+lxd-installer/lxd-agent-loader). Иначе — пропуск.
write_snapd_pin(){ [ -d "$APT_PREF_DIR" ] || return 0
    [ "$(cat "$APT_PREF_DIR/imperia-no-snapd" 2>/dev/null)" = "$SNAPD_PIN" ] && return 0
    if [ "$DRY_RUN" = 1 ]; then plan "write $APT_PREF_DIR/imperia-no-snapd (apt-pin: snapd не вернётся)"; return 0; fi
    printf '%s\n' "${SNAPD_PIN_LINES[@]}" > "$APT_PREF_DIR/imperia-no-snapd"; changed=1
    say "apt-pin: snapd не вернётся зависимостью ($APT_PREF_DIR/imperia-no-snapd)"; }
if [ "$SNAPD_PURGE" = 1 ]; then
    if [ "$(detect_snapd)" = absent ]; then
        say "snapd нет — ок"; write_snapd_pin
    else
        sn="$(snap_names)"
        sn_bad="$(printf '%s' "$sn" | tr ' ' '\n' | grep -vxE 'lxd|core|core18|core20|core22|core24|snapd|bare|' | tr '\n' ' ')"
        lxd_inst="$(ls -A "$LXD_DIR/containers" "$LXD_DIR/virtual-machines" 2>/dev/null | grep -v ':$' | grep -c .)"
        rm_pk="$("$APT_GET" -s purge snapd 2>/dev/null | awk '/^(Purg|Remv) /{print $2}' | tr '\n' ' ')"
        rm_bad="$(printf '%s' "$rm_pk" | tr ' ' '\n' | grep -vxE 'snapd|lxd-installer|lxd-agent-loader|' | tr '\n' ' ')"
        if [ -n "${sn_bad// /}" ]; then say "snapd оставлен: snap используется (${sn_bad% })"
        elif [ "${lxd_inst:-0}" -gt 0 ]; then say "snapd оставлен: в LXD есть контейнеры/VM"
        elif ! printf '%s' "$rm_pk" | grep -qw snapd; then say "snapd оставлен: apt не смог спланировать удаление"
        elif [ -n "${rm_bad// /}" ]; then say "snapd оставлен: apt удалил бы ещё ${rm_bad% } — проверь вручную"
        elif [ "$DRY_RUN" = 1 ]; then plan "snapd purge (snap: ${sn:-нет}) + apt-pin imperia-no-snapd"
        else
            # одна команда: purge → остатки → apt-pin (pin ТОЛЬКО после успешного удаления:
            # иначе установленный snapd остался бы под запретом обновлений)
            rm_left=""; for d in $SNAP_LEFTOVERS; do [ -n "$d" ] && [ "$d" != / ] && rm_left="$rm_left $(printf '%q' "$d")"; done
            pin_cmd=":"; [ -d "$APT_PREF_DIR" ] && \
                pin_cmd="printf '%s\\n' $(printf '%q ' "${SNAPD_PIN_LINES[@]}")> $(printf '%q' "$APT_PREF_DIR/imperia-no-snapd")"
            sp_cmd="DEBIAN_FRONTEND=noninteractive $(printf '%q' "$APT_GET") -o DPkg::Lock::Timeout=120 -y purge snapd && rm -rf$rm_left && $pin_cmd"
            if [ "$SNAPD_PURGE_BG" = 1 ] && command -v "$SYSTEMD_RUN" >/dev/null 2>&1; then
                if [ "$("$SYSTEMCTL" is-active imperia-snapd-purge 2>/dev/null)" = active ]; then
                    say "snapd: удаление уже идёт (journalctl -u imperia-snapd-purge)"
                elif "$SYSTEMD_RUN" --unit=imperia-snapd-purge --collect --no-block \
                        --description="VPN Imperia: удаление snapd" /bin/bash -c "$sp_cmd" >/dev/null 2>&1; then
                    changed=1; say "snapd: удаление запущено в фоне (snap: ${sn:-нет}; journalctl -u imperia-snapd-purge)"
                else say "snapd: не удалось запустить фоновое удаление (systemd-run)"; fi
            else
                sp_out="$(bash -c "$sp_cmd" 2>&1)"; sp_rc=$?
                if [ "$sp_rc" = 0 ]; then changed=1; say "snapd удалён (snap: ${sn:-нет}) + apt-pin imperia-no-snapd"
                else say "snapd: удаление не удалось (rc=$sp_rc): $(printf '%s' "$sp_out" | tail -n1)"; fi
            fi
        fi
    fi
fi

# 14) nginx НЕ шлёт X-Forwarded-For в локейшны xray: xray его игнорирует (нет
#     trustedXForwardedFor) и пишет WARNING на КАЖДЫЙ запрос — у xhttp это заливает
#     journal. Панель и блоки обхода (X-Imperia-Secret-Key) не трогаем (см. _xff_awk).
if [ "$NGINX_XFF_XRAY_OFF" = 1 ] && command -v "$NGINX_BIN" >/dev/null 2>&1; then
    xff_done=0
    for f in $NGINX_SITE_FILES; do
        [ -f "$f" ] || continue
        hits="$(detect_xff_hits "$f")"
        [ "${hits:-0}" -gt 0 ] || continue
        if [ "$DRY_RUN" = 1 ]; then
            plan "nginx: убрать X-Forwarded-For из xray-локейшнов в $f ($hits шт.) + nginx -t + reload"
            xff_done=1; continue
        fi
        xff_bak="$f.imperia-bak.$(date +%s)"; cp -p "$f" "$xff_bak"
        xff_tmp="$(mktemp)"
        if awk -f <(_xff_awk) "$f" > "$xff_tmp" 2>/dev/null && [ -s "$xff_tmp" ]; then
            cat "$xff_tmp" > "$f"; rm -f "$xff_tmp"
            if "$NGINX_BIN" -t >/dev/null 2>&1; then
                "$SYSTEMCTL" reload nginx >/dev/null 2>&1 || true
                changed=1; xff_done=1
                say "nginx: X-Forwarded-For больше не уходит в xray ($hits шт. в $f) — warning-флуд в журнале прекратится"
            else
                cat "$xff_bak" > "$f"
                say "nginx -t не прошёл — откат $f (XFF НЕ менял)"
            fi
        else
            rm -f "$xff_tmp"; say "nginx: не смог обработать $f — пропуск"
        fi
    done
    [ "$xff_done" = 1 ] || say "nginx: X-Forwarded-For в xray-локейшны не уходит — ок"
fi

say "ГОТОВО (стабилизация сети)$([ "$DRY_RUN" = 1 ] && echo ' [dry-run]'); changed=$changed dev=$DEV gw=$GW4"
exit 0
