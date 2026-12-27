"""Партнёрский сейф + вывод USDT + внутренний перевод в ЛК (эпик «Партнёрка»).

Модель денег партнёра (блогера):
  • partner_earnings — 10% с пополнений его рефералов. pending(RUB) → converted(USDT,
    по курсу Rapira, cron M4) | voided(возврат реферала). Только converted = «сейф».
  • partner_withdrawals — дебет сейфа: заявка на внешний вывод USDT (ручная выплата
    админом) ИЛИ внутренний перевод в баланс ЛК (network='internal', сразу paid).

Доступно к выводу (USDT) = Σ converted.amount_usdt
                          − Σ (requested|paid).(amount_usdt + commission_usdt).
  requested/paid держат hold; rejected — hold снят (в сумму не входит). Внутренний
  перевод = строка paid network='internal' (тот же дебет-леджер, комиссия 0).

Вывод: партнёр вводит ГРОСС (сколько списать с сейфа). commission — по сети, платится
из его суммы. net = gross − commission (на руки). Гейт: net>0 И gross ≤ доступно.
Минимума нет (net>0 — единственный порог). Заметка «вручную до N суток».

Внутренний перевод: gross USDT → RUB по курсу API (без комиссии) → balance_main.

Чистые функции (mask_*, withdraw_preview, network_*) — тестируемы без БД.
"""
from __future__ import annotations

import logging
import math

from core import config, db, rapira

log = logging.getLogger(__name__)

# Поддерживаемые сети вывода. memo (тег) обязателен там, где биржи требуют его для
# зачисления (TON). commission — из config (hot-reload, business_settings).
WITHDRAW_NETWORKS = ("TON", "BEP20", "TRC20", "ERC20")
_MEMO_NETWORKS = ("TON",)


class PartnerError(Exception):
    """Ошибка партнёрской операции (code — машинный, msg — юзеру)."""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# ─────────────── Чистые функции ───────────────
def _floor6(x: float) -> float:
    return math.floor(max(0.0, float(x)) * 1_000_000) / 1_000_000


def _mask_middle(s: str) -> str:
    """Показать ПЕРВУЮ и ПОСЛЕДНЮЮ букву, серединку — «•» (до 4). Партнёр узнаёт
    своего реферала (видит начало и конец), но не всё имя целиком.
      len≤1 → как есть; len==2 → «X•» (последнюю не открываем, иначе всё видно);
      len≥3 → «X••Y»."""
    if len(s) <= 1:
        return s
    if len(s) == 2:
        return s[0] + "•"
    return s[0] + "•" * min(len(s) - 2, 4) + s[-1]


def mask_name(name: str | None) -> str:
    """Маскировка имени в истории (партнёр не видит ПДн реферала целиком):
    первая и последняя буква каждого слова + «•» в середине. Пусто → «Пользователь»."""
    name = (name or "").strip()
    if not name:
        return "Пользователь"
    return " ".join(_mask_middle(p) for p in name.split())


def mask_email(email: str | None) -> str:
    """Маскировка email: первый и последний символ локальной части + «•», домен
    целиком. Без '@' → трактуем как имя."""
    email = (email or "").strip()
    if not email:
        return ""
    if "@" not in email:
        return mask_name(email)
    local, domain = email.split("@", 1)
    return f"{_mask_middle(local) if local else '•'}@{domain}"


def mask_identity(name: str | None, email: str | None) -> str:
    """Единая маскированная подпись реферала: email (если есть) иначе имя."""
    if email:
        return mask_email(email)
    return mask_name(name)


