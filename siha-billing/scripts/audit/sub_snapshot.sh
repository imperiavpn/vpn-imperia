#!/usr/bin/env bash
# Снимок выдачи /sub для сверки «до/после» деплоя — главный регресс-чек релиза.
#
# ЗАЧЕМ ИМЕННО ТАК, а не «curl один раз до и один раз после»:
#
#   1. Кэш. /sub кэширует тело в Redis (sub:resp:<device_id>, db REDIS_DB_SUB_CACHE).
#      Запрос после деплоя может прийти из кэша, собранного СТАРЫМ кодом, —
#      сверка совпадёт сама собой и ничего не докажет. Поэтому перед каждым
#      запросом ключ этого устройства точечно удаляется: тело всегда собирается
#      заново тем кодом, который сейчас в памяти воркеров.
#   2. User-Agent. panel/xray_json.client_kind_from_ua делит клиентов на
#      incy/happ/generic, и от этого зависят decoy-outbound, заголовок routing,
#      hide-url. Один UA проверяет одну ветку из трёх — гоняем все.
#   3. Устройства. Ветки /sub расходятся по (sub_format × is_bypass × is_paused):
#      json/plain, обход/не-обход, пауза (lifeline/stub). Берём по одному
#      устройству на каждое сочетание — скрипт добывает их сам.
#   4. НОРМАЛИЗАЦИЯ. Побайтовое сравнение здесь даёт ложные срабатывания:
#      REALITY shortId меняется САМ ПО СЕБЕ (список отдаёт панель узла, код
#      берёт sids[0] — panel/xray_api.py:1297,1428), значения разной длины
#      (4-14 символов), поэтому «плывёт» и размер тела. Проверено контрольным
#      опытом 24.09.2026: два снимка подряд БЕЗ единой правки кода дали 3
#      расхождения, и все — только по sid. Поэтому сверка идёт по хешу тела
#      с занулённым sid/shortId, а сырой хеш остаётся для диагностики.
#
# БЕЗОПАСНОСТЬ: device_id — это и есть секрет подписки (/sub/<id> отдаёт рабочий
# ключ), а тела ответов содержат живые vless-ссылки. Поэтому список устройств
# НЕ хардкодится в репозитории (добывается из БД в рантайме), а выгрузка лежит
# в каталоге с правами 700. Не копировать её из /root и не прикладывать к тикетам.
#
# Использование (от root на сервере биллинга):
#   scripts/audit/sub_snapshot.sh before            # до рестарта сервисов
#   scripts/audit/sub_snapshot.sh after             # после рестарта
#   scripts/audit/sub_snapshot.sh renorm before     # пересчёт хешей старого снимка
#   scripts/audit/sub_snapshot.sh compare before after
#
# Режим renorm нужен потому, что `before` переснять нельзя — деплой уже
# произошёл. Инструмент обязан уметь переоценить СОХРАНЁННЫЕ тела, а не только
# считать хеш в момент запроса.
#
# Переменные (все с дефолтами): SUB_SNAP_BASE, SUB_SNAP_OUT, SUB_SNAP_UAS,
# SUB_SNAP_DB, SUB_SNAP_REDIS_DB, SUB_SNAP_DEVICES (через пробел).

set -uo pipefail
umask 077

BASE="${SUB_SNAP_BASE:-https://sihavpn.site}"
OUT="${SUB_SNAP_OUT:-/root/subsnap}"
UAS="${SUB_SNAP_UAS:-incy happ generic}"
PGDB="${SUB_SNAP_DB:-sihavpn}"
RDB="${SUB_SNAP_REDIS_DB:-3}"
NORMALIZER="$(dirname "$0")/sub_norm_sha.py"

die() { echo "ОШИБКА: $*" >&2; exit 1; }

norm_sha() {   # sha256 тела ПОСЛЕ зануления sid/shortId
    python3 "$NORMALIZER" "$1" 2>/dev/null
}

