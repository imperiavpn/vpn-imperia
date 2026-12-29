"""Сбор трафика с xray-панелей и сохранение снимков в device_traffic_snapshots.

Запуск: `python traffic_collector.py` (cron каждый час: 0 * * * *).

П.10 v3 (масштабирование под 30-40k клиентов на сервер):
  1. Для каждого активного сервера — bulk-запрос через
     xray_api.get_all_clients_bulk (один HTTP-call, эндпоинт
     `/panel/api/clients/list` — 3x-ui сам консолидирует трафик клиента).
  2. Bulk-резолв email → (device_id, user_id) через ANY($::text[]) JOIN.
  3. Bulk-fetch последних снапшотов через DISTINCT ON (device_id) —
     один SELECT на весь сервер.
  4. Вычисление дельт в памяти (без БД-round-trip'ов).
  5. Bulk INSERT через `conn.copy_records_to_table` — самый быстрый
     asyncpg-путь для десятков тысяч строк. Один statement на сервер.
  6. Серверы обрабатываются ПАРАЛЛЕЛЬНО (asyncio.gather + отдельный
     conn на каждый).

Никаких advisory-lock'ов: с bulk-insert data races невозможны в принципе
(single-statement, single-transaction). Cron идёт в 0-ю минуту каждого часа
без параллелизма с самим собой (systemd timer). Единственный конкурент —
device_service._capture_device_traffic_now при удалении/апдейте устройства,
но это single-device операция через legacy-путь _insert_snapshot и она
редка (не сотни в секунду).
"""

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import logging
import re
from datetime import datetime, UTC

from core import config

from core import db

from stores import server_store

from panel import xray_api


configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("traffic")

# Email клиента xray: {user_short}_{device_short}, опционально с _iN-суффиксом
# (бот-цикл миграции). Парсим первые две части — для маппинга в device_id.
_EMAIL_RE = re.compile(r"^([0-9A-F]{7})_([0-9A-F]{4})(?:_i\d+)?$")


def _parse_email(email: str) -> tuple[str, str] | None:
    m = _EMAIL_RE.match(email or "")
    return (m.group(1), m.group(2)) if m else None


def last_online_ms_to_dt(value) -> datetime | None:
    """Панельный lastOnline (POST /clients/lastOnline) → aware datetime (UTC).
    0/пусто/некорректное → None (клиент ни разу не был онлайн). Значения
    приходят в МИЛЛИсекундах (13 цифр, проверено на проде); секунды (10 цифр)
    тоже терпим на случай иной версии панели — эвристика по порогу 1e12."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    if v >= 1_000_000_000_000:   # миллисекунды → в секунды
        v = v / 1000.0
    try:
        return datetime.fromtimestamp(v, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def last_online_updates(last_online: dict, email_to_device: dict,
                        ) -> list[tuple[str, datetime]]:
    """[(device_id, dt)] для bulk-UPDATE devices.last_online_at.
    last_online: {email: unix_ms} из панели; email_to_device: {email:
    (device_id, user_id)} — тот же резолв, что для трафика. Пропускаем нулевые/
    битые ts и неизвестные (не наши) email'ы."""
    out: list[tuple[str, datetime]] = []
    for email, ts in (last_online or {}).items():
        mapped = email_to_device.get(email)
        if not mapped:
            continue
        dt = last_online_ms_to_dt(ts)
        if dt is None:
            continue
        out.append((mapped[0], dt))
    return out