def history_item(row: dict) -> dict:
    """Чистое преобразование строки partner_earnings в элемент истории ЛК:
    маскировка реферала + форматирование дат/сумм для двух вкладок («Начисления»
    и «Конвертация») и модалки «Подробнее». row — dict-подобный с ключами id,
    amount_rub, amount_usdt, rate_rub_usdt, state, accrued_at, converted_at,
    ref_name, ref_email; даты — datetime|None. Тестируемо без БД (тест=бой)."""
    accrued = row.get("accrued_at")
    conv = row.get("converted_at")
    net_rub = float(row.get("amount_rub") or 0)
    debt_off = float(row.get("debt_offset_rub") or 0)
    return {
        "id": int(row.get("id") or 0),
        "who": mask_identity(row.get("ref_name"), row.get("ref_email")),
        "amount_rub": net_rub,
        "amount_usdt": float(row.get("amount_usdt") or 0),
        "rate": float(row.get("rate_rub_usdt") or 0),
        "state": row.get("state") or "pending",
        # Сколько из этого начисления ушло на погашение долга (прозрачность).
        "debt_offset": debt_off,
        # Реально заработано с реферала = net + ушедшее в долг. Именно это показываем
        # в «Начислениях» (транзакция = сколько принёс реферал, вне зависимости от того,
        # был ли сейф в минусе). В конвертацию же уходит net (amount_rub).
        "earned_rub": round(net_rub + debt_off, 2),
        "date": accrued.strftime("%d.%m.%Y") if accrued else "",
        "accrued_at": accrued.strftime("%d.%m.%Y %H:%M") if accrued else "",
        "converted_at": conv.strftime("%d.%m.%Y %H:%M") if conv else "",
        # Сортируемые даты (YYYY-MM-DD) для фильтра по периоду в ЛК.
        "ymd": accrued.strftime("%Y-%m-%d") if accrued else "",
        "converted_ymd": conv.strftime("%Y-%m-%d") if conv else "",
    }


def group_conversions(items: list[dict]) -> list[dict]:
    """Группирует converted-начисления (элементы history_item) в ОПЕРАЦИИ
    автоконвертации по паре (время конвертации, курс): один прогон cron
    `partner_convert` конвертит всю пачку одним UPDATE (единый NOW() + курс) →
    одна операция с N входящими транзакциями внутри (как «Детали конвертации» у
    платёжки). Порядок операций = порядок появления во входном списке (вызывающий
    отдаёт converted_at DESC). Чистая (тест=бой)."""
    groups: dict = {}
    order: list = []
    for it in items:
        if it.get("state") != "converted":
            continue
        key = (it.get("converted_at") or "", round(float(it.get("rate") or 0), 6))
        g = groups.get(key)
        if g is None:
            g = {"converted_at": it.get("converted_at") or "",
                 "ymd": it.get("converted_ymd") or "",
                 "rate": float(it.get("rate") or 0),
                 "total_rub": 0.0, "total_gross_rub": 0.0,
                 "total_usdt": 0.0, "count": 0, "txns": []}
            groups[key] = g
            order.append(key)
        net = float(it.get("amount_rub") or 0)
        # gross = чистое начисление + то, что ушло на погашение долга (прозрачность:
        # «пришло gross → сконвертировано net»).
        gross = net + float(it.get("debt_offset") or 0)
        g["total_rub"] += net
        g["total_gross_rub"] += gross
        g["total_usdt"] += float(it.get("amount_usdt") or 0)
        g["count"] += 1
        g["txns"].append({
            "id": int(it.get("id") or 0),
            "who": it.get("who") or "Пользователь",
            "amount_rub": net,
            "gross_rub": round(gross, 2),
            "date": it.get("accrued_at") or it.get("date") or "",
        })
    out = [groups[k] for k in order]
    for g in out:
        g["total_rub"] = round(g["total_rub"], 2)
        g["total_gross_rub"] = round(g["total_gross_rub"], 2)
        g["total_usdt"] = round(g["total_usdt"], 6)
    return out


def withdrawal_item(row: dict) -> dict:
    """Чистое преобразование строки partner_withdrawals в элемент вкладки
    «Выводы» ЛК. internal (перевод в ЛК) — отдельный вид. Тестируемо без БД.

    ⚠ `partner_withdrawals.amount_usdt` хранит НЕТТО (на руки) — так пишет
    `create_withdrawal` (amount_usdt = prev['net']) и так читает `_SQL_AVAILABLE`
    (списание = amount_usdt + commission_usdt). Значит gross = net + comission;
    вычитать комиссию из amount_usdt ЕЩЁ раз нельзя (был баг: 1.4315 − 0.5 = 0.9316,
    двойное вычитание; админка читала amount_usdt как netto и показывала верно)."""
    netw = (row.get("network") or "").strip().upper()
    internal = netw == "INTERNAL"
    created = row.get("created_at")
    paid = row.get("paid_at")
    net_amt = float(row.get("amount_usdt") or 0)          # НЕТТО (на руки)
    commission = float(row.get("commission_usdt") or 0)
    gross = round(net_amt + commission, 6)                # списано с сейфа
    return {
        "id": int(row.get("id") or 0),
        "kind": "internal" if internal else "external",
        "network": "Перевод в ЛК" if internal else netw,
        "gross_usdt": gross,
        "commission_usdt": commission,
        "net_usdt": net_amt,
        "address": "" if internal else (row.get("address") or ""),
        "memo": row.get("memo") or "",
        "state": row.get("state") or "requested",
        "note": row.get("admin_note") or "",
        "date": created.strftime("%d.%m.%Y") if created else "",
        "created_at": created.strftime("%d.%m.%Y %H:%M") if created else "",
        "paid_at": paid.strftime("%d.%m.%Y %H:%M") if paid else "",
        "ymd": created.strftime("%Y-%m-%d") if created else "",
    }


