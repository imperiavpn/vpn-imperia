"""Стор автоочистки: SQL-запросы кандидатов для workers/auto_delete.py.

Три категории:

  1. `devices_to_delete_for_stopped_users` — юзеры, у которых
     `subscription_stopped=TRUE` дольше N дней. Все их устройства идут
     под нож (снятие с панелей + DELETE из БД + запись в devices_history
     через тот же путь, что использует админ-панель).

  2. `stopped_users_needing_warning` — юзеры, у которых до auto-delete
     устройств осталось `warn_hours` часов (48 или 24). Отдельный SELECT
     на каждый порог; воркер шлёт `notify_devices_deletion_warning`
     с `ref_key='devauto-{hours}h-{stopped_date}'` — дедуп естественный.

  3. `users_to_soft_delete` — is_inactive=TRUE + balance=0 + MIN(две даты) ≥ N.
     Через тот же soft-delete путь, что кнопка «удалить» → «1» в модалке
     админа. tg_id / bonus_given сохраняются.

  4. `users_needing_soft_delete_warning` — за warn_hours часов до
     soft-delete. ref_key='useauto-{hours}h-{inactive_date}'.

  5. `unused_devices` — активные устройства (ЛК НЕ остановлен) без
     обращения к /sub ≥ N дней. Само устройство не удаляется — только
     уведомление юзеру каждые N дней (недельный слот в ref_key).

Никаких side-effects: SQL SELECT'ы + Python-словари. Удаление и отправка
уведомлений — в workers/auto_delete.py.
"""

from __future__ import annotations


# ── Устройства ──

_SQL_STOPPED_USERS_DEVICE_DELETION = """
SELECT u.user_id,
       u.subscription_stopped_at,
       EXTRACT(EPOCH FROM (NOW() - u.subscription_stopped_at))::bigint AS sec_stopped,
       COUNT(d.id)::int AS n_devices
FROM users u
JOIN devices d ON d.user_id = u.user_id
WHERE u.is_deleted = FALSE
  AND COALESCE(u.subscription_stopped, FALSE) = TRUE
  AND u.subscription_stopped_at IS NOT NULL
  AND u.subscription_stopped_at <= NOW() - ($1::int * INTERVAL '1 day')
GROUP BY u.user_id, u.subscription_stopped_at
HAVING COUNT(d.id) > 0
"""


_SQL_STOPPED_USERS_WARN = """
SELECT u.user_id,
       u.subscription_stopped_at,
       EXTRACT(DAY FROM (NOW() - u.subscription_stopped_at))::int AS days_stopped,
       COUNT(d.id)::int AS n_devices
FROM users u
JOIN devices d ON d.user_id = u.user_id
WHERE u.is_deleted = FALSE
  AND COALESCE(u.subscription_stopped, FALSE) = TRUE
  AND u.subscription_stopped_at IS NOT NULL
  -- окно: [deadline - warn_hours - 24h ; deadline - warn_hours]
  -- воркер бежит раз в сутки, окно 24h гарантирует что мы попадём хотя бы
  -- раз для каждого юзера. Дедуп per-hour-slot в notification_log.
  AND u.subscription_stopped_at <=
      NOW() - ($1::int * INTERVAL '1 day')
           + ($2::int * INTERVAL '1 hour')
  AND u.subscription_stopped_at >
      NOW() - ($1::int * INTERVAL '1 day')
           + ($2::int * INTERVAL '1 hour')
           - INTERVAL '24 hours'
GROUP BY u.user_id, u.subscription_stopped_at
HAVING COUNT(d.id) > 0
"""


# ── Юзеры (soft-delete) ──

_SQL_USERS_SOFT_DELETE = """
SELECT u.user_id,
       u.inactive_since,
       u.subscription_stopped_at,
       (u.balance_main + u.balance_bonus)::float8 AS balance,
       -- MIN(days_since_inactive, days_since_stopped) — оба порога
       LEAST(
         EXTRACT(EPOCH FROM (NOW() - u.inactive_since))::bigint / 86400,
         EXTRACT(EPOCH FROM (NOW() - u.subscription_stopped_at))::bigint / 86400
       )::int AS days_qualified
FROM users u
WHERE u.is_deleted = FALSE
  AND COALESCE(u.is_inactive, FALSE) = TRUE
  AND u.inactive_since IS NOT NULL
  AND COALESCE(u.subscription_stopped, FALSE) = TRUE
  AND u.subscription_stopped_at IS NOT NULL
  -- Динамический баланс-порог: юзер после хоть одного пополнения обычно
  -- имеет копейки/бонусы, `= 0` практически не срабатывает. Сравниваем с
  -- MIN(price_per_day) активных публичных тарифов ($2) — «денег не хватит
  -- даже на день самого дешёвого тарифа». min_price вычисляется в воркере
  -- один раз (fallback config.PRICE_PER_DEVICE).
  AND (u.balance_main + u.balance_bonus) < $2::float8
  AND u.inactive_since <= NOW() - ($1::int * INTERVAL '1 day')
  AND u.subscription_stopped_at <= NOW() - ($1::int * INTERVAL '1 day')
"""


