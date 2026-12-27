#!/bin/bash
# ============================================================================
# fix-hysteria-hopping.sh — чинит порт-хоппинг Hysteria на multi-IP ноде.
#
# ПРОБЛЕМА: deploy.sh ставит в /etc/ufw/before.rules глобальное правило
#   -A PREROUTING -p udp --dport 20000:30000 -j REDIRECT --to-ports 443
# `-j REDIRECT` переписывает dst на ПЕРВИЧНЫЙ адрес интерфейса (напр. .159).
# На multi-IP, где Hysteria слушает НЕ primary IP (напр. .196), хоппинг-
# пакеты уходят на .159:443/udp (нет слушателя) → Hysteria молчит.
#
# ФИКС: заменить REDIRECT на per-IP DNAT на реальный Hysteria-IP:
#   -A PREROUTING -d <HY_IP> -p udp --dport <range> -j DNAT --to-destination <HY_IP>:<port>
# Правит тот же before.rules + `ufw reload` (живьём + персистентно). Бэкап,
# при ошибке ufw reload — откат. Идемпотентно.
#
# Запуск на ноде (root):  bash fix-hysteria-hopping.sh
# ============================================================================
set -uo pipefail
export LANG="${LANG:-C.UTF-8}"
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log(){ echo -e "${GREEN}[+]${NC} $*"; }
warn(){ echo -e "${YELLOW}[!]${NC} $*"; }
err(){ echo -e "${RED}[✗]${NC} $*" >&2; }
hdr(){ echo -e "\n${BLUE}══════ $* ══════${NC}"; }

[ "$(id -u)" -eq 0 ] || { err "Запусти от root."; exit 1; }
command -v jq >/dev/null 2>&1 || { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq </dev/null >/dev/null 2>&1 || { err "нужен jq"; exit 1; }; }

BR=/etc/ufw/before.rules
[ -f "$BR" ] || { err "$BR не найден (ufw не настроен?)"; exit 1; }

# xray config
CFG=""
for c in /usr/local/x-ui/bin/config.json /etc/x-ui/config.json \
         /usr/local/x-ui/config.json /usr/local/etc/xray/config.json; do
  [ -f "$c" ] && { CFG="$c"; break; }
done
[ -n "$CFG" ] || { err "не нашёл xray config.json"; exit 1; }
jq -e . "$CFG" >/dev/null 2>&1 || { err "$CFG не парсится"; exit 1; }

# Hysteria-инбаунды с КОНКРЕТНЫМ IP (не 0.0.0.0/127.*)
hdr "Hysteria-инбаунды"
mapfile -t HY < <(jq -r '.inbounds[]? | select(.protocol=="hysteria" or .protocol=="hysteria2") | "\(.listen//"0.0.0.0") \(.port)"' "$CFG")
[ "${#HY[@]}" -gt 0 ] || { err "Hysteria-инбаундов нет — нечего чинить."; exit 1; }
printf '  listen port: %s\n' "${HY[@]}"

TARGETS=()  # "IP:PORT" только для конкретных IP
for row in "${HY[@]}"; do
  ip=$(echo "$row" | awk '{print $1}'); po=$(echo "$row" | awk '{print $2}')
  case "$ip" in 0.0.0.0|127.*|"") warn "Hysteria на '$ip' — не конкретный IP, DNAT не нужен (single-IP: REDIRECT корректен).";; \
    *) TARGETS+=("$ip:$po");; esac
done
if [ "${#TARGETS[@]}" -eq 0 ]; then
  warn "Нет Hysteria на конкретном IP → это single-IP нода, штатный REDIRECT работает. Ничего не меняю."
  exit 0
fi
log "Цели DNAT: ${TARGETS[*]}"

# Диапазон хоппинга — из существующего правила, иначе дефолт
RANGE=$(grep -oE 'dport 20000:30000|dport [0-9]+:[0-9]+' "$BR" | head -1 | awk '{print $2}')
RANGE="${RANGE:-20000:30000}"
log "Диапазон хоппинга: $RANGE"

# Бэкап
BK="$BR.bak.hopping.$(date +%Y%m%d-%H%M%S)"
cp -a "$BR" "$BK"; log "бэкап: $BK"

hdr "Правка $BR"
python3 - "$BR" "$RANGE" "${TARGETS[@]}" <<'PY'
import sys
br, rng = sys.argv[1], sys.argv[2]
targets = sys.argv[3:]
s = open(br, encoding='utf-8').read()
lines = s.split('\n')

def is_old_hop(l):
    # старые правила хоппинга по нашему диапазону (REDIRECT или прежний DNAT)
    return ('PREROUTING' in l and ('--dport '+rng in l or '--dport %s ' % rng in l)
            and ('-j REDIRECT' in l or '-j DNAT' in l))

lines = [l for l in lines if not is_old_hop(l)]

dnat = ['-A PREROUTING -d %s -p udp --dport %s -j DNAT --to-destination %s'
        % (t.split(':')[0], rng, t) for t in targets]

# вставить DNAT в *nat-блок перед его COMMIT; если блока нет — создать перед *filter
if '*nat' in lines:
    inat = lines.index('*nat')
    icommit = next(i for i in range(inat, len(lines)) if lines[i].strip() == 'COMMIT')
    lines[icommit:icommit] = dnat
else:
    ifilter = next((i for i,l in enumerate(lines) if l.strip() == '*filter'), 0)
    block = ['*nat', ':PREROUTING ACCEPT [0:0]'] + dnat + ['COMMIT', '']
    lines[ifilter:ifilter] = block

open(br, 'w', encoding='utf-8').write('\n'.join(lines))
print('  DNAT-правила:')
for d in dnat: print('    '+d)
PY

hdr "Применяю (ufw reload)"
if ufw reload >/dev/null 2>&1; then
  log "ufw reload OK."
else
  err "ufw reload ПРОВАЛ — откатываю before.rules."
  cp -a "$BK" "$BR"; ufw reload >/dev/null 2>&1
  err "Откат выполнен. Пришли вывод — разберёмся."; exit 1
fi

# ВАЖНО: ufw reload НЕ сбрасывает уже висящее в ядре старое REDIRECT-правило
# (из файла мы его убрали, но живое остаётся и, стоя ПЕРВЫМ в PREROUTING,
# перехватывает пакеты раньше нашего DNAT → фикс не работает). Снимаем явно.
CLEANED=0
while read -r rule; do
  [ -n "$rule" ] || continue
  del="${rule/#-A /-D }"
  # shellcheck disable=SC2086
  iptables -t nat $del 2>/dev/null && { CLEANED=1; log "снял живое старое REDIRECT: $del"; }
done < <(iptables -t nat -S PREROUTING 2>/dev/null | grep -- "--dport $RANGE" | grep -- '-j REDIRECT')
[ "$CLEANED" = 0 ] && log "живых старых REDIRECT-правил не осталось."

hdr "Проверка живых правил (nat PREROUTING)"
iptables -t nat -S PREROUTING 2>/dev/null | grep -E 'dport '"$RANGE"'|20000' | sed 's/^/  /' || warn "правил не видно — проверь вручную"

hdr "Готово"
echo "Порт-хоппинг Hysteria теперь DNAT'ится на реальный IP: ${TARGETS[*]}"
echo "Проверь с клиента (с включённым хоппингом). Пакеты 'ИЗ .196' должны пойти:"
echo "  timeout 15 tcpdump -ni ens3 'udp and src host ${TARGETS[0]%:*}'"
echo "Откат: cp -a $BK $BR && ufw reload"
