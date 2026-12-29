"""Ежедневное списание баланса.

Логика Sprint 5 (partial billing, fix бага uid=63):
  1. Для каждого юзера считаем НЕ-paused устройства, сортируем по created_at ASC.
  2. Cumulative sum цен от старейшего к новейшему. Первое устройство где
     cumsum > (balance_main + balance_bonus) — оно и все более новые
     приостанавливаются (is_paused=TRUE). Старые (что помещаются) остаются.
  3. Три категории юзеров:
     • full_charged — все устройства помещаются, списываем как раньше.
     • partial_charged — часть помещается, часть приостановлена. Списание
       за активные, is_paused=TRUE для приостановленных, транзакции:
       «Списание за день (частично)» + per-device «Устройство приостановлено».
     • stopped — даже старейшее не помещается. subscription_stopped=TRUE,
       все устройства отключаются через stop_subscription_xray_disable
       (как раньше), запись «Подписка остановлена».
  4. Всё одним SQL (CTE), кроме HTTP-вызовов bulkDisable в панели.

Race-safety: как раньше — row-lock per-UPDATE, user-операции ждут коммита.

Запуск: sudo systemctl start sihabilling.service (cron 00:00).
"""

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import logging
from datetime import datetime

from core import config

from core import db


configure_logging(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("billing")


def fit_device_count(prices, budget) -> int:
    """Сколько устройств (в порядке ОТ СТАРЫХ К НОВЫМ) помещается в budget по
    cumulative-sum их цен. Первые N устройств активны, остальные —
    приостанавливаются (partial billing). Единый источник правила: та же
    логика в SQL (device_cumsum/device_action в _BULK_BILLING_SQL) и в
    users_store.maybe_resume_subscription. Держать синхронно.

    Примеры (4 устройства по 3.33):
      budget 13.32 → 4 (хватает на все)
      budget 10.0  → 3 (9.99 ≤ 10, 13.32 > 10 → 4-е на паузу)
      budget 3.33  → 1
      budget 0.01  → 0 (полный стоп)
    """
    cum = 0.0
    n = 0
    for p in prices:
        cum += float(p)
        # Округление до копеек — чтобы 3.33*3=9.99 не превратилось в
        # 9.990000001 > 10 из-за float, и наоборот. Совпадает с ROUND в SQL.
        if round(cum, 2) <= round(float(budget), 2):
            n += 1
        else:
            break
    return n


def partition_devices_by_budget(devices, budget):
    """Делит устройства (в порядке от старых к новым) на (fit, nofit) по
    cumulative-fit. `devices` — список (device_id, price); ВАЖНО: id
    возвращается КАК ЕСТЬ, без приведения типа — devices.id это VARCHAR(36)
    UUID, а не int (регрессия: раньше был int(d["id"]) → крэш на UUID).

    Возвращает (fit_ids, nofit_ids) сохраняя исходный тип id.

    Используется в users_store.maybe_resume_subscription. То же правило,
    что fit_device_count и SQL _BULK_BILLING_SQL.
    """
    prices = [p for _id, p in devices]
    n_fit = fit_device_count(prices, budget)
    fit_ids = [devices[i][0] for i in range(n_fit)]
    nofit_ids = [devices[i][0] for i in range(n_fit, len(devices))]
    return fit_ids, nofit_ids


def resume_billable(devs):
    """Устройства-кандидаты на АВТО-возобновление пополнением (maybe_resume_
    subscription). Исключаем МЕСЯЧНЫЕ (`billing_period='month'` — СВОБОДА/обход):
    их жизненным циклом рулит `sihabypass` (renew списывает МЕСЯЦ по сетке +
    ставит `expires_at` + переставляет квоту на ноде), а подневный resume-on-topup
    у них `price_per_day=0` → в cumulative-fit они «влезают» в любой бюджет и
    воскресали БЕСПЛАТНО (истёкшее месячное устройство возвращалось с паузы на
    любое пополнение, без оплаты месяца и с пробной квотой — боевой баг окт-2026).
    Подневный биллинг их так же исключает (`_BULK_BILLING_SQL`) — тут зеркалим.

    `devs` — строки с ключом `billing_period` (NULL→'day'). Чистая (тест=бой)."""
    return [d for d in devs if str(d.get("billing_period") or "day") != "month"]


def drop_prepaid_on_resume(devs, now):
    """Убирает ПРЕДОПЛАЧЕННЫЕ устройства (пробный доступ / промо / подарок) из
    кандидатов на авто-возобновление пополнением (maybe_resume_subscription).

    Предоплаченное = `expires_at` в БУДУЩЕМ (expires_at > now): устройство активно
    и УЖЕ оплачено (бесплатно) до срока, поэтому пополнение НЕ должно списывать за
    него pro-rata и не должно его паузить — баланс юзера остаётся на месте до конца
    триала. Боевой баг окт-2026: клиент с пробным устройством пополнял баланс → с
    него СРАЗУ списывалось (триал «становился платным»). Это зеркало prepaid-гейта
    подневного биллинга (`_BULK_BILLING_SQL`: `expires_at IS NULL OR expires_at <=
    NOW()`) — держать синхронно.

    `expires_at`=NULL → обычное (подневное) устройство, НЕ предоплачено → остаётся.
    `devs` — строки с ключом `expires_at` (datetime|None). `now` — tz-aware datetime.
    Чистая (тест=бой)."""
    out = []
    for d in devs:
        exp = d.get("expires_at")
        if exp is not None:
            # БД может отдать naive timestamp — трактуем в той же зоне, что now (UTC).
            if getattr(exp, "tzinfo", None) is None and now.tzinfo is not None:
                exp = exp.replace(tzinfo=now.tzinfo)
            try:
                if exp > now:
                    continue  # предоплачено, активно до срока — не трогаем
            except TypeError:
                pass          # несравнимые типы → fail-open (как раньше)
        out.append(d)
    return out


def devices_to_charge_on_resume(was_stopped: bool, fit_ids, resumed_ids):
    """Кого списать pro-rata за остаток дня при восстановлении подписки
    (maybe_resume_subscription, после пополнения). Правило (тест=бой):

      • ГЛОБАЛЬНЫЙ стоп (`subscription_stopped=TRUE`): вся подписка была
        неактивна → списываем ВСЕ поместившиеся в бюджет устройства (fit_ids),
        которые сейчас становятся активными. Раньше тут была «поблажка» —
        не списывали ничего (остаток дня бесплатно), убрана.
      • partial (subscription_stopped=FALSE, часть устройств is_paused): как и
        было — только те, что реально вышли из per-device паузы (resumed_ids).

    В обоих случаях список уже отфильтрован по auto_renew=TRUE выше по стеку
    (устройства с выключенным автопродлением сюда не попадают — их не трогаем).
    Ретро-списаний за прошлые дни нет: pro-rata считается только за остаток
    ТЕКУЩЕГО дня. Порядок сохраняется, дубли убираются."""
    src = list(fit_ids) if was_stopped else list(resumed_ids)
    seen: set = set()
    out = []
    for i in src:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def device_billing_action(auto_renew: bool, is_paused: bool,
                          cumsum: float, total: float,
                          delete_on_expiry: bool = False,
                          expires_in_future: bool = False) -> str:
    """Действие биллинга для устройства — зеркало правила в `_BULK_BILLING_SQL`
    (как `fit_device_count` зеркалит cumsum-fit). Держать синхронно с SQL.
      • 'skip_paused'   — уже на паузе (в биллинг не попадает);
      • 'skip_prepaid'  — предоплачено/промо/триал (БУДУЩИЙ expires_at) → подневной
        прогон НЕ трогает ни списанием, ни паузой, пока срок активен (баг окт-2026:
        промо на 3 дня с auto_renew=FALSE паузился в первый 00:00 — norenew_off не
        проверял expires_at, хотя device_price проверял → рассинхрон);
      • 'delete_expiry' — активная, помечена на удаление (delete_on_expiry) → дожила
        оплаченный день → УДАЛЯЕМ (не паузим; run_billing зовёт delete_device);
      • 'off_norenew'   — автопродление ВЫКЛ → выключаем этим биллингом (не списываем;
        из бюджета исключено, CTE norenew_off);
      • 'keep'          — помещается в бюджет (cumsum ≤ total) → списываем;
      • 'pause'         — не помещается → funds-пауза.
    Порядок: пауза → предоплата (срок не кончился — ни списания, ни удаления, ни паузы) →
    удаление по истечении → off_norenew → keep/pause. cumsum/total — ТОЛЬКО по
    auto_renew=TRUE активным непредоплаченным."""
    if is_paused:
        return "skip_paused"
    if expires_in_future:
        return "skip_prepaid"
    if delete_on_expiry:
        return "delete_expiry"
    if not auto_renew:
        return "off_norenew"
    return "keep" if round(cumsum, 2) <= round(total, 2) else "pause"


def pause_flush_ids(newly_paused, norenew_off, stopped_device_ids) -> list[str]:
    """Чистая: множество device-id, кэш ответа /sub которых надо сбросить после
    прогона биллинга. Иначе при длинном TTL кэша клиент продолжал бы получать
    рабочую конфигурацию из кэша до истечения TTL, хотя устройство уже на
    паузе/стопе (revenue-утечка). Объединяет впервые приостановленные
    (`newly_paused`) + отключённые автопродлением (`norenew_off`) + устройства
    впервые остановленных юзеров (`stopped_device_ids`, резолвятся вызывающим по
    user_id). Дедуп с сохранением порядка, нормализация к str, пустые выкинуты.
    Тест=бой (`tests/test_billing_cache_flush.py`)."""
    out: list[str] = []
    seen: set[str] = set()
    for src in (newly_paused, norenew_off, stopped_device_ids):
        for d in (src or []):
            if d is None:
                continue                      # None → str(None)=='None' (мусор) — выкидываем
            s = str(d).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


# _BULK_BILLING_SQL v2 — partial billing.
#
# Параметры:
#   $1 — config.PRICE_PER_DEVICE (fallback если у device нет plan_id)
#
# Ключевые CTE:
#   device_price   — все не-paused устройства всех активных юзеров, с ценой.
#   device_cumsum  — cumulative sum цен от старейшего к новейшему.
#   device_action  — 'keep' если cumsum <= balance, иначе 'pause'.
#   user_summary   — per-user агрегация keep/pause counts, keep_cost,
#                    keep_device_ids, pause_device_ids.
#   charged        — UPDATE users для keep_count>0 (списание за keep_cost).
#   skipped        — юзеры где keep_count=0 (полный stop).
#   stopped_marked — UPDATE users для skipped, только для впервые stopped.
#   paused_devices — UPDATE devices SET is_paused=TRUE (только для впервые).
#   inserted_charged / inserted_items — транзакция и детализация списания.
#   inserted_paused — per-device «Устройство приостановлено» (amount=0).
#   inserted_skipped — «Подписка остановлена» для newly stopped.
_BULK_BILLING_SQL = """
WITH device_price AS (
    SELECT
        u.user_id,
        (u.balance_main + u.balance_bonus)::numeric AS total,
        u.balance_main::numeric AS bm,
        u.balance_bonus::numeric AS bb,
        d.id AS device_id,
        COALESCE(p.price_per_day, $1::numeric) AS price,
        ROW_NUMBER() OVER (
            PARTITION BY u.user_id
            ORDER BY d.created_at ASC, d.id ASC
        ) AS rn_old_first
    FROM users u
    JOIN devices d ON d.user_id = u.user_id
    LEFT JOIN plans p ON p.id = d.plan_id
    WHERE COALESCE(u.is_deleted, FALSE) = FALSE
      -- Заморозка по спору (Platega Disputed): пока спор идёт, НЕ списываем с
      -- юзера (VPN всё равно off через /sub). На разморозке биллинг возобновится.
      AND COALESCE(u.is_frozen, FALSE) = FALSE
      AND COALESCE(d.is_paused, FALSE) = FALSE
      -- auto_renew=FALSE устройства НЕ конкурируют за бюджет и не списываются
      -- (их выключает CTE norenew_off ниже). См. F3 автопродление.
      AND COALESCE(d.auto_renew, TRUE) = TRUE
      -- Phase 5: месячные/обход-тарифы (plans.billing_period='month') НЕ входят в
      -- подневное списание — у них отдельная месячная ветка биллинга. Паритет:
      -- у всех текущих планов billing_period='day' (дефолт миграции), поэтому
      -- поведение прод-биллинга не меняется, пока не заведён месячный тариф.
      AND COALESCE(p.billing_period, 'day') = 'day'
      -- DEBUG-ключи (админ-проверка выдачи /sub) не биллятся вообще.
      AND COALESCE(d.is_debug, FALSE) = FALSE
      -- Ленивая активация: pending-подписка (activated_at IS NULL — создана, но ещё
      -- не оплачена; списание при первом /sub) НЕ биллится. При флаге OFF все
      -- устройства activated_at NOT NULL (бэкофилл в migrate) → поведение прода
      -- не меняется.
      AND d.activated_at IS NOT NULL
      -- Партнёрка: бесплатный/пробный период. Устройство с БУДУЩИМ expires_at
      -- предоплачено (пробный доступ / партнёрский промокод) → НЕ списываем, пока
      -- срок активен. После expires_at (<=NOW) устройство САМО входит в биллинг:
      -- есть баланс → списывается (триал стал платным), нет → пауза. У обычных
      -- подневных устройств expires_at=NULL, поэтому их это не затрагивает.
      AND (d.expires_at IS NULL OR d.expires_at <= NOW())
      -- БОНУС/пробные (is_bonus) — биллинг их НЕ трогает вообще (ни списание, ни пауза).
      -- Жизненным циклом бонуса рулит ТОЛЬКО почасовой sihabonus (bonus_lifecycle):
      -- в час истечения конвертит в тариф-приёмник (хватает баланса) либо отключает.
      -- Конверсия-бэкстоп `convert_expired_bonus_devices` выше по run_billing снимает
      -- is_bonus у истёкших ДО этого CTE, так что сюда попадают уже обычные устройства;
      -- гейт — страховка, чтобы ещё-бонусное не списалось как обычное при сбое sihabonus.
      AND NOT COALESCE(d.is_bonus, FALSE)
),
device_cumsum AS (
    SELECT dp.*,
           SUM(dp.price) OVER (
               PARTITION BY dp.user_id
               ORDER BY dp.rn_old_first
               ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
           ) AS cumsum
    FROM device_price dp
),
device_action AS (
    SELECT dc.*,
           CASE WHEN dc.cumsum <= dc.total THEN 'keep' ELSE 'pause' END AS action
    FROM device_cumsum dc
),
user_summary AS (
    SELECT
        da.user_id,
        MAX(da.bm)  AS bm,
        MAX(da.bb)  AS bb,
        MAX(da.total) AS total,
        COUNT(*) AS device_count,
        COUNT(*) FILTER (WHERE da.action = 'keep')  AS keep_count,
        COUNT(*) FILTER (WHERE da.action = 'pause') AS pause_count,
        COALESCE(SUM(da.price) FILTER (WHERE da.action = 'keep'), 0::numeric) AS keep_cost,
        COALESCE(array_agg(da.device_id) FILTER (WHERE da.action = 'pause'), ARRAY[]::text[]) AS pause_device_ids,
        COALESCE(array_agg(da.device_id) FILTER (WHERE da.action = 'keep'),  ARRAY[]::text[]) AS keep_device_ids
    FROM device_action da
    GROUP BY da.user_id
),
charged AS (
    -- keep_count > 0 → списываем за keep_cost, subscription_stopped=FALSE.
    -- expires_at считается по остатку/keep_cost.
    UPDATE users u
    SET
        balance_main = CASE
            WHEN us.bm >= us.keep_cost THEN ROUND(us.bm - us.keep_cost, 2)
            ELSE 0::numeric
        END,
        balance_bonus = CASE
            WHEN us.bm >= us.keep_cost THEN us.bb
            ELSE ROUND(us.bb - (us.keep_cost - us.bm), 2)
        END,
        subscription_stopped = FALSE,
        subscription_stopped_at = NULL,
        subscription_expires_at = NOW() + (
            ((us.total - us.keep_cost)::numeric / NULLIF(us.keep_cost, 0)) * interval '1 day'
        )
    FROM user_summary us
    WHERE u.user_id = us.user_id AND us.keep_count > 0
    RETURNING
        u.user_id,
        us.bm AS old_bm,
        us.keep_cost,
        us.keep_count,
        us.pause_count,
        us.device_count,
        us.pause_device_ids,
        us.keep_device_ids
),
skipped AS (
    SELECT us.user_id, us.total AS old_total, us.device_count
    FROM user_summary us
    WHERE us.keep_count = 0
),
stopped_marked AS (
    UPDATE users u
    SET subscription_stopped = TRUE,
        subscription_stopped_at = NOW(),
        subscription_expires_at = NULL
    FROM skipped s
    WHERE u.user_id = s.user_id
      AND COALESCE(u.subscription_stopped, FALSE) = FALSE
    RETURNING u.user_id
),
paused_devices AS (
    -- Только впервые приостанавливаемые. Уже is_paused=TRUE отсеиваем
    -- (они и не попали в device_price, но защита от edge-случая гонки).
    UPDATE devices d
    SET is_paused = TRUE, paused_at = NOW()
    FROM charged c
    WHERE d.id = ANY(c.pause_device_ids)
      AND COALESCE(d.is_paused, FALSE) = FALSE
    RETURNING d.id AS device_id, d.user_id
),
inserted_charged AS (
    -- A.1: spent_from_main/bonus — то же разложение, что в описании (main-first):
    -- main = LEAST(bm, cost), bonus = GREATEST(cost - bm, 0). Формула совпадает с
    -- пуре-хелпером users_store.split_charge (тест=бой на чистой версии).
    INSERT INTO transactions (user_id, type, title, description, amount, amount_num,
                              spent_from_main, spent_from_bonus)
    SELECT
        c.user_id,
        'expense',
        CASE WHEN c.pause_count > 0
             THEN 'Списание за день (частично)'
             ELSE 'Списание за день'
        END,
        c.keep_count || ' устр. активно из ' || c.device_count ||
            ', тариф ' || c.keep_cost || '₽/день (основной −' ||
            LEAST(c.old_bm, c.keep_cost) || '₽, бонусный −' ||
            GREATEST(c.keep_cost - c.old_bm, 0::numeric) || '₽)',
        '-' || c.keep_cost || '₽',
        -c.keep_cost,
        LEAST(c.old_bm, c.keep_cost),
        GREATEST(c.keep_cost - c.old_bm, 0::numeric)
    FROM charged c
    WHERE c.keep_cost > 0
    RETURNING id AS txn_id, user_id
),
inserted_items AS (
    -- Детализация — только по keep-устройствам этого юзера.
    INSERT INTO transaction_items
        (transaction_id, device_id, device_short, device_name,
         plan_id, plan_name, price_per_day)
    SELECT
        ic.txn_id,
        d.id,
        d.device_short,
        d.name,
        d.plan_id,
        p.name,
        COALESCE(p.price_per_day, $1::numeric)
    FROM inserted_charged ic
    JOIN charged c ON c.user_id = ic.user_id
    JOIN devices d ON d.id = ANY(c.keep_device_ids)
    LEFT JOIN plans p ON p.id = d.plan_id
    RETURNING transaction_id
),
paused_agg AS (
    -- Агрегируем впервые приостановленные устройства ПО ЮЗЕРУ → одна запись
    -- истории на пользователя (а не по одной на устройство). Детализация —
    -- в transaction_items (inserted_paused_items ниже).
    SELECT pd.user_id, COUNT(*) AS cnt,
           COALESCE(array_agg(pd.device_id), ARRAY[]::text[]) AS dev_ids
    FROM paused_devices pd
    GROUP BY pd.user_id
),
inserted_paused AS (
    INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
    SELECT
        pa.user_id,
        'expense',
        CASE WHEN pa.cnt = 1 THEN 'Подписка приостановлена'
             ELSE 'Подписки приостановлены (' || pa.cnt || ')' END,
        'На балансе недостаточно средств, чтобы оплатить все подписки. ' ||
            'Пополните счёт — подписки автоматически возобновят работу.',
        '0₽',
        0::numeric
    FROM paused_agg pa
    RETURNING id AS txn_id, user_id
),
inserted_paused_items AS (
    INSERT INTO transaction_items
        (transaction_id, device_id, device_short, device_name,
         plan_id, plan_name, price_per_day, amount_num)
    SELECT
        ip.txn_id, d.id, d.device_short, d.name,
        d.plan_id, p.name, COALESCE(p.price_per_day, $1::numeric), 0::numeric
    FROM inserted_paused ip
    JOIN paused_agg pa ON pa.user_id = ip.user_id
    JOIN devices d ON d.id = ANY(pa.dev_ids)
    LEFT JOIN plans p ON p.id = d.plan_id
    RETURNING transaction_id
),
inserted_skipped AS (
    -- Только для впервые stopped (JOIN на stopped_marked).
    INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
    SELECT
        s.user_id,
        'expense',
        'Подписка остановлена',
        'Недостаточно средств даже на самую старую подписку (было ' ||
            s.old_total || '₽). Остаток сохранён.',
        '0₽',
        0::numeric
    FROM skipped s
    JOIN stopped_marked sm ON sm.user_id = s.user_id
    RETURNING user_id
),
norenew_off AS (
    -- Автопродление ВЫКЛ у активного устройства → выключаем этим биллингом
    -- (не продлеваем на след. день, НЕ списываем). Отдельно от funds-паузы:
    -- maybe_resume НЕ авто-возобновит их (только тумблер set_auto_renew).
    -- delete_on_expiry=TRUE ИСКЛЮЧены: такие (помеченные «Удалить») не паузим, а
    -- УДАЛЯЕМ после прогона (run_billing → delete_device). Без исключения их бы
    -- запаузило здесь, и delete_device потом не нашёл бы их как активные.
    UPDATE devices d
    SET is_paused = TRUE, paused_at = NOW()
    FROM users u
    WHERE d.user_id = u.user_id
      AND COALESCE(u.is_deleted, FALSE) = FALSE
      AND COALESCE(d.is_paused, FALSE) = FALSE
      AND COALESCE(d.auto_renew, TRUE) = FALSE
      AND COALESCE(d.delete_on_expiry, FALSE) = FALSE
      -- ТЕ ЖЕ гейты, что в device_price (иначе рассинхрон!): выключаем ТОЛЬКО
      -- реально дошедшие до конца периода ПОДНЕВНЫЕ. НЕ трогаем:
      --  • предоплаченные/промо/триал с БУДУЩИМ expires_at — баг окт-2026: промо
      --    на 3 дня с auto_renew=FALSE паузился в ПЕРВЫЙ же 00:00, хотя оплачен/бесплатен
      --    ещё 3 дня (device_price их не брал, а norenew_off брал → рассинхрон);
      --  • pending (не активирован), бонус (ведёт sihabonus), debug-ключи;
      --  • месячные (их ведёт sihabypass, не подневной прогон).
      AND (d.expires_at IS NULL OR d.expires_at <= NOW())
      AND d.activated_at IS NOT NULL
      AND NOT COALESCE(d.is_bonus, FALSE)
      AND COALESCE(d.is_debug, FALSE) = FALSE
      AND COALESCE((SELECT p.billing_period FROM plans p WHERE p.id = d.plan_id),
                   'day') = 'day'
    RETURNING d.id AS device_id, d.user_id, d.device_short
),
inserted_norenew AS (
    INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
    SELECT
        nr.user_id, 'expense', 'Устройство отключено',
        'Устройство ' || COALESCE(nr.device_short, '') ||
            ' отключено — автопродление выключено.',
        '0₽', 0::numeric
    FROM norenew_off nr
    RETURNING user_id
)
SELECT
    (SELECT COUNT(*) FROM charged WHERE pause_count = 0)  AS full_charged_count,
    (SELECT COUNT(*) FROM charged WHERE pause_count > 0)  AS partial_charged_count,
    (SELECT COUNT(*) FROM skipped) AS stopped_count,
    (SELECT COUNT(*) FROM inserted_charged) +
    (SELECT COUNT(*) FROM inserted_paused) +
    (SELECT COUNT(*) FROM inserted_skipped) +
    (SELECT COUNT(*) FROM inserted_norenew) AS tx_inserted,
    (SELECT COUNT(*) FROM inserted_items) +
    (SELECT COUNT(*) FROM inserted_paused_items) AS items_inserted,
    (SELECT COALESCE(array_agg(user_id), ARRAY[]::bigint[]) FROM stopped_marked) AS newly_stopped_ids,
    (SELECT COALESCE(array_agg(device_id), ARRAY[]::text[]) FROM paused_devices) AS newly_paused_device_ids,
    (SELECT COALESCE(array_agg(device_id), ARRAY[]::text[]) FROM norenew_off) AS norenew_off_device_ids
"""


# F6 — конверсия бонус-устройств. Истёкшие бонусы (пробный/промо/подарок) переводятся на
# тариф-приёмник (СНИМОК bonus_convert_plan_id, взятый при выдаче), бадж снимается. Далее
# устройство идёт по биллингу приёмника: ПОДНЕВНЫЙ → expires_at=NULL (тот же прогон
# _BULK_BILLING_SQL спишет за день/поставит паузу); МЕСЯЧНЫЙ → expires_at=NOW() (следующий
# sihabypass спишет за месяц или поставит паузу). Приёмник не задан (NULL) → не конвертим
# (устройство само войдёт в биллинг на своём бонус-плане). devices.id — VARCHAR(36) UUID.
_CONVERT_BONUS_SQL = """
UPDATE devices d
   SET plan_id = d.bonus_convert_plan_id,
       is_bonus = FALSE,
       bonus_convert_plan_id = NULL,
       -- Подневный приёмник → expires_at=NULL (сразу входит в подневный биллинг).
       -- Месячный приёмник → expires_at=NOW() (следующий sihabypass спишет за месяц,
       --   или поставит на паузу если нет денег / снят автопродление — monthly_renewal_decision).
       expires_at = CASE WHEN COALESCE(rp.billing_period, 'day') = 'month'
                         THEN NOW() ELSE NULL END,
       plan_changed_at = NOW()
  FROM plans rp
 WHERE rp.id = d.bonus_convert_plan_id
   AND d.is_bonus = TRUE
   AND d.expires_at IS NOT NULL
   AND d.expires_at <= NOW()
   AND d.bonus_convert_plan_id IS NOT NULL
   -- Ленивая активация: НЕ конвертим (и не списываем за приёмник) бонус-подписку,
   -- которую ни разу не активировали первым /sub (activated_at IS NULL). Флаг OFF →
   -- все activated_at NOT NULL → без изменений.
   AND d.activated_at IS NOT NULL
RETURNING d.id, d.plan_id, d.user_id, d.device_short, rp.name AS receiver_name
"""


def bonus_conversion_target(is_bonus, expires_at, now, convert_plan_id):
    """Чистая: на какой тариф конвертировать бонус-устройство (или None — не конвертить).
    Конвертируем ТОЛЬКО когда бонус активен-как-бонус, срок истёк (expires_at<=now) и задан
    приёмник. Зеркало _CONVERT_BONUS_SQL. Тест = бой."""
    if not is_bonus or expires_at is None or convert_plan_id is None:
        return None
    return int(convert_plan_id) if expires_at <= now else None


def bonus_convert_reset_expiry(receiver_billing_period, now):
    """Чистая: какой expires_at ставить бонус-устройству при конверсии в приёмник.
    Подневный приёмник → None (входит в подневный `_BULK_BILLING_SQL`). Месячный → now
    (следующий sihabypass спишет за месяц / поставит на паузу). Зеркало CASE в
    _CONVERT_BONUS_SQL. Тест = бой."""
    return now if str(receiver_billing_period or "day") == "month" else None


async def convert_expired_bonus_devices(conn) -> list[dict]:
    """Истёкшие бонус-устройства → тариф-приёмник (батч-UPDATE, зеркало
    bonus_conversion_target). Возвращает [{id, plan_id}] сконвертированных — для ресинка
    assigned-серверов (приёмник может иметь другие ноды). Caller — внутри транзакции.

    Backstop-путь (обычно конвертит hourly sihabonus): пишем и «переход тарифа» в историю
    (amount-0), чтобы он был виден в ЛК. Списание/пауза приёмника пишутся отдельно —
    _BULK_BILLING_SQL этого же прогона (подневный) / sihabypass (месячный)."""
    from stores import bonus_lifecycle
    rows = await conn.fetch(_CONVERT_BONUS_SQL)
    for r in rows:
        _title, _desc = bonus_lifecycle.bonus_convert_note(
            "convert", r["device_short"], r["receiver_name"])
        await conn.execute(
            "INSERT INTO transactions (user_id, type, title, description) "
            "VALUES ($1, 'action', $2, $3)", int(r["user_id"]), _title, _desc)
    return [{"id": r["id"], "plan_id": int(r["plan_id"])} for r in rows]


async def run_billing():
    started = utc_now()
    log.info("Запуск списания: %s", started.strftime("%d.%m.%Y %H:%M:%S"))

    from stores import users_store

    pool = await db.get_pool()
    async with pool.acquire() as conn:
        # F6: конверсия истёкших бонус-устройств в тариф-приёмник — ДО подневного биллинга,
        # чтобы обнулённый expires_at сразу подхватил обычный биллинг этого же прогона.
        async with conn.transaction():
            converted_bonus = await convert_expired_bonus_devices(conn)
        async with conn.transaction():
            row = await conn.fetchrow(_BULK_BILLING_SQL, config.PRICE_PER_DEVICE)
        newly_stopped = list(row["newly_stopped_ids"]) if row else []
        newly_paused = list(row["newly_paused_device_ids"]) if row else []
        norenew_off = list(row["norenew_off_device_ids"]) if row else []
        # bulkDisable — вне транзакции биллинга (HTTP-вызовы), чтобы длинная
        # сеть не держала open transaction. audit_log писать успевает
        # внутри helper'ов (INSERT ... SELECT, отдельный commit).
        disabled_ops = 0
        paused_ops = 0
        norenew_ops = 0
        paused_by_user: list[tuple[int, int]] = []
        if newly_stopped:
            disabled_ops = await users_store.stop_subscription_xray_disable(
                conn, newly_stopped,
            )
        if newly_paused:
            paused_ops = await users_store.pause_devices_xray_disable(
                conn, newly_paused,
            )
            # Сколько устройств впервые приостановлено у каждого юзера — чтобы
            # послать персональный нотиф (колокольчик+TG+email). devices.id —
            # VARCHAR(36) UUID, поэтому массив ::text[] (НЕ ::bigint[]).
            prows = await conn.fetch(
                """SELECT user_id, COUNT(*)::int AS n
                     FROM devices WHERE id = ANY($1::text[])
                    GROUP BY user_id""",
                newly_paused,
            )
            paused_by_user = [(int(r["user_id"]), int(r["n"])) for r in prows]
        if norenew_off:
            # Автопродление-выкл устройства — bulkDisable в панели (как
            # funds-пауза), но БЕЗ notify_devices_paused (это деланная воля
            # юзера, не событие нехватки средств).
            norenew_ops = await users_store.pause_devices_xray_disable(
                conn, norenew_off,
            )

        # Отложенное удаление: активные ПОДНЕВНЫЕ подписки, помеченные «Удалить»
        # (delete_on_expiry), дожили оплаченный день → удаляем (НЕ паузим). Число за
        # прогон мало (только выбравшие удаление с прошлого биллинга) → поштучно через
        # delete_device (xray-очистка + снапшот трафика + запись истории + maybe_resume).
        # Месячные delete_on_expiry — в sihabypass (по истечении expires_at).
        del_rows = await conn.fetch(
            """SELECT d.id AS device_id, d.user_id
                 FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
                WHERE COALESCE(d.delete_on_expiry, FALSE) = TRUE
                  AND COALESCE(d.is_paused, FALSE) = FALSE
                  AND COALESCE(p.billing_period, 'day') = 'day'
                  -- Удаляем только по ИСТЕЧЕНИИ оплаченного периода: промо/триал с
                  -- будущим expires_at доживает свои дни (как в norenew_off/device_price).
                  AND (d.expires_at IS NULL OR d.expires_at <= NOW())"""
        )
        deleted_expiry = 0
        if del_rows:
            from stores import device_service
            for dr in del_rows:
                try:
                    await device_service.delete_device(
                        conn, int(dr["user_id"]), dr["device_id"])
                    deleted_expiry += 1
                except Exception as e:
                    log.warning("delete_on_expiry fail dev=%s: %s",
                                dr["device_id"], e)

        # Сброс кэша /sub у приостановленных/остановленных/отключённых устройств.
        # Критично при длинном sub_cache TTL: без флаша клиент продолжал бы получать
        # рабочую конфигурацию ИЗ КЭША до истечения TTL, хотя устройство уже на
        # паузе/стопе (revenue-утечка). Лёгкий O(1) invalidate_response (не полный
        # invalidate_device со SCAN'ом applink-ключей — тот дорог батчем). Устройства
        # впервые остановленных юзеров резолвим по user_id (у них /sub гейтится
        # user.subscription_stopped). delete_on_expiry уже флашнут в delete_device.
        try:
            from stores import sub_cache
            _stopped_dev_ids: list[str] = []
            if newly_stopped:
                _sr = await conn.fetch(
                    "SELECT id FROM devices WHERE user_id = ANY($1::bigint[])",
                    newly_stopped)
                _stopped_dev_ids = [r["id"] for r in _sr]
            _flush_ids = pause_flush_ids(newly_paused, norenew_off, _stopped_dev_ids)
            for _did in _flush_ids:
                await sub_cache.invalidate_response(_did)
            if _flush_ids:
                log.info("Биллинг: сброшен кэш /sub у %s устройств", len(_flush_ids))
        except Exception as e:                        # noqa: BLE001 — флаш не критичен
            log.warning("Биллинг: сброс кэша /sub не удался: %s", e)

    # Персональные уведомления о паузе — ВНЕ acquire (сетевые TG/email, свои
    # коннекты внутри notify_personal). Раньше пауза устройств молчала: юзер
    # видел её только в Истории. Fail-soft поштучно. Дедуп push — дата
    # биллинга (одно событие перехода в паузу, не ежедневно: billing.SQL
    # берёт только впервые приостановленные — is_paused был FALSE).
    paused_notified = 0
    if paused_by_user:
        from stores import notifications
        pause_ref = started.strftime("%Y-%m-%d")
        for uid, n_paused in paused_by_user:
            try:
                await notifications.notify_devices_paused(uid, n_paused, pause_ref)
                paused_notified += 1
            except Exception as e:
                log.warning("notify_devices_paused fail uid=%s: %s", uid, e)

    # F6: converted bonus devices сменили тариф → assigned-серверы могут отличаться от
    # нового тарифа-приёмника. Fire-and-forget липкий ресинк по каждому приёмнику (arq).
    if converted_bonus:
        try:
            from core import arq_client
            _rc_plans = {c["plan_id"] for c in converted_bonus}
            for _pid in _rc_plans:
                await arq_client.enqueue("resync_plan_assignments", plan_id=int(_pid))
            log.info("Бонус-конверсия: %s устройств → ресинк %s тариф(ов)-приёмник(ов)",
                     len(converted_bonus), len(_rc_plans))
        except Exception as e:
            log.warning("resync после бонус-конверсии не удался: %s", e)

    elapsed = (utc_now() - started).total_seconds()
    log.info(
        "Итого за %.2fс: full %s, partial %s, stopped %s "
        "(newly stopped %s → xray disable %s pairs, newly paused device %s → xray pause %s pairs, "
        "pause-нотиф юзерам %s, автопродление-выкл %s → xray %s pairs, отложенно удалено %s), "
        "транзакций %s, детализация %s",
        elapsed,
        row["full_charged_count"] if row else 0,
        row["partial_charged_count"] if row else 0,
        row["stopped_count"] if row else 0,
        len(newly_stopped), disabled_ops,
        len(newly_paused), paused_ops,
        paused_notified,
        len(norenew_off), norenew_ops,
        deleted_expiry,
        row["tx_inserted"] if row else 0,
        row["items_inserted"] if row else 0,
    )


async def main():
    try:
        await run_billing()
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