_SQL_USERS_SOFT_DELETE_WARN = """
SELECT u.user_id,
       -- «сколько дней уже висим неактивным + остановленным» —
       -- берём MIN, чтобы показать пользователю самое консервативное число
       LEAST(
         EXTRACT(EPOCH FROM (NOW() - u.inactive_since))::bigint / 86400,
         EXTRACT(EPOCH FROM (NOW() - u.subscription_stopped_at))::bigint / 86400
       )::int AS days_qualified
FROM users u
WHERE u.is_deleted = FALSE
  AND COALESCE(u.is_inactive, FALSE) = TRUE
  AND u.inactive_since IS NOT NULL
  AND COALESCE(u.subscription_stopped, FALSE) = TRUE
  AND u.subscription_stopped_at IS NOT NULL
  -- Тот же балансный порог что в _SQL_USERS_SOFT_DELETE — иначе warn'ы
  -- поедут юзерам, которых потом фильтр удаления пропустит.
  AND (u.balance_main + u.balance_bonus) < $3::float8
  -- окно (deadline − warn_hours ± 12h) — deadline здесь = когда MIN(inactive,
  -- stopped) станет = N дней. Т.е. позже (в датах NOW) наступает MAX
  -- (последний в паре). Считаем от него.
  AND GREATEST(u.inactive_since, u.subscription_stopped_at) <=
      NOW() - ($1::int * INTERVAL '1 day')
           + ($2::int * INTERVAL '1 hour')
  AND GREATEST(u.inactive_since, u.subscription_stopped_at) >
      NOW() - ($1::int * INTERVAL '1 day')
           + ($2::int * INTERVAL '1 hour')
           - INTERVAL '24 hours'
"""


# ── Простаивающие устройства (ЛК активен, /sub молчит) ──