# ─────────── список устройств: по одному на (формат × обход × пауза) ───────────
discover_devices() {
    if [ -n "${SUB_SNAP_DEVICES:-}" ]; then
        printf '%s\n' ${SUB_SNAP_DEVICES}
        return
    fi
    sudo -u postgres psql -d "$PGDB" -tAc "
        SELECT DISTINCT ON (fmt, byp, pau) id
        FROM (
            SELECT COALESCE(p.sub_format, 'plain')  AS fmt,
                   COALESCE(p.is_bypass, FALSE)     AS byp,
                   COALESCE(d.is_paused, FALSE)     AS pau,
                   d.id::text                       AS id
            FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
        ) t
        ORDER BY fmt, byp, pau, id;" 2>/dev/null | tr -d ' \r'
}

# ─────────── снимок ───────────
snapshot() {
    local label="$1"
    local dir="$OUT/$label"
    command -v curl      >/dev/null || die "нет curl"
    command -v redis-cli >/dev/null || die "нет redis-cli"
    command -v sha256sum >/dev/null || die "нет sha256sum"
    [ -f "$NORMALIZER" ] || die "нет нормализатора $NORMALIZER"

    local devices; devices="$(discover_devices)"
    [ -n "$devices" ] || die "не удалось получить список устройств (psql?)"

    mkdir -p "$dir" && chmod 700 "$OUT" "$dir"
    local tsv="$dir/index.tsv"
    : > "$tsv"
    echo "снимок '$label' → $dir"
    echo "база: $BASE   UA: $UAS   redis db: $RDB"
    echo

    local dev ua code sha nsha key hdr body len
    for dev in $devices; do
        for ua in $UAS; do
            key="sub:resp:$dev"
            # Сброс кэша ответа — иначе снимок покажет тело, собранное прошлым кодом.
            redis-cli -n "$RDB" DEL "$key" >/dev/null 2>&1
            body="$dir/$dev.$ua.body"
            hdr="$dir/$dev.$ua.hdr"
            code="$(curl -sS -o "$body" -D "$hdr" -w '%{http_code}' \
                        -A "$ua/1.0 siha-audit" --max-time 30 \
                        "$BASE/sub/$dev" 2>/dev/null || echo ERR)"
            len="$(wc -c <"$body" | tr -d ' ')"
            sha="$(sha256sum "$body" 2>/dev/null | cut -c1-16)"
            nsha="$(norm_sha "$body")"
            # Из заголовков оставляем только смысловые: Date/Server/etc. шумят.
            grep -iE '^(content-type|routing|announce|profile-|subscription-|support-|hide-|banner-|per-app-)' \
                 "$hdr" 2>/dev/null | tr -d '\r' | sort > "$hdr.sig"
            printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
                   "$dev" "$ua" "$code" "$len" "$sha" "${nsha:-?}" >> "$tsv"
            printf '  %s  ua=%-8s http=%-4s %7s байт  sha=%s  норм=%s\n' \
                   "${dev:0:8}" "$ua" "$code" "$len" "$sha" "${nsha:-?}"
        done
    done
    echo
    echo "готово: $(wc -l <"$tsv") записей в $tsv"
}

# ─────────── пересчёт нормализованных хешей для уже снятого снимка ───────────
renorm() {
    local label="$1"
    local dir="$OUT/$label"
    local tsv="$dir/index.tsv"
    [ -f "$tsv" ] || die "нет снимка '$label' ($tsv)"
    [ -f "$NORMALIZER" ] || die "нет нормализатора $NORMALIZER"
    local tmp; tmp="$(mktemp)"
    local dev ua code len sha n
    while IFS=$'\t' read -r dev ua code len sha _rest; do
        n="$(norm_sha "$dir/$dev.$ua.body")"
        printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
               "$dev" "$ua" "$code" "$len" "$sha" "${n:-?}" >> "$tmp"
    done < "$tsv"
    mv "$tmp" "$tsv" && chmod 600 "$tsv"
    echo "снимок '$label': пересчитано $(wc -l <"$tsv") записей"
}