# Состояния строк «Начислений» для «получено с рефералов» (совпадают с отображением):
#   refund/debt      — строки возврата (красные, −);
#   voided           — ЛЕГАСИ «начисление возвращено рефералом» (серое) БЕЗ парной
#                      −строки (старое поведение: «серело вместо отнимания») → НЕ считаем;
#   refunded (новое) — тоже серое, НО у него ВСЕГДА есть парный refund (−) → его НЕ
#                      исключаем: +gross серой строки гасится своим −refund. Если
#                      исключить, будущий возврат pending-начисления вычелся бы ДВАЖДЫ
#                      (серая ушла бы из счёта И −refund вычёл бы).
#   Нюанс: если у refunded было debt_offset>0, пара гасится не в 0, а в +debt_offset
#   (refund пишется на net, а серая строка = net+debt_offset). Это НЕ баг: итог всё
#   равно = сумме ВИДИМЫХ строк «Начислений» (там серая тоже показана как gross), т.е.
#   тайл = то, что юзер видит глазами. Редкий двойной кейс (возврат начисления, часть
#   которого ушла на прошлый долг).
_RECEIVED_NEGATIVE = ("refund", "debt")
_RECEIVED_EXCLUDE = ("voided",)


def received_from_state_sums(rows) -> float:
    """«Получено с рефералов» (RUB, ЧИСТЫМИ) из агрегатов по state (GROUP BY state).
    Правило (совпадает с суммой видимых строк «Начислений»):
      • refund/debt (строки возврата) → −|amount_rub|;
      • voided (легаси-серое, без парной −строки) → НЕ считаем;
      • остальные (pending/converted/refunded/…) → +gross (amount_rub + debt_offset,
        реальный заработок). Серое refunded гасится своим парным refund (в 0, а при
        debt_offset>0 — в +debt_offset; см. коммент к _RECEIVED_* — совпадает с видимыми
        строками).
    max(0,·) — физически в минус не уходит (вернуть больше пришедшего нельзя; все вернули
    → 0). rows — итерируемое dict-ов {state, gross, raw}, где gross=SUM(amount_rub+
    debt_offset), raw=SUM(amount_rub). Чистая (тест=бой)."""
    total = 0.0
    for r in rows:
        st = (r.get("state") or "").strip()
        if st in _RECEIVED_EXCLUDE:
            continue
        if st in _RECEIVED_NEGATIVE:
            total -= abs(float(r.get("raw") or 0))
        else:
            total += float(r.get("gross") or 0)
    return round(max(0.0, total), 2)


def network_commission(network: str, commissions: dict) -> float | None:
    """USDT-комиссия сети из переданной карты. None — сеть не поддерживается."""
    return commissions.get((network or "").strip().upper())


def network_needs_memo(network: str) -> bool:
    """Требует ли сеть memo/тег (TON)."""
    return (network or "").strip().upper() in _MEMO_NETWORKS


