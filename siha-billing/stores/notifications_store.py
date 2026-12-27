"""П.6: In-app уведомления в ЛК.

Три вида (`kind`):
  ad       — реклама/промо, для всех активных юзеров, обычно с quota
             (max_views / max_unique_users чтобы гасить дорогую кампанию).
  info     — сервис («профилактика в 03:00»), без quota, с expires_at.
  personal — адресное для одного user_id (target_user_id обязателен).

Показ фиксируется в notification_views: UNIQUE(notification_id, user_id) —
второй просмотр тем же юзером не тратит quota. Кнопка «Закрыть» в ЛК
пишет dismissed_at — после этого уведомление больше не всплывает у юзера.

Кросс-функция с П.2 (notify_balance): admin_panel + notify_balance могут
создавать personal-уведомления (balance_low_1d, balance_stopped, ...) —
UI-канал в дополнение к TG/email push'ам.

Модуль не завязан на web/admin — обёртки живут там; store — чистый CRUD +
inbox query.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta


def _naive_utc_now() -> datetime:
    """Naive UTC-время для колонок notifications.*.expires_at (TIMESTAMP,
    без TZ — asyncpg отвергает aware datetime в такой колонке с ошибкой
    «can't subtract offset-naive and offset-aware datetimes»)."""
    return datetime.utcnow()
from typing import Any

log = logging.getLogger(__name__)


# ─────────────── Публичный API (для web.py — ЛК) ───────────────
async def get_inbox(conn, user_id: int, limit: int = 20) -> list[dict]:
    """Список непрочитанных уведомлений для юзера. Правила фильтрации:
      • is_active = TRUE
      • expires_at IS NULL OR expires_at > NOW()
      • kind='personal' → только если target_user_id = user_id
      • kind='ad'/'info' → показываем всем И проверяем quota
        (max_views / max_unique_users): если уже достигли — не показываем
      • нет строки в notification_views с dismissed_at IS NOT NULL
        для (notification_id, user_id) — юзер уже нажал «Закрыть»

    Один SQL c LEFT JOIN на views + подзапрос на quota. Возвращает
    список {id, kind, title, body, created_at (ISO), is_read (bool)}.
    """
    rows = await conn.fetch(
        """
        WITH view_counts AS (
            SELECT notification_id,
                   COUNT(*)                                 AS total_views,
                   COUNT(DISTINCT user_id)                  AS unique_users
              FROM notification_views
             GROUP BY notification_id
        )
        SELECT n.id, n.kind, n.title, n.body,
               n.created_at,
               v.viewed_at    IS NOT NULL AS is_read
          FROM notifications n
          LEFT JOIN notification_views v
                 ON v.notification_id = n.id AND v.user_id = $1
          LEFT JOIN view_counts vc ON vc.notification_id = n.id
         WHERE n.is_active = TRUE
           AND (n.expires_at IS NULL OR n.expires_at > NOW())
           AND (v.dismissed_at IS NULL)
           AND (n.kind = 'personal' AND n.target_user_id = $1
                OR n.kind IN ('ad','info')
                   AND (n.max_views IS NULL
                        OR COALESCE(vc.total_views, 0) < n.max_views)
                   AND (n.max_unique_users IS NULL
                        OR COALESCE(vc.unique_users, 0) < n.max_unique_users
                        OR v.viewed_at IS NOT NULL))
         ORDER BY n.created_at DESC
         LIMIT $2
        """,
        int(user_id), int(limit),
    )
    return [
        {
            "id":         int(r["id"]),
            "kind":       r["kind"],
            "title":      r["title"],
            "body":       r["body"] or "",
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "is_read":    bool(r["is_read"]),
        }
        for r in rows
    ]


async def unread_count(conn, user_id: int) -> int:
    """Число непрочитанных уведомлений для badge-counter в bell-иконке ЛК.
    Дешёвый COUNT — используется в inbox-preflight (нам не нужен полный
    body если badge = 0).
    """
    row = await conn.fetchrow(
        """
        WITH view_counts AS (
            SELECT notification_id,
                   COUNT(*) AS total_views,
                   COUNT(DISTINCT user_id) AS unique_users
              FROM notification_views
             GROUP BY notification_id
        )
        SELECT COUNT(*) AS cnt
          FROM notifications n
          LEFT JOIN notification_views v
                 ON v.notification_id = n.id AND v.user_id = $1
          LEFT JOIN view_counts vc ON vc.notification_id = n.id
         WHERE n.is_active = TRUE
           AND (n.expires_at IS NULL OR n.expires_at > NOW())
           AND v.viewed_at IS NULL
           AND (n.kind = 'personal' AND n.target_user_id = $1
                OR n.kind IN ('ad','info')
                   AND (n.max_views IS NULL
                        OR COALESCE(vc.total_views, 0) < n.max_views)
                   AND (n.max_unique_users IS NULL
                        OR COALESCE(vc.unique_users, 0) < n.max_unique_users))
        """,
        int(user_id),
    )
    return int(row["cnt"] or 0) if row else 0


async def mark_viewed(conn, user_id: int, notification_id: int) -> None:
    """Первое открытие уведомления юзером — INSERT в notification_views
    (UNIQUE не даёт создать дубль, второе открытие — no-op). Инкремент
    total_views / unique_users идёт автоматически через COUNT в inbox.
    """
    await conn.execute(
        """INSERT INTO notification_views (notification_id, user_id)
           VALUES ($1, $2)
           ON CONFLICT DO NOTHING""",
        int(notification_id), int(user_id),
    )


async def mark_dismissed(conn, user_id: int, notification_id: int) -> None:
    """«Закрыть» — юзер больше не хочет видеть этот item. Пишем
    dismissed_at; при повторном заходе inbox не отдаст."""
    await conn.execute(
        """INSERT INTO notification_views (notification_id, user_id, viewed_at, dismissed_at)
           VALUES ($1, $2, NOW(), NOW())
           ON CONFLICT (notification_id, user_id)
           DO UPDATE SET dismissed_at = COALESCE(notification_views.dismissed_at, NOW())""",
        int(notification_id), int(user_id),
    )


async def dismiss_all(conn, user_id: int) -> int:
    """«Прочитать всё» — для bell-dropdown. Помечает все текущие
    непрочитанные как dismissed. Возвращает число задетых уведомлений."""
    row = await conn.fetchrow(
        """
        WITH candidates AS (
            SELECT n.id
              FROM notifications n
              LEFT JOIN notification_views v
                     ON v.notification_id = n.id AND v.user_id = $1
             WHERE n.is_active = TRUE
               AND (n.expires_at IS NULL OR n.expires_at > NOW())
               AND (v.viewed_at IS NULL OR v.dismissed_at IS NULL)
               AND (n.kind = 'personal' AND n.target_user_id = $1
                    OR n.kind IN ('ad','info'))
        ),
        upserted AS (
            INSERT INTO notification_views (notification_id, user_id, viewed_at, dismissed_at)
            SELECT c.id, $1, NOW(), NOW() FROM candidates c
            ON CONFLICT (notification_id, user_id)
            DO UPDATE SET dismissed_at = COALESCE(notification_views.dismissed_at, NOW())
            RETURNING 1
        )
        SELECT COUNT(*) AS n FROM upserted
        """,
        int(user_id),
    )
    return int(row["n"] or 0) if row else 0


# ─────────────── Админ API (CRUD + stats) ───────────────
async def list_all(conn, limit: int = 100) -> list[dict]:
    """Все уведомления для админ-вкладки. С аггрегатом views/unique_users."""
    rows = await conn.fetch(
        """SELECT n.id, n.kind, n.title, n.body,
                  n.target_user_id, n.max_views, n.max_unique_users,
                  n.expires_at, n.is_active, n.created_at, n.created_by,
                  COALESCE(vc.total_views, 0)   AS views,
                  COALESCE(vc.unique_users, 0)  AS unique_users
             FROM notifications n
             LEFT JOIN (
                 SELECT notification_id,
                        COUNT(*)                AS total_views,
                        COUNT(DISTINCT user_id) AS unique_users
                   FROM notification_views
                  GROUP BY notification_id
             ) vc ON vc.notification_id = n.id
            ORDER BY n.created_at DESC
            LIMIT $1""",
        int(limit),
    )
    return [
        {
            "id":               int(r["id"]),
            "kind":             r["kind"],
            "title":            r["title"],
            "body":             r["body"] or "",
            "target_user_id":   int(r["target_user_id"]) if r["target_user_id"] else None,
            "max_views":        int(r["max_views"]) if r["max_views"] else None,
            "max_unique_users": int(r["max_unique_users"]) if r["max_unique_users"] else None,
            "expires_at":       r["expires_at"].isoformat() if r["expires_at"] else None,
            "is_active":        bool(r["is_active"]),
            "created_at":       r["created_at"].isoformat() if r["created_at"] else None,
            "created_by":       r["created_by"],
            "views":            int(r["views"]),
            "unique_users":     int(r["unique_users"]),
        }
        for r in rows
    ]


async def create(conn, *, kind: str, title: str, body: str = "",
                 target_user_id: int | None = None,
                 max_views: int | None = None,
                 max_unique_users: int | None = None,
                 expires_at: datetime | None = None,
                 created_by: str = "admin") -> int:
    """Создать новое уведомление. Возвращает id.

    Валидация:
      • kind ∈ {'ad','info','personal'} — enforced CHECK constraint.
      • kind='personal' → target_user_id обязателен (CHECK).
      • kind ∈ {'ad','info'} → target_user_id очищаем (админ мог не сбросить).
    """
    if kind not in ("ad", "info", "personal"):
        raise ValueError(f"unknown kind: {kind!r}")
    title = (title or "").strip()
    if not title:
        raise ValueError("title обязателен")
    if kind != "personal":
        target_user_id = None
    if kind == "personal" and not target_user_id:
        raise ValueError("для personal нужен target_user_id")
    row_id = await conn.fetchval(
        """INSERT INTO notifications
              (kind, title, body, target_user_id,
               max_views, max_unique_users, expires_at, created_by)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
           RETURNING id""",
        kind, title, body or "", target_user_id,
        max_views, max_unique_users, expires_at, created_by,
    )
    return int(row_id)


async def toggle_active(conn, notification_id: int) -> bool:
    """Переключить is_active. Возвращает новое значение."""
    return bool(await conn.fetchval(
        """UPDATE notifications SET is_active = NOT is_active
           WHERE id = $1 RETURNING is_active""",
        int(notification_id),
    ))


async def delete(conn, notification_id: int) -> None:
    """Удалить уведомление вместе со всеми его просмотрами (CASCADE)."""
    await conn.execute("DELETE FROM notifications WHERE id = $1",
                       int(notification_id))


async def get_stats(conn, notification_id: int) -> dict[str, Any]:
    """Расширенная статистика для админа: views / unique / dismissed."""
    row = await conn.fetchrow(
        """SELECT n.id, n.kind, n.title,
                  n.max_views, n.max_unique_users, n.expires_at, n.is_active,
                  COALESCE(v.views, 0)         AS views,
                  COALESCE(v.unique_users, 0)  AS unique_users,
                  COALESCE(v.dismissed, 0)     AS dismissed
             FROM notifications n
             LEFT JOIN (
                 SELECT notification_id,
                        COUNT(*)                              AS views,
                        COUNT(DISTINCT user_id)               AS unique_users,
                        COUNT(*) FILTER (WHERE dismissed_at IS NOT NULL) AS dismissed
                   FROM notification_views
                  GROUP BY notification_id
             ) v ON v.notification_id = n.id
            WHERE n.id = $1""",
        int(notification_id),
    )
    if not row:
        return {}
    return {
        "id":               int(row["id"]),
        "kind":             row["kind"],
        "title":            row["title"],
        "max_views":        int(row["max_views"]) if row["max_views"] else None,
        "max_unique_users": int(row["max_unique_users"]) if row["max_unique_users"] else None,
        "expires_at":       row["expires_at"].isoformat() if row["expires_at"] else None,
        "is_active":        bool(row["is_active"]),
        "views":            int(row["views"]),
        "unique_users":     int(row["unique_users"]),
        "dismissed":        int(row["dismissed"]),
    }


# ─────────────── Хелперы для интеграции (П.2) ───────────────
async def create_personal(conn, user_id: int, title: str, body: str = "",
                          *, dedup_key: str | None = None,
                          expires_at: datetime | None = None) -> int | None:
    """Создать personal-уведомление для юзера. dedup_key — если задан,
    ищем среди уже существующих активных уведомлений этого юзера с тем же
    title (используется как ключ), и создаём только если нет. Возвращает
    id или None если дубликат уже был.

    Используется notify_balance.py и другими продюсерами уведомлений чтобы
    не спамить юзера при повторном срабатывании триггера в тот же день.
    """
    if dedup_key:
        existing = await conn.fetchval(
            """SELECT id FROM notifications
                WHERE kind = 'personal' AND target_user_id = $1
                  AND title = $2 AND is_active = TRUE
                  AND (expires_at IS NULL OR expires_at > NOW())
                LIMIT 1""",
            int(user_id), dedup_key,
        )
        if existing:
            return None
    return await create(
        conn, kind="personal", title=title, body=body,
        target_user_id=int(user_id), expires_at=expires_at,
        created_by="system",
    )


async def list_public_ads(conn, limit: int = 5) -> list[dict]:
    """П.6-5: активные объявления (kind='ad') для гостей и неавторизованных.
    Показываем баннером сверху лендинга. Quota (max_views/max_unique_users)
    завязана на authenticated user_id — для гостей игнорируем, иначе
    невозможно показывать баннер посетителям без логина.
    Фильтр только по is_active + expires_at.

    Guest dismiss хранится в localStorage браузера, не в БД (мы не хотим
    трекать анонимных пользователей). Возвращаем компактные поля — id,
    title, body — этого хватает для баннера.
    """
    rows = await conn.fetch(
        """SELECT id, title, body, created_at
             FROM notifications
            WHERE kind = 'ad'
              AND is_active = TRUE
              AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY created_at DESC
            LIMIT $1""",
        int(limit),
    )
    return [
        {
            "id":    int(r["id"]),
            "title": r["title"],
            "body":  r["body"] or "",
        }
        for r in rows
    ]


async def notify_nudge_inapp(conn, user_id: int, kind: str,
                             title: str, body: str) -> int | None:
    """Параллельный in-app колокольчик для nudge (has_balance/no_balance/
    stopped). dedup_key = title — заголовок совпадает у одного kind в одном
    14-дневном слоте, поэтому повторный вызов noop; при переходе в новый
    слот заголовок формально тот же, но `dedup_key` в create_personal сверяет
    ТОЛЬКО активные (не expired) — старое уведомление истечёт через
    expires_at ниже, новое создастся. Fail-soft: пуш в TG/email уже ушёл.

    kind передаётся для отладки/логов; сам дедуп идёт по title."""
    return await create_personal(
        conn, user_id, title=title, body=body,
        dedup_key=title,
        # nudge живёт ~14 дней (следующий слот — новое уведомление создастся).
        # Naive UTC — колонка notifications.expires_at объявлена TIMESTAMP
        # (не TIMESTAMPTZ), asyncpg отвергает aware datetime в такой колонке.
        expires_at=_naive_utc_now() + timedelta(days=14),
    )


async def notify_balance_low_inapp(conn, user_id: int, days_left: int,
                                    balance: float) -> int | None:
    """Кросс-функция с П.2: параллельно с TG/email push (notifications.
    notify_balance_low) заводим personal-уведомление в ЛК с dedup_key
    вида 'balance_low_1d' — юзер увидит колокольчик даже если TG отключен
    и промо-email заблокированы флагом ENABLE_PROMO_EMAILS.

    Text короткий (в ЛК полный кабинет и так виден); повторный вызов в
    тот же день noop через dedup_key.
    """
    kinds = {7: "🕐 До конца подписки 7 дней",
             3: "⚠️ До конца подписки 3 дня",
             1: "🚨 Подписка закончится завтра",
             0: "❌ Подписка остановлена"}
    title = kinds.get(days_left)
    if not title:
        return None
    body = (f"Остаток: {balance:.2f}₽. "
            f"Пополните баланс через кнопку «Пополнить» выше.")
    return await create_personal(
        conn, user_id, title=title, body=body,
        dedup_key=title,  # заголовок сам служит ключом дедупа
    )