_SQL_UNUSED_DEVICES = """
WITH last_sub AS (
    -- MAX по sub_id (устройство) обращения к /sub. Записи копятся в
    -- subscription_telemetry (fire-and-forget из /sub endpoint'а), но
    -- таблица подрезается до SUB_TELEMETRY_MAX_ROWS (50k) по id — на
    -- активном сервисе старые записи вытесняются свежими за дни. И сама
    -- фича может быть включена недавно. Т.е. ПУСТОЙ last_sub НЕ значит
    -- что устройство не пользуется — оно могло дёргать /sub до trim'а
    -- или до включения телеметрии. Ниже добавлен второй, ПРАВДИВЫЙ
    -- сигнал — трафик.
    -- Окно 30 дней (>> 7 дней порога NOTIFY): всё что старее — уже
    -- гарантированно «простаивает», сканировать бесполезно.
    SELECT sub_id AS device_id,
           MAX(created_at) AS last_seen
      FROM subscription_telemetry
     WHERE created_at >= NOW() - INTERVAL '30 days'
     GROUP BY sub_id
),
last_traffic AS (
    -- Правдивая метрика активности: последний снапшот с ненулевым
    -- delta трафика. Если устройство скачивает/загружает байты — оно
    -- 100% активное, независимо от /sub-обращений (клиент может
    -- кешировать подписку локально и месяцами не дёргать /sub).
    -- Окно 30 дней (>> 7 дней порога NOTIFY, но << полугода истории):
    -- сохраняем правильность (если трафика не было 30д — точно
    -- «простаивает», старее — тем более), но не сканируем таблицу
    -- целиком (на 50k юзеров она растёт до миллиардов строк).
    -- Индекс idx_traffic_device_time (device_id, captured_at DESC)
    -- покрывает GROUP BY, WHERE captured_at сужает по времени.
    SELECT device_id,
           MAX(captured_at) AS last_seen
      FROM device_traffic_snapshots
     WHERE captured_at >= NOW() - INTERVAL '30 days'
       AND (delta_up_bytes + delta_down_bytes) > 0
     GROUP BY device_id
),
active AS (
    -- COALESCE на d.created_at: у только-что-созданного устройства ещё
    -- нет ни sub-запросов, ни трафика — считаем от даты создания.
    SELECT d.id            AS device_id,
           d.user_id,
           d.device_short,
           d.name,
           d.os,
           COALESCE(p.price_per_day, 0)::float8 AS price_per_day,
           COALESCE(p.billing_period, 'day') AS billing_period,
           COALESCE(d.auto_renew, TRUE) AS auto_renew,
           d.created_at,
           -- Третий сигнал: d.last_online_at — панельное «Был в сети»
           -- (traffic_collector пишет из POST /clients/lastOnline). Ловит факт
           -- ПОДКЛЮЧЕНИЯ даже без трафика/‎/sub → убирает ложные «давно не
           -- подключалось» у тех, кто коннектится, но почти не льёт байты.
           COALESCE(GREATEST(ls.last_seen, lt.last_seen, d.last_online_at),
                    d.created_at)
               AS last_active
      FROM devices d
      JOIN users u ON u.user_id = d.user_id
      LEFT JOIN plans p ON p.id = d.plan_id
      LEFT JOIN last_sub ls     ON ls.device_id = d.id
      LEFT JOIN last_traffic lt ON lt.device_id = d.id
     WHERE u.is_deleted = FALSE
       AND COALESCE(u.subscription_stopped, FALSE) = FALSE
)
SELECT device_id, user_id, device_short, name, os, price_per_day,
       billing_period, auto_renew,
       created_at, last_active,
       EXTRACT(EPOCH FROM (NOW() - last_active))::bigint / 86400 AS days_unused
  FROM active
 WHERE last_active <= NOW() - ($1::int * INTERVAL '1 day')
   -- Месячную с УЖЕ выключенным автопродлением НЕ дёргаем: она и так не
   -- продлится (нечего «убирать»), нудж «уберите автопродление» бессмыслен.
   -- Зеркало чистой notifications.should_notify_unused (эффективность: не
   -- тащим таких кандидатов из БД вовсе).
   AND NOT (billing_period = 'month' AND auto_renew = FALSE)
"""


async def stopped_users_for_device_deletion(conn, days_threshold: int) -> list[dict]:
    """Юзеры с ЛК остановленным ≥ N дней; у каждого есть ≥1 устройство."""
    rows = await conn.fetch(_SQL_STOPPED_USERS_DEVICE_DELETION, int(days_threshold))
    return [dict(r) for r in rows]


async def stopped_users_for_warning(conn, days_threshold: int,
                                    warn_hours: int) -> list[dict]:
    """Юзеры, у которых до deadline (`days_threshold` дней) осталось
    примерно `warn_hours` часов. Окно 24h — воркер бежит раз в сутки.
    """
    rows = await conn.fetch(
        _SQL_STOPPED_USERS_WARN, int(days_threshold), int(warn_hours),
    )
    return [dict(r) for r in rows]


async def users_for_soft_delete(conn, days_threshold: int,
                                 min_price_threshold: float) -> list[dict]:
    """`is_inactive` + `balance < min_price` + MIN(inactive, stopped) ≥ N.

    `min_price_threshold` — «денег не хватит даже на день самого дешёвого
    тарифа». Обычно = MIN(price_per_day) активных публичных тарифов
    (fallback config.PRICE_PER_DEVICE). Считается в воркере один раз.
    """
    rows = await conn.fetch(
        _SQL_USERS_SOFT_DELETE, int(days_threshold), float(min_price_threshold),
    )
    return [dict(r) for r in rows]


async def users_for_soft_delete_warning(conn, days_threshold: int,
                                         warn_hours: int,
                                         min_price_threshold: float) -> list[dict]:
    """Юзеры за 48/24ч до soft-delete. Тот же балансный порог что в
    users_for_soft_delete — иначе warn'ы поедут юзерам, которых потом
    фильтр удаления пропустит."""
    rows = await conn.fetch(
        _SQL_USERS_SOFT_DELETE_WARN,
        int(days_threshold), int(warn_hours), float(min_price_threshold),
    )
    return [dict(r) for r in rows]


async def unused_devices_for_notification(conn, days_threshold: int) -> list[dict]:
    """Активные (ЛК не остановлен) устройства без обращения к /sub ≥ N дней.
    Само устройство не удаляем — только уведомление юзеру."""
    rows = await conn.fetch(_SQL_UNUSED_DEVICES, int(days_threshold))
    return [dict(r) for r in rows]