def withdraw_preview(gross_usdt: float, commission_usdt: float,
                     available_usdt: float) -> dict:
    """Расчёт вывода. gross — сколько списать с сейфа; net = gross − commission (на
    руки). ok если net>0 И gross ≤ available. Минимума нет. Возвращает
    {gross, commission, net, ok, reason}."""
    gross = _floor6(gross_usdt)
    commission = float(commission_usdt)
    net = _floor6(gross - commission)
    if gross <= 0:
        return {"gross": gross, "commission": commission, "net": 0.0,
                "ok": False, "reason": "Введите сумму вывода."}
    if gross > _floor6(available_usdt) + 1e-9:
        return {"gross": gross, "commission": commission, "net": net,
                "ok": False, "reason": "Недостаточно средств."}
    if net <= 0:
        return {"gross": gross, "commission": commission, "net": 0.0,
                "ok": False, "reason": "Сумма меньше комиссии сети — на руки ничего не выйдет."}
    return {"gross": gross, "commission": commission, "net": net,
            "ok": True, "reason": ""}


def _commissions() -> dict:
    """Карта комиссий из config (hot-reload)."""
    return {
        "TON":   float(config.WITHDRAW_COMMISSION_TON),
        "BEP20": float(config.WITHDRAW_COMMISSION_BEP20),
        "TRC20": float(config.WITHDRAW_COMMISSION_TRC20),
        "ERC20": float(config.WITHDRAW_COMMISSION_ERC20),
    }


# ─────────────── БД: сводка сейфа ───────────────
_SQL_AVAILABLE = """
    SELECT
      COALESCE((SELECT SUM(amount_usdt) FROM partner_earnings
                 WHERE partner_id = $1 AND state = 'converted'), 0)
      - COALESCE((SELECT SUM(amount_usdt + commission_usdt) FROM partner_withdrawals
                 WHERE partner_id = $1 AND state IN ('requested','paid')), 0)
      AS available
"""


async def _available_usdt(conn, partner_id: int) -> float:
    return float(await conn.fetchval(_SQL_AVAILABLE, int(partner_id)) or 0)


async def partner_summary(conn, partner_id: int) -> dict:
    """Сводка партнёрской вкладки: рефералы, ожидает конвертации (RUB pending),
    доступно к выводу (USDT), всего заработано (converted USDT)."""
    referrals = int(await conn.fetchval(
        "SELECT COUNT(*) FROM users WHERE invited_by = $1", int(partner_id)) or 0)
    pending_rub = float(await conn.fetchval(
        "SELECT COALESCE(SUM(amount_rub), 0) FROM partner_earnings "
        "WHERE partner_id = $1 AND state = 'pending'", int(partner_id)) or 0)
    earned_usdt = float(await conn.fetchval(
        "SELECT COALESCE(SUM(amount_usdt), 0) FROM partner_earnings "
        "WHERE partner_id = $1 AND state = 'converted'", int(partner_id)) or 0)
    # Всего получено с рефералов (RUB, за всё время, ЧИСТЫМИ — с учётом возвратов).
    # Считаем ровно как видно в «Начислениях» (received_from_state_sums): pending/converted
    # → +gross, строки возврата → −, а СЕРЫЕ «начисление возвращено рефералом»
    # (refunded/voided) НЕ считаем (у старых нет парной −строки, иначе двоило бы). GROUP BY
    # state — горстка строк, дёшево. Физически не уходит в минус (cap внутри функции).
    state_rows = await conn.fetch(
        "SELECT state, "
        "SUM(amount_rub + COALESCE(debt_offset_rub, 0))::float8 AS gross, "
        "SUM(amount_rub)::float8 AS raw "
        "FROM partner_earnings WHERE partner_id = $1 GROUP BY state", int(partner_id))
    earned_rub_total = received_from_state_sums(dict(r) for r in state_rows)
    # Всего ВЫВЕДЕНО (USDT): только фактически ВЫПЛАЧЕННОЕ (state='paid'), с комиссией.
    # Заявка в обработке (state='requested') ещё НЕ вывод — она держит hold в
    # available_usdt, но в «выведено» попадает лишь после выплаты админом. internal-
    # переводы в ЛК (paid, комиссия 0) — тоже вывод из сейфа.
    withdrawn_usdt = float(await conn.fetchval(
        "SELECT COALESCE(SUM(amount_usdt + commission_usdt), 0) FROM partner_withdrawals "
        "WHERE partner_id = $1 AND state = 'paid'", int(partner_id)) or 0)
    # Долг партнёра (возврат реферала после разморозки — прозрачный, не скрытый):
    # уменьшает «заморозку» до минуса и гасится из будущих начислений.
    debt_rub = float(await conn.fetchval(
        "SELECT COALESCE(partner_debt_rub, 0) FROM users WHERE user_id = $1",
        int(partner_id)) or 0)
    available = await _available_usdt(conn, partner_id)
    return {
        "referrals": referrals,
        "pending_rub": round(pending_rub, 2),
        "debt_rub": round(debt_rub, 2),
        # «Заморожено» с учётом долга — может уйти в минус (прозрачно).
        "frozen_rub": round(pending_rub - debt_rub, 2),
        "earned_usdt": round(earned_usdt, 6),
        "earned_rub_total": earned_rub_total,
        "withdrawn_usdt": round(withdrawn_usdt, 6),
        "available_usdt": round(max(0.0, available), 6),
        "convert_delay_days": int(config.PARTNER_CONVERT_DELAY_DAYS),
        "manual_eta_days": int(config.WITHDRAW_MANUAL_ETA_DAYS),
    }


