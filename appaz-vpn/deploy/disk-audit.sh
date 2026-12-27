#!/bin/bash
# disk-audit.sh — ТОЛЬКО ЧТЕНИЕ: аудит «мусора» на ноде (логи, кэши, остатки, БД панели).
# НИЧЕГО не меняет и не удаляет. Запуск на ноде:  bash disk-audit.sh
# С мастера (если есть root-SSH к ноде):        ssh -p <порт> root@<нода> 'bash -s' < disk-audit.sh
# Вывод — компактный отчёт: что занимает место и включена ли ротация/фильтры логов.
set -u
export LC_ALL=C.UTF-8 2>/dev/null   # ${#строка} в символах (выравнивание кириллицы)

# низкий приоритет, чтобы не мешать живым клиентам (best-effort, не idle: idle на занятом
# диске может голодать бесконечно)
NI="nice -n 19"; command -v ionice >/dev/null 2>&1 && NI="$NI ionice -c2 -n7"
T="timeout 120"

# hs <пути…> — суммарный размер (человекочитаемо), «-» если нет/пусто/нет аргументов
hs(){ [ $# -gt 0 ] || { echo "-"; return; }
      local o; o=$($T $NI du -sxch "$@" 2>/dev/null | tail -n1 | cut -f1)
      if [ -n "$o" ] && [ "$o" != "0" ]; then echo "$o"; else echo "-"; fi; }
# row <метка> <значение> [заметка] — выравнивание по СИМВОЛАМ (printf %-Ns считает байты)
row(){ local l="$1" v="$2" n="${3:-}" pl pv
       pl=$((38 - ${#l})); [ "$pl" -lt 1 ] && pl=1
       pv=$((7 - ${#v}));  [ "$pv" -lt 0 ] && pv=0
       printf '  %s%*s%*s%s  %s\n' "$l" "$pl" "" "$pv" "" "$v" "$n"; }
hdr(){ printf '\n== %s\n' "$1"; }

printf '######## %s  (%s)\n' "$(hostname)" "$(date '+%F %T %Z')"
df -hP / | awk 'NR==2{printf "Диск /: занято %s из %s (%s), свободно %s\n",$3,$2,$5,$4}'
free -m 2>/dev/null | awk '/^Mem:/{printf "RAM: %s МБ, ",$2} /^Swap:/{printf "swap: %s МБ\n",$2}'

hdr "Крупнейшие каталоги"
$T $NI du -xh -d1 / 2>/dev/null | sort -rh | sed -n '2,9p' | sed 's/^/  /'
echo "  -- /var:"
$T $NI du -xh -d1 /var 2>/dev/null | sort -rh | sed -n '2,7p' | sed 's/^/  /'

hdr "Файлы больше 50 МБ"
big=$($T $NI find / -xdev -type f -size +50M -printf '%s\t%p\n' 2>/dev/null | sort -rn | head -n 15)
if [ -n "$big" ]; then printf '%s\n' "$big" | awk -F'\t' '{printf "  %7.0fM  %s\n", $1/1048576, $2}'
else echo "  нет"; fi

hdr "Логи"
row "/var/log всего" "$(hs /var/log)"
arch=$($T find /var/log -xdev -type f \( -name '*.gz' -o -name '*.[0-9]' -o -name '*.old' \) \
        -printf '%s\n' 2>/dev/null | awk '{s+=$1} END{if (s>0) printf "%.0fM", s/1048576; else print "-"}')
row "архивы ротации (*.gz, *.1 …)" "$arch"
jd=$(journalctl --disk-usage 2>/dev/null | grep -oE '[0-9.]+[KMGT]' | head -n1)
jlim=$(grep -hs '^SystemMaxUse' /etc/systemd/journald.conf /etc/systemd/journald.conf.d/*.conf | tail -n1)
row "journald" "${jd:--}" "лимит: ${jlim:-нет (дефолт до 10% диска)}"
if grep -qs appaz_loggable /etc/nginx/nginx.conf; then nf="фильтр 4xx/5xx: ДА"
elif [ -f /etc/nginx/nginx.conf ]; then nf="фильтр 4xx/5xx: НЕТ (пишет каждый запрос)"
else nf="nginx нет"; fi
row "nginx access.log" "$(hs /var/log/nginx/access.log)" "$nf"
row "nginx error.log" "$(hs /var/log/nginx/error.log)"
row "nginx прочие (*.gz, *.1, др. логи)" "$(hs $(ls -d /var/log/nginx/* 2>/dev/null | grep -vE '/(access|error)\.log$'))"
row "xray (x-ui/bin, /var/log/xray)" "$(hs /usr/local/x-ui/*.log /usr/local/x-ui/bin/*.log /var/log/xray)"
row "x-ui (/var/log/x-ui, 3xipl*)" "$(hs /var/log/x-ui /var/log/3xipl*)"
p3s=$(systemctl is-active 3proxy 2>/dev/null)
row "3proxy (/var/log/3proxy)" "$(hs /var/log/3proxy)" "3proxy: ${p3s:-нет}"
row "node-agent (appaz-node-agent.log)" "$(hs /var/log/appaz-node-agent.log*)"
row "postgresql (/var/log/postgresql)" "$(hs /var/log/postgresql)"
row "syslog / kern.log / auth.log" "$(hs /var/log/syslog* /var/log/kern.log* /var/log/auth.log* /var/log/messages*)"
row "ufw.log" "$(hs /var/log/ufw.log*)"
row "btmp (неудачные входы SSH)" "$(hs /var/log/btmp*)"
row "fail2ban (лог + БД)" "$(hs /var/log/fail2ban.log* /var/lib/fail2ban)"
row "прочие в /var/log (apt, letsencrypt…)" "$(hs /var/log/apt /var/log/letsencrypt /var/log/installer /var/log/cloud-init*.log)"

hdr "Настройки логов"
xc=/usr/local/x-ui/bin/config.json; xl=""
if [ -f "$xc" ]; then
    if command -v jq >/dev/null 2>&1; then xl=$(jq -c '.log // "нет секции log"' "$xc" 2>/dev/null)
    else xl=$(python3 -c 'import json,sys;print(json.dumps(json.load(open(sys.argv[1])).get("log","нет секции log")))' "$xc" 2>/dev/null); fi
fi
row "xray log (живой конфиг)" "" "${xl:-конфиг не найден}"
p3=$(grep -hsE '^[[:space:]]*(log|rotate)[[:space:]]' /etc/3proxy/3proxy.cfg | tr '\n' ' ')
row "3proxy: log/rotate" "" "${p3:-нет конфига}"
jails=$($T fail2ban-client status 2>/dev/null | sed -n 's/.*Jail list:[[:space:]]*//p')
row "fail2ban jails" "" "${jails:-fail2ban не запущен}"
uf=$(ufw status verbose 2>/dev/null | sed -n 's/^Logging:[[:space:]]*//p')
row "ufw logging" "" "${uf:-ufw нет}"
al=""; command -v nginx >/dev/null 2>&1 && al=$($T nginx -T 2>/dev/null | grep -oE 'access_log[^;]*;' \
        | sed 's/[[:space:]]\+/ /g' | sort | uniq -c | awk '{$1=$1"×"; print}' | tr '\n' ' ')
row "nginx access_log (рабочий конфиг)" "" "${al:-нет}"
lrs=$(stat -c %y /var/lib/logrotate/status 2>/dev/null | cut -d. -f1)
row "logrotate" "" "timer=$(systemctl is-enabled logrotate.timer 2>/dev/null)/$(systemctl is-active logrotate.timer 2>/dev/null), последняя ротация: ${lrs:-НИКОГДА}"
rsa=$(systemctl is-active rsyslog 2>/dev/null)
row "rsyslog (дубль journald)" "" "${rsa:-нет}"
akp=$(apt-config dump 2>/dev/null | sed -n 's/^APT::Keep-Downloaded-Packages "\(.*\)";/\1/p' | tail -n1)
row "apt хранит скачанные .deb" "" "${akp:-true (по умолчанию)}"
for p in /var/log/nginx /var/log/x-ui /usr/local/x-ui /var/log/appaz-node-agent /var/log/postgresql /var/log/fail2ban; do
    f=$(grep -lsF "$p" /etc/logrotate.d/* 2>/dev/null | tr '\n' ' ')
    row "  ротация $p" "" "${f:-НЕТ}"
done

hdr "Кэши и остатки"
row "apt кэш (/var/cache/apt)" "$(hs /var/cache/apt)"
ar=$($T apt-get -s autoremove 2>/dev/null | grep -c '^Remv')
row "apt autoremove (лишних пакетов)" "${ar:-0}"
kern=$(dpkg -l 'linux-image-[0-9]*' 2>/dev/null | awk '/^ii/{sub("linux-image-","",$2); printf "%s ", $2}')
row "ядра" "" "установлены: ${kern:-?}; работает: $(uname -r)"
row "модули ядер (/usr/lib/modules)" "$(hs /usr/lib/modules)"
sn=$(ls /var/lib/snapd/snaps/*.snap 2>/dev/null | sed 's#.*/##; s/_[0-9]*\.snap$//' | sort -u | tr '\n' ' ')
row "snap (/var/lib/snapd)" "$(hs /var/lib/snapd)" "${sn:+пакеты: $sn}"
row "/tmp + /var/tmp" "$(hs /tmp /var/tmp)"
row "crash / coredump" "$(hs /var/crash /var/lib/systemd/coredump)"
bk=$(find /etc /root /usr/local/x-ui -xdev -type f \( -name '*.siha-bak.*' -o -name '*.bak' \
        -o -name '*.bak.*' -o -name '*.old' -o -name '*.dpkg-old' \) 2>/dev/null)
nbk=$(printf '%s' "$bk" | grep -c .)
row "бэкапы конфигов (*.bak, *.siha-bak.*)" "$nbk шт" "$([ "$nbk" -gt 0 ] && printf '%s\n' "$bk" | tr '\n' '\0' | xargs -0 du -ch 2>/dev/null | tail -n1 | cut -f1)"
row "/root" "$(hs /root)" "кэш: $(hs /root/.cache)"
row "/opt" "$(hs /opt)" "$(ls /opt 2>/dev/null | tr '\n' ' ')"

hdr "БД панели и swap"
dbt=$(grep -hs '^XUI_DB_TYPE=' /etc/x-ui/install-result.env /etc/default/x-ui | head -n1 | cut -d= -f2 | tr -d '"')
row "тип БД x-ui" "" "${dbt:-не указан}"
if command -v psql >/dev/null 2>&1; then
    row "postgres: БД xui" "$($T runuser -u postgres -- psql -wAtqc "select pg_size_pretty(pg_database_size('xui'))" 2>/dev/null || echo -)"
    row "postgres: pg_wal" "$(hs /var/lib/postgresql/*/main/pg_wal)"
    top=$($T runuser -u postgres -- psql -w -d xui -Atqc "select relname||' '||pg_size_pretty(pg_total_relation_size(relid)) from pg_statio_user_tables order by pg_total_relation_size(relid) desc limit 4" 2>/dev/null | tr '\n' ',')
    row "  крупные таблицы" "" "${top:--}"
fi
row "sqlite x-ui.db" "$(hs /etc/x-ui/x-ui.db)"
row "swapfile (нужен, не мусор)" "$(hs /swapfile)"
echo
echo "Готово. Ничего не изменено."