# ─────────── сверка ───────────
compare() {
    local a="$1" b="$2"
    local ta="$OUT/$a/index.tsv" tb="$OUT/$b/index.tsv"
    [ -f "$ta" ] || die "нет снимка '$a' ($ta)"
    [ -f "$tb" ] || die "нет снимка '$b' ($tb)"

    local same=0 diff=0 miss=0 noise=0 raw=0
    local dev ua code len sha nsha row code2 len2 sha2 nsha2
    echo "сверка: $a → $b"
    echo
    while IFS=$'\t' read -r dev ua code len sha nsha; do
        row="$(awk -F'\t' -v d="$dev" -v u="$ua" '$1==d && $2==u {print; exit}' "$tb")"
        if [ -z "$row" ]; then
            printf '  ОТСУТСТВУЕТ  %s ua=%s\n' "${dev:0:8}" "$ua"
            miss=$((miss + 1)); continue
        fi
        code2="$(printf '%s' "$row" | cut -f3)"
        len2="$(printf '%s' "$row" | cut -f4)"
        sha2="$(printf '%s' "$row" | cut -f5)"
        nsha2="$(printf '%s' "$row" | cut -f6)"

        if [ "$code" != "$code2" ]; then
            diff=$((diff + 1))
            printf '  РАЗЛИЧИЕ     %s ua=%-8s HTTP-код %s→%s\n' "${dev:0:8}" "$ua" "$code" "$code2"
        elif [ -n "$nsha" ] && [ "$nsha" != "?" ] && [ -n "$nsha2" ] && [ "$nsha2" != "?" ]; then
            if [ "$nsha" = "$nsha2" ]; then
                same=$((same + 1))
                # Сырой хеш разошёлся, нормализованный совпал → это ровно тот
                # самоменяющийся shortId, а не изменение выдачи клиенту.
                if [ "$sha" != "$sha2" ]; then
                    noise=$((noise + 1))
                    printf '  sid-шум      %s ua=%-8s тело эквивалентно (%s→%s байт)\n' \
                           "${dev:0:8}" "$ua" "$len" "$len2"
                fi
            else
                diff=$((diff + 1))
                printf '  РАЗЛИЧИЕ     %s ua=%-8s байт %s→%s  норм.хеш %s→%s\n' \
                       "${dev:0:8}" "$ua" "$len" "$len2" "$nsha" "$nsha2"
                diff -u "$OUT/$a/$dev.$ua.hdr.sig" "$OUT/$b/$dev.$ua.hdr.sig" 2>/dev/null \
                    | sed -n '3,12p' | sed 's/^/                 hdr /'
            fi
        else
            # Нормализованных хешей нет — падаем на сырое сравнение и говорим об этом.
            raw=$((raw + 1))
            if [ "$sha" = "$sha2" ]; then same=$((same + 1)); else
                diff=$((diff + 1))
                printf '  РАЗЛИЧИЕ(сыро) %s ua=%-8s байт %s→%s  sha %s→%s\n' \
                       "${dev:0:8}" "$ua" "$len" "$len2" "$sha" "$sha2"
            fi
        fi
    done < "$ta"

    echo
    echo "итог: эквивалентно $same (из них $noise — только самоменяющийся sid), различий $diff, отсутствует $miss"
    if [ "$raw" -gt 0 ]; then
        echo
        echo "ВНИМАНИЕ: $raw строк сверено СЫРЫМ хешем — в снимке нет нормализации."
        echo "Пересчитать сохранённые тела:  $0 renorm $a && $0 renorm $b"
    fi
    if [ "$diff" -gt 0 ] || [ "$miss" -gt 0 ]; then
        echo
        echo "ВАЖНО: различие ещё не значит регрессию. Сначала исключить закономерное:"
        echo "  • json + балансировщик: порядок outbound'ов зависит от карты нагрузки;"
        echo "  • announce/остаток трафика — меняются сами со временем;"
        echo "  • сменился назначенный сервер (ресинк/ребаланс между снимками)."
        echo "Смотреть тела: diff $OUT/$a/<dev>.<ua>.body $OUT/$b/<dev>.<ua>.body"
        return 1
    fi
    echo "Выдача /sub эквивалентна на всех ветках — регрессии нет."
}

case "${1:-}" in
    compare) [ $# -eq 3 ] || die "usage: $0 compare <снимок-A> <снимок-B>"; compare "$2" "$3" ;;
    renorm)  [ $# -eq 2 ] || die "usage: $0 renorm <снимок>"; renorm "$2" ;;
    "")      die "usage: $0 <before|after> | $0 renorm <снимок> | $0 compare <A> <B>" ;;
    *)       snapshot "$1" ;;
esac