# Фильтр по статусу вкладки «Начисления» (значения фиксированы, не юзер-ввод).
_STATE_FILTER_SQL = {
    "pending":   "e.state = 'pending'",
    "converted": "e.state = 'converted'",
    "refund":    "e.state IN ('refund', 'debt')",
    "refunded":  "e.state IN ('refunded', 'voided')",
}


def _msk_date_where(col: str, params: list, date_from: str, date_to: str) -> list[str]:
    """Добавляет в params даты и возвращает WHERE-условия по периоду (в МСК).
    col — SQL-выражение timestamptz-колонки (напр. 'e.accrued_at')."""
    conds: list[str] = []
    if date_from:
        params.append(str(date_from))
        conds.append(f"({col} AT TIME ZONE 'Europe/Moscow')::date >= ${len(params)}::date")
    if date_to:
        params.append(str(date_to))
        conds.append(f"({col} AT TIME ZONE 'Europe/Moscow')::date <= ${len(params)}::date")
    return conds


async def partner_history(conn, partner_id: int, *, offset: int = 0, limit: int = 20,
                          status: str = "all", date_from: str = "",
                          date_to: str = "") -> dict:
    """Страница истории начислений (пагинация offset/limit + фильтр статус/период).
    Время — в МСК. Возвращает {items, has_more}. Форматирование — history_item."""
    where = ["e.partner_id = $1"]
    params: list = [int(partner_id)]
    sf = _STATE_FILTER_SQL.get(status)
    if sf:
        where.append(sf)
    where += _msk_date_where("e.accrued_at", params, date_from, date_to)
    params.append(int(limit) + 1)
    lim = f"${len(params)}"
    params.append(int(offset))
    off = f"${len(params)}"
    rows = await conn.fetch(
        f"""SELECT e.id, e.amount_rub, e.amount_usdt, e.rate_rub_usdt, e.state,
                   e.debt_offset_rub,
                   (e.accrued_at   AT TIME ZONE 'Europe/Moscow') AS accrued_at,
                   (e.converted_at AT TIME ZONE 'Europe/Moscow') AS converted_at,
                   u.full_name AS ref_name, u.email AS ref_email
              FROM partner_earnings e
              LEFT JOIN users u ON u.user_id = e.referral_id
             WHERE {' AND '.join(where)}
             ORDER BY e.accrued_at DESC LIMIT {lim} OFFSET {off}""",
        *params)
    items = [history_item(dict(r)) for r in rows[:int(limit)]]
    return {"items": items, "has_more": len(rows) > int(limit)}