async def collect_for_server(conn, server: dict) -> tuple[int, int]:
    """П.10 v3 bulk pipeline. Возвращает (снапшотов_записано, unknown_email).

    Один HTTP → один resolve-JOIN → один SELECT last-snapshots → один
    COPY. Никаких for-циклов с одиночными INSERT'ами.

    П.12-фикс: подробное логирование на каждой стадии — если MV
    user_traffic_total = 0 при активной прокачке, теперь видно где обрыв
    (нет клиентов? нет маппинга? нет prev snapshot? xray-счётчик не растёт?).
    """
    server_id = int(server["id"])
    server_name = server.get("name") or f"#{server_id}"

    # 1. Один HTTP-запрос к панели.
    clients = await xray_api.get_all_clients_bulk(server)
    if not clients:
        log.warning("server %s: clients/list пустой — проверь api_token/сеть",
                    server_name)
        return 0, 0

    # 2. Bulk-резолв email → (device_id, user_id).
    emails = [c["email"] for c in clients]
    rows = await conn.fetch(
        """SELECT id AS device_id, user_id, panel_email AS email
             FROM devices WHERE panel_email = ANY($1::text[])""",
        emails,
    )
    email_to_device = {r["email"]: (r["device_id"], r["user_id"]) for r in rows}

    # Валидные — те чей email резолвится.
    valid: list[tuple[str, int, int, int]] = []  # (device_id, user_id, up, down)
    orphans = 0
    for c in clients:
        mapped = email_to_device.get(c["email"])
        if not mapped:
            orphans += 1
            continue
        device_id, user_id = mapped
        valid.append((device_id, int(user_id), int(c["up"]), int(c["down"])))

    if not valid:
        log.warning("server %s: 0 маппингов из %s emails (orphans=%s) — "
                    "проверь panel_email в БД vs email в панели",
                    server_name, len(clients), orphans)
        return 0, orphans

    # 3. Bulk-fetch last snapshot per (device_id, server_id) — один SELECT.
    # LATERAL + LIMIT 1 на device_id: N точечных index-lookup'ов по
    # idx_traffic_device_time вместо BitmapAnd двух индексов со сортировкой
    # на диске. Замер на проде (дек-2026, 151 устройство): 778 ms -> 2.7 ms,
    # shared buffers 19941 -> 1022, external merge sort 8.7 МБ -> нет вовсе
    # (он же давал весь temp_files в pg_stat_database). Прежний DISTINCT ON
    # читал ВСЕ снапшоты сервера за retention (60 дн.) и дорожал линейно по
    # времени жизни таблицы. Семантика та же: одна свежайшая строка на
    # device_id в рамках server_id; устройство без снапшотов так же не
    # попадает в результат (ветка without_prev ниже это и обрабатывает).
    device_ids = [v[0] for v in valid]
    last_rows = await conn.fetch(
        """SELECT s.device_id, s.up_bytes, s.down_bytes
             FROM unnest($2::text[]) AS d(device_id)
             CROSS JOIN LATERAL (
                   SELECT t.device_id, t.up_bytes, t.down_bytes
                     FROM device_traffic_snapshots t
                    WHERE t.device_id = d.device_id AND t.server_id = $1
                    ORDER BY t.captured_at DESC
                    LIMIT 1
             ) s""",
        server_id, device_ids,
    )
    last_map = {r["device_id"]: (int(r["up_bytes"]), int(r["down_bytes"]))
                for r in last_rows}

    # 4. Вычисляем дельты в памяти + агрегируем метрики для диагностики.
    now = utc_now()
    records: list[tuple] = []
    with_prev = 0
    without_prev = 0
    total_delta_up = 0
    total_delta_down = 0
    counter_resets = 0
    for device_id, user_id, up, down in valid:
        prev = last_map.get(device_id)
        if prev:
            with_prev += 1
            prev_up, prev_down = prev
            # Счётчик уменьшился (рестарт xray / ротация ключа) → дельта =
            # текущее значение (а не отрицательное). Учитываем в counter_resets
            # чтобы можно было отследить массовый рестарт панели.
            if up < prev_up or down < prev_down:
                counter_resets += 1
            delta_up   = up - prev_up   if up   >= prev_up   else up
            delta_down = down - prev_down if down >= prev_down else down
        else:
            without_prev += 1
            # Первое появление устройства (нет baseline) — treat всё
            # cumulative-значение как delta. Оправдано: post-reset этого
            # не происходит (reset засеял baseline'ы всем клиентам).
            delta_up = up
            delta_down = down
        total_delta_up += delta_up
        total_delta_down += delta_down
        records.append((
            device_id, server_id, user_id, now,
            up, down, delta_up, delta_down,
        ))

    # 5. Один bulk COPY. asyncpg copy_records_to_table — самый быстрый путь;
    # для 40k строк — секунды вместо минут с executemany. Обёрнут в tx для
    # атомарности: либо все записи, либо ни одной.
    async with conn.transaction():
        await conn.copy_records_to_table(
            "device_traffic_snapshots",
            records=records,
            columns=("device_id", "server_id", "user_id", "captured_at",
                     "up_bytes", "down_bytes",
                     "delta_up_bytes", "delta_down_bytes"),
        )

    # 6. «Последний онлайн» из панели (POST /clients/lastOnline) →
    # devices.last_online_at. Отдельный fail-soft шаг: панель без эндпоинта
    # (старая версия) отдаёт пусто, ничего не пишем. Обновляем только ВПЕРЁД
    # (last_online_at растёт, не откатывается) — устройство живёт на нескольких
    # серверах, берём максимум по всем панелям.
    if config.TRAFFIC_TRACK_ONLINE:
        try:
            last_online = await xray_api.get_last_online(server)
            updates = last_online_updates(last_online, email_to_device)
            if updates:
                await conn.execute(
                    """UPDATE devices AS d SET last_online_at = v.ts
                         FROM (SELECT unnest($1::text[]) AS id,
                                      unnest($2::timestamptz[]) AS ts) v
                        WHERE d.id = v.id
                          AND (d.last_online_at IS NULL
                               OR d.last_online_at < v.ts)""",
                    [u[0] for u in updates], [u[1] for u in updates],
                )
                log.info("server %s: last_online_at обновлён для %s устройств",
                         server_name, len(updates))
        except Exception as e:
            log.warning("server %s: lastOnline update failed: %s",
                        server_name, e)

    # Diagnostic summary — WARNING level если ничего не изменилось (все
    # дельты нулевые), иначе INFO.
    summary = (
        f"server {server_name}: {len(clients)} clients from panel, "
        f"{len(valid)} mapped ({orphans} orphans), "
        f"{with_prev} with prev / {without_prev} first-seen, "
        f"resets={counter_resets}, "
        f"Δup={total_delta_up}B Δdown={total_delta_down}B"
    )
    if with_prev > 0 and total_delta_up == 0 and total_delta_down == 0:
        log.warning("%s — ВСЕ дельты 0, а prev snapshot'ы были. Xray-счётчик "
                    "не растёт? Проверь /panel/api/clients/list traffic{up,down}",
                    summary)
    else:
        log.info(summary)
    return len(records), orphans