async def partner_conversions(conn, partner_id: int, *, offset: int = 0, limit: int = 20,
                              date_from: str = "", date_to: str = "") -> dict:
    """Страница операций автоконвертации (пагинация ПО ОПЕРАЦИЯМ — группам
    converted_at). Возвращает {items, has_more}. Группировка — group_conversions."""
    where = ["partner_id = $1", "state = 'converted'"]
    params: list = [int(partner_id)]
    where += _msk_date_where("converted_at", params, date_from, date_to)
    params.append(int(limit) + 1)
    lim = f"${len(params)}"
    params.append(int(offset))
    off = f"${len(params)}"
    # 1) Страница ключей-операций (один прогон cron = одна converted_at).
    keyrows = await conn.fetch(
        f"""SELECT converted_at
              FROM partner_earnings
             WHERE {' AND '.join(where)}
             GROUP BY converted_at
             ORDER BY converted_at DESC LIMIT {lim} OFFSET {off}""",
        *params)
    page_ts = [r["converted_at"] for r in keyrows[:int(limit)]]
    if not page_ts:
        return {"items": [], "has_more": False}
    # 2) Все converted-строки этих операций → history_item → group_conversions.
    rows = await conn.fetch(
        """SELECT e.id, e.amount_rub, e.amount_usdt, e.rate_rub_usdt, e.state,
                  e.debt_offset_rub,
                  (e.accrued_at   AT TIME ZONE 'Europe/Moscow') AS accrued_at,
                  (e.converted_at AT TIME ZONE 'Europe/Moscow') AS converted_at,
                  u.full_name AS ref_name, u.email AS ref_email
             FROM partner_earnings e
             LEFT JOIN users u ON u.user_id = e.referral_id
            WHERE e.partner_id = $1 AND e.state = 'converted'
                  AND e.converted_at = ANY($2::timestamptz[])
            ORDER BY e.converted_at DESC, e.id DESC""",
        int(partner_id), page_ts)
    return {"items": group_conversions([history_item(dict(r)) for r in rows]),
            "has_more": len(keyrows) > int(limit)}


async def partner_withdrawals_history(conn, partner_id: int, *, offset: int = 0,
                                      limit: int = 20, date_from: str = "",
                                      date_to: str = "") -> dict:
    """Страница истории выводов/переводов партнёра (пагинация + период). Время —
    МСК. Возвращает {items, has_more}. Шейп — withdrawal_item."""
    where = ["partner_id = $1"]
    params: list = [int(partner_id)]
    where += _msk_date_where("created_at", params, date_from, date_to)
    params.append(int(limit) + 1)
    lim = f"${len(params)}"
    params.append(int(offset))
    off = f"${len(params)}"
    rows = await conn.fetch(
        f"""SELECT id, amount_usdt, commission_usdt, network, address, memo, state,
                   (created_at AT TIME ZONE 'Europe/Moscow') AS created_at,
                   (paid_at    AT TIME ZONE 'Europe/Moscow') AS paid_at, admin_note
              FROM partner_withdrawals
             WHERE {' AND '.join(where)}
             ORDER BY created_at DESC LIMIT {lim} OFFSET {off}""",
        *params)
    items = [withdrawal_item(dict(r)) for r in rows[:int(limit)]]
    return {"items": items, "has_more": len(rows) > int(limit)}


async def _require_partner(conn, user_id: int) -> None:
    is_partner = await conn.fetchval(
        "SELECT COALESCE(is_partner, FALSE) FROM users WHERE user_id = $1", int(user_id))
    if not is_partner:
        raise PartnerError("not_partner", "Вывод доступен только партнёрам.")


# ─────────────── Вывод USDT (внешний, ручная выплата) ───────────────
async def create_withdrawal(conn, partner_id: int, gross_usdt: float, network: str,
                            address: str, memo: str = "") -> dict:
    """Заявка на вывод USDT. gross — списание с сейфа; net = gross − commission (на
    руки). Гейт: партнёр, сеть валидна, адрес задан, net>0, gross ≤ доступно.
    Атомарно (lock + пере-чтение доступного под локом). state='requested' (hold).
    Возвращает {id, net, commission, network, eta_days}."""
    network = (network or "").strip().upper()
    address = (address or "").strip()
    memo = (memo or "").strip()
    commission = network_commission(network, _commissions())
    if commission is None:
        raise PartnerError("bad_network", "Неподдерживаемая сеть.")
    if not address:
        raise PartnerError("no_address", "Укажите адрес кошелька.")
    # memo для TON НЕ обязателен на бэкенде: фронт показывает модалку-подтверждение
    # при пустом memo (личный кошелёк vs биржа). Пустой memo → NULL.

    async with conn.transaction():
        await db.lock_user(conn, int(partner_id))
        await _require_partner(conn, partner_id)
        available = await _available_usdt(conn, partner_id)
        prev = withdraw_preview(gross_usdt, commission, available)
        if not prev["ok"]:
            raise PartnerError("rejected", prev["reason"])
        wid = await conn.fetchval(
            """INSERT INTO partner_withdrawals
                  (partner_id, amount_usdt, commission_usdt, network, address, memo, state)
               VALUES ($1, $2, $3, $4, $5, $6, 'requested') RETURNING id""",
            int(partner_id), prev["net"], commission, network, address, memo or None)
    return {"id": int(wid), "net": prev["net"], "commission": commission,
            "network": network, "eta_days": int(config.WITHDRAW_MANUAL_ETA_DAYS)}


# ─────────────── Внутренний перевод в ЛК (без комиссии) ───────────────
async def transfer_to_balance(conn, partner_id: int, gross_usdt: float) -> dict:
    """Перевести gross USDT из сейфа в баланс ЛК: USDT→RUB по курсу API (без
    комиссии) → balance_main. Мгновенно. Дебет сейфа — строкой paid network='internal'.
    Гейт: партнёр, gross>0, gross ≤ доступно, курс доступен. Атомарно."""
    gross = _floor6(gross_usdt)
    if gross <= 0:
        raise PartnerError("bad_amount", "Введите сумму перевода.")
    rate = await rapira.get_usdt_rub_rate()
    if not rate or rate <= 0:
        raise PartnerError("no_rate", "Курс временно недоступен, попробуйте позже.")
    rub = rapira.usdt_to_rub(gross, rate)
    if rub <= 0:
        raise PartnerError("too_small", "Сумма слишком мала для перевода.")

    async with conn.transaction():
        await db.lock_user(conn, int(partner_id))
        await _require_partner(conn, partner_id)
        available = await _available_usdt(conn, partner_id)
        if gross > _floor6(available) + 1e-9:
            raise PartnerError("insufficient", "Недостаточно средств.")
        # Дебет сейфа (тот же леджер, что вывод; сразу paid, комиссия 0).
        await conn.execute(
            """INSERT INTO partner_withdrawals
                  (partner_id, amount_usdt, commission_usdt, network, address, state, paid_at, admin_note)
               VALUES ($1, $2, 0, 'internal', 'ЛК', 'paid', NOW(), $3)""",
            int(partner_id), gross, f"перевод в ЛК: +{rub:.2f}₽ по курсу {rate:.2f}")
        # Зачисление в balance_main (реальные средства — не бонус).
        from stores import users_store
        await users_store.add_balance(
            conn, int(partner_id), rub,
            "Перевод из партнёрского сейфа",
            f"{gross:.6f} USDT × {rate:.2f} ₽/USDT", is_bonus=False)
    return {"usdt": gross, "rub": round(rub, 2), "rate": round(float(rate), 2)}


# ─────────────── Админ: обработка заявок вывода ───────────────
async def list_pending_withdrawals(conn, limit: int = 100) -> list[dict]:
    """Очередь заявок на внешний вывод (state='requested', без internal-переводов)."""
    rows = await conn.fetch(
        """SELECT w.id, w.partner_id, w.amount_usdt, w.commission_usdt, w.network,
                  w.address, w.memo, w.created_at,
                  COALESCE(NULLIF(u.email,''), NULLIF(u.login,''),
                           NULLIF(u.username,''), '#'||u.user_short) AS partner_name
             FROM partner_withdrawals w
             LEFT JOIN users u ON u.user_id = w.partner_id
            WHERE w.state = 'requested' AND w.network <> 'internal'
            ORDER BY w.created_at ASC LIMIT $1""", int(limit))
    return [dict(r) for r in rows]


async def mark_withdrawal_paid(conn, withdrawal_id: int, admin_note: str = "") -> bool:
    """Отметить заявку выплаченной (hold остаётся списанным). requested→paid."""
    row = await conn.fetchval(
        "UPDATE partner_withdrawals SET state = 'paid', paid_at = NOW(), admin_note = $2 "
        "WHERE id = $1 AND state = 'requested' RETURNING id",
        int(withdrawal_id), (admin_note or "").strip() or None)
    return bool(row)


async def reject_withdrawal(conn, withdrawal_id: int, admin_note: str = "") -> bool:
    """Отклонить заявку (hold снимается — rejected не входит в дебет сейфа).
    requested→rejected."""
    row = await conn.fetchval(
        "UPDATE partner_withdrawals SET state = 'rejected', admin_note = $2 "
        "WHERE id = $1 AND state = 'requested' RETURNING id",
        int(withdrawal_id), (admin_note or "").strip() or None)
    return bool(row)