async def _insert_snapshot(conn, device_id: str, user_id: int, server_id: int,
                            up: int, down: int) -> None:
    """Single-snapshot INSERT для _capture_device_traffic_now перед
    delete/update_key устройства. Не используется cron-путём.

    Логика дельты идентична collect_for_server, но без bulk-обвязки —
    одна строка, один SELECT last, один INSERT."""
    async with conn.transaction():
        last = await conn.fetchrow(
            """SELECT up_bytes, down_bytes FROM device_traffic_snapshots
               WHERE device_id = $1 AND server_id = $2
               ORDER BY captured_at DESC LIMIT 1""",
            device_id, server_id,
        )
        if last:
            prev_up = int(last["up_bytes"])
            prev_down = int(last["down_bytes"])
            delta_up = up - prev_up if up >= prev_up else up
            delta_down = down - prev_down if down >= prev_down else down
        else:
            delta_up = up
            delta_down = down
        await conn.execute(
            """INSERT INTO device_traffic_snapshots
                  (device_id, server_id, user_id, up_bytes, down_bytes,
                   delta_up_bytes, delta_down_bytes)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            device_id, server_id, user_id, up, down, delta_up, delta_down,
        )


async def _process_server(pool, server_dict: dict) -> tuple[str, int, int]:
    """Обёртка per-server. Единая tx на весь цикл (PgBouncer transaction mode
    прибивает backend к транзакции — asyncpg-prepared statements между
    SELECT'ами и COPY не конфликтуют)."""
    server_name = server_dict.get("name") or f"#{server_dict.get('id')}"
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                added, orphans = await collect_for_server(conn, server_dict)
        return server_name, added, orphans
    except Exception as e:
        log.exception("server %s: collector failed: %s", server_name, e)
        return server_name, 0, 0


async def main() -> None:
    pool = await db.get_pool()
    try:
        # П.11 fix: raw SQL отдавал encrypted api_token 'f1:gAAAA...',
        # который xray_api вставлял в Bearer as-is → 404 (панель отклоняет
        # cipher-текст). server_store.get_active_servers() уже расшифровывает
        # api_token/password через crypto.decrypt().
        servers = await server_store.get_active_servers()
        # ПОСЛЕДОВАТЕЛЬНО по серверам — было gather, но параллельные
        # asyncpg-conn'ы через PgBouncer мультиплексируются на общие
        # backend'ы и prepared statements сталкиваются
        # (`__asyncpg_stmt_1__ already exists`). На 3-5 серверах разница
        # секунды, коллектор идёт раз в 30 мин — оптимизация не критична.
        total_added = 0
        total_orphans = 0
        for s in servers:
            name, added, orphans = await _process_server(pool, dict(s))
            log.info("server %s: +%s снимков, %s неизвестных email",
                     name, added, orphans)
            total_added += added
            total_orphans += orphans
        from stores import term_quota
        await term_quota.reconcile(pool)
        log.info("Итого: %s снимков, %s неизвестных email",
                 total_added, total_orphans)
        # REFRESH MV user_traffic_total перенесён в workers/cleanup.py
        # (раз в сутки 04:05). Standalone-запуск traffic_collector — только
        # для отладки / первичной инициализации; refresh руками при
        # необходимости.
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())


async def collect_slots(conn, server_id, samples, at):
    """One locked, set-based delta calculation and one aggregate per device/server."""
    if not samples:
        return 0
    email, up, down = map(list, zip(*samples))
    if len(set(email)) != len(email) or min(up + down)<0:
        raise ValueError("invalid panel traffic")
    return await conn.fetchval("""
        WITH old AS MATERIALIZED (
          SELECT n.slot_id,s.device_id,s.user_id,f.u,f.d,
              CASE WHEN f.u<n.up_last THEN f.u ELSE f.u-n.up_last END du,
              CASE WHEN f.d<n.down_last THEN f.d ELSE f.d-n.down_last END dd
          FROM unnest($2::text[],$3::bigint[],$4::bigint[]) f(email,u,d)
          JOIN subscription_slots z ON z.panel_email=f.email
          JOIN subscriptions s ON s.id=z.subscription_id
          JOIN subscription_slot_nodes n ON n.slot_id=z.id AND n.server_id=$1
          WHERE n.sampled_at IS NULL OR n.sampled_at<$5
          ORDER BY n.slot_id FOR UPDATE OF n
        ), delta AS (
          UPDATE subscription_slot_nodes n SET up_last=o.u,down_last=o.d,sampled_at=$5,
             up_sum=n.up_sum+o.du,down_sum=n.down_sum+o.dd
          FROM old o WHERE n.slot_id=o.slot_id AND n.server_id=$1
          RETURNING o.*
        ), snapshots AS (
          INSERT INTO device_traffic_snapshots(device_id,user_id,server_id,captured_at,
            up_bytes,down_bytes,delta_up_bytes,delta_down_bytes)
          SELECT device_id,user_id,$1,$5,sum(u),sum(d),sum(du),sum(dd)
          FROM delta GROUP BY device_id,user_id HAVING sum(du+dd)>0 RETURNING 1
        ) SELECT count(*) FROM snapshots
    """,server_id,email,up,down,at)
