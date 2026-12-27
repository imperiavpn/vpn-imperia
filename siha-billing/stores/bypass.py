"""Phase 5 — чистая бизнес-логика БС/обход-тарифа (месячный, N юзеров, xHWID).

Тестируемый путь = боевой (правило DoD проекта): вся арифметика тарифа живёт
здесь и вызывается из биллинга/подписки/провижена. Числа (сетка цен, база/шаг
скорости) НЕ хардкодятся в вызывающем коде — приходят из business_settings /
config (hot-reload, правятся в админке).
"""
from __future__ import annotations

import calendar
import hashlib
import json
import re
from datetime import datetime, timedelta, UTC
from decimal import Decimal


# ── Маркеры в remark инбаунда (обход-тариф) ─────────────────────────────────
# Формат: "<Имя> | <директива>" (разделитель — вертикальная черта).
#   "<Имя> | #<id>"  — на origin-ноде: этот CDN-вход выходит через exit-сервер id.
#   "<Имя> | double" — на обычном сервере: в JSON-контейнере И отдельным простым
#                      подключением с именем "<Имя>".
#   "<Имя> | only"   — на обычном сервере: НЕ в контейнере, только отдельным
#                      простым подключением с именем "<Имя>".
#   "<Имя> | pool"   — на обычном сервере: НЕ в контейнере и НЕ отдельным
#                      подключением; показывается ТОЛЬКО через пул подключений
#                      (см. pool_overrides / api.web._pool_connection_profiles).
#                      Имя контейнера пула = "<Имя>" (до '|'). Так спец-подключения
#                      (напр. чисто-xHTTP для Gemini) не попадают в обычные
#                      контейнеры Нидерланды/США, а отдаются только выбравшему пул.
# Без валидной директивы — обычный инбаунд (имя = remark целиком).
#
# ВАЖНО: 3x-ui при генерации клиентской ссылки дописывает к remark инбаунда
# суффикс "-<email>" (напр. "from-cdn | #4" → фрагмент "from-cdn | #4-6727982_8D30").
# Поэтому директиву матчим ПРЕФИКСОМ, а не всей строкой: "#<id>" в начале tail,
# "only"/"double"/"pool" как отдельный первый токен (за ним конец строки или '-<email>').
_MARK_EXIT = re.compile(r"^#(\d+)(?:\D|$)")
_MARK_DIRECTIVE = re.compile(r"^(only|double|pool)(?:-|$)")
# Хвост «| @tpl<id>» — маркер ШАБЛОНА (fp-метка, ставит apply-templates), ОРТОГОНАЛЕН
# директиве обхода/пула. Он всегда ПОСЛЕДНИЙ (make_remark дописывает в конец), поэтому
# директива (| pool / | #id) оказывается ПРЕДпоследним токеном и rpartition её не видел
# → `🎮 GAMING | pool | @tpl3` считался 'normal'. Срезаем хвост ДО разбора директивы
# (`.*$` съедает и 3x-ui-суффикс "-<email>" после @tpl3 в клиентской ссылке).
_MARK_TPL_TAIL = re.compile(r"\s*\|\s*@tpl\d+.*$")


def parse_conn_marker(remark) -> dict:
    """remark инбаунда → {"name", "kind", "exit_id"}.
      kind: 'exit' (| #id, exit_id заполнен) | 'only' | 'double' | 'pool' | 'normal'.
    Директива — часть после ПОСЛЕДНЕЙ '|'. Регистр 'only'/'double' игнорируем.
    Терпим к 3x-ui-суффиксу "-<email>" на конце фрагмента (см. коммент выше).
    Маркер шаблона `| @tpl<id>` (fp-метка) срезаем — он не директива.
    Нет валидной директивы → kind='normal', name = remark без @tpl-хвоста."""
    s = (remark or "").strip()
    s = (_MARK_TPL_TAIL.sub("", s).strip() or s)   # убрать fp-метку шаблона (ортогональна)
    head, sep, tail = s.rpartition("|")
    if not sep:
        return {"name": s, "kind": "normal", "exit_id": None}
    name = head.strip()
    directive = tail.strip()
    m = _MARK_EXIT.match(directive)
    if m:
        return {"name": name or s, "kind": "exit", "exit_id": int(m.group(1))}
    md = _MARK_DIRECTIVE.match(directive.lower())
    if md:
        return {"name": name or s, "kind": md.group(1), "exit_id": None}
    # '|' есть, но директива не распознана — считаем частью имени (обычный).
    return {"name": s, "kind": "normal", "exit_id": None}


def bypass_render_plan(assigned_ids, origin_inbounds) -> dict:
    """Решение по обход-рендеру для тарифа БС (чистое, тест=бой).

    origin_inbounds — список инбаундов origin-ноды, размеченных '| #<id>':
      [{"exit_id": int, "path": str, "name": str, ...}], где exit_id — сервер,
      через который этот CDN-вход выходит наружу.
    assigned_ids — обычные серверы, попавшие клиенту (из пулов тарифа).

    Возврат:
      • auto_exits: {exit_id: inbound} — для этих серверов делаем АВТО-дубль
        (fallback через КОНКРЕТНЫЙ origin-вход, чтобы выходной IP не менялся);
      • svoboda: inbound для отдельного контейнера СВОБОДА (имя = origin
        display_name) — exit, которого НЕТ в авто-дублях (см. ниже);
        None если у origin вообще нет размеченных входов.

    Правила (по ТЗ):
      1. Ни один assigned не совпал с origin-входами → auto_exits пуст, СВОБОДА
         из первого (по exit_id) origin-входа.
      2. Совпали какие-то exit'ы → они идут в АВТО-дубли; СВОБОДА берёт ДРУГОЙ
         exit, которого НЕТ в авто-дублях (сначала исключаем авто-exit'ы, из
         оставшихся — детерминированно наименьший exit_id ≈ «любой/разгруженный»).
         Так СВОБОДА не дублирует уже показанный АВТО-выход. Если свободных
         (не-авто) exit'ов не осталось — фолбэк на первый авто-exit."""
    assigned = {int(x) for x in (assigned_ids or [])}
    ibs = [ib for ib in (origin_inbounds or []) if ib and ib.get("exit_id") is not None]
    auto_exits: dict = {}
    for ib in ibs:
        eid = int(ib["exit_id"])
        if eid in assigned and eid not in auto_exits:
            auto_exits[eid] = ib
    if not ibs:
        return {"auto_exits": {}, "svoboda": None}
    # СВОБОДА: exit НЕ из авто-дублей (детерминированно по наименьшему exit_id).
    # Дедуп входов по exit_id, чтобы «первый по exit_id» был стабилен.
    by_exit: dict = {}
    for ib in ibs:
        by_exit.setdefault(int(ib["exit_id"]), ib)
    non_auto = sorted(e for e in by_exit if e not in auto_exits)
    if non_auto:
        svoboda = by_exit[non_auto[0]]
    elif auto_exits:                       # все exit'ы заняты авто → фолбэк
        svoboda = auto_exits[sorted(auto_exits)[0]]
    else:
        svoboda = ibs[0]
    return {"auto_exits": auto_exits, "svoboda": svoboda}


def origin_keep_inbound_ids(assigned_exits, origin_inbounds):
    """Какие from-cdn инбаунды origin-ноды оставить клиенту (set inbound_id) — ЕДИНОЕ
    правило для ВСЕХ путей провижена (add_device / reprovision / reset / update_key /
    /sub), чтобы клиент не висел на ВСЕХ инбаундах origin (включая «тест» без маркера).

    origin_inbounds: [{"exit_id": int|None, "inbound_id": int}] — распарсенные инбаунды
    origin (exit_id из `| #<id>`; None = нет маркера → «тест», НЕ провижним).
    assigned_exits: обычные (выходные) серверы, назначенные устройству.

    Возврат = inbound_id авто-дублей (exit ∈ assigned) + СВОБОДА (один другой exit), как
    в `bypass_render_plan`. None → фильтровать НЕ надо (нет размеченных exit-инбаундов →
    fail-soft: вызывающий провижнит как раньше, не хуже). Чистая, тест = бой."""
    ibs = [ib for ib in (origin_inbounds or [])
           if ib and ib.get("exit_id") is not None and ib.get("inbound_id") is not None]
    if not ibs:
        return None
    plan = bypass_render_plan(assigned_exits, ibs)
    keep_exits = set(plan["auto_exits"])
    if plan["svoboda"] is not None:
        keep_exits.add(int(plan["svoboda"]["exit_id"]))
    by_exit: dict = {}
    for ib in ibs:
        by_exit.setdefault(int(ib["exit_id"]), int(ib["inbound_id"]))
    return {by_exit[e] for e in keep_exits if e in by_exit} or None


def effective_tier_prices(plan_price_tiers, default_grid=None) -> dict:
    """Сетка цен тарифа — ИСКЛЮЧИТЕЛЬНО собственная сетка плана (plans.price_tiers).

    Требование владельца (окт-2026): тиры берутся ТОЛЬКО из тарифа. Нет тарифа /
    нет тиров в тарифе → ПУСТО (`{}` → bypass_price вернёт None → тир НЕ продаётся).
    НИКАКОГО отката на глобальную/дефолтную сетку (business_settings BYPASS_TIER_PRICES
    / _DEFAULT_TIER_PRICES). Так цена живёт в одном месте — карточке тарифа.

    ⚠️ price_tiers может прийти СЫРОЙ JSONB-строкой (asyncpg не декодит JSONB сам —
    см. users_store._parse_price_tiers): декодируем строку ЗДЕСЬ, иначе
    `isinstance(str, dict)` = False → сетка тарифа молча терялась. Боевой баг
    окт-2026: активация падала `tier_unavailable` на тир, который ЕСТЬ в тарифе,
    но нет в дефолтной сетке (activate_device читал p.price_tiers сырым запросом +
    был откат на дефолт, где тир 3 захардкожено пропущен).

    ⚠️ `default_grid` БОЛЬШЕ НЕ ИСТОЧНИК цены — оставлен для совместимости вызовов
    (многие передают bypass_settings.tier_prices()) и ИГНОРИРУЕТСЯ."""
    if isinstance(plan_price_tiers, str):
        try:
            plan_price_tiers = json.loads(plan_price_tiers)
        except (ValueError, TypeError):
            plan_price_tiers = None
    return plan_price_tiers if (isinstance(plan_price_tiers, dict) and plan_price_tiers) else {}


def parse_tier_grid(raw) -> dict:
    """«2:200,3:290» → {"2": 200.0, "3": 290.0}. ЧИСТАЯ (тест=бой).

    Формат разового перехода тарифа на новую сетку (`scripts/plan_regrid_once.py`
    получает её переменной окружения). Мусорные пары пропускаем молча, тир <1 и
    отрицательную цену не берём; разделитель — запятая или точка с запятой."""
    out: dict = {}
    for part in str(raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        k, v = part.split(":", 1)
        try:
            n, price = int(k.strip()), float(v.strip())
        except ValueError:
            continue
        if n >= 1 and price >= 0:
            out[str(n)] = price
    return out


def normalize_price_tiers(raw) -> dict:
    """Нормализовать сетку цен из формы админки в чистую карту {"N": цена}.
    Принимает dict {N: цена} или список пар [[N, цена], ...] / [{n, price}].
    Оставляет только записи с целым N≥1 и числовой ценой ≥0. Пусто/мусор → {}
    (вызывающий пишет NULL → fallback на business_settings). Тестируемо без БД."""
    items = []
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list | tuple):
        for el in raw:
            if isinstance(el, dict):
                items.append((el.get("n"), el.get("price")))
            elif isinstance(el, list | tuple) and len(el) == 2:
                items.append((el[0], el[1]))
    out: dict = {}
    for k, v in items:
        try:
            n = int(k)
            price = float(v)
        except (TypeError, ValueError):
            continue
        if n >= 1 and price >= 0:
            out[str(n)] = price
    return out


def normalize_quota_tiers(raw) -> dict:
    """Нормализовать per-тир override квоты трафика из формы админки в карту
    {"N": ГБ}. Как normalize_price_tiers, но значение — целые ГБ. Оставляем
    ТОЛЬКО тиры с override > 0 (пусто/0 = «использовать общую квоту тарифа»,
    такие в карту не пишем). Принимает dict {N: gb} или список пар/словарей.
    Пусто/мусор → {} (тогда всюду берётся общая `data_quota_gb`). Тестируемо."""
    items = []
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list | tuple):
        for el in raw:
            if isinstance(el, dict):
                items.append((el.get("n"), el.get("gb")))
            elif isinstance(el, list | tuple) and len(el) == 2:
                items.append((el[0], el[1]))
    out: dict = {}
    for k, v in items:
        try:
            n = int(k)
            gb = _clean_gb(v)  # дробная квота (0.5 ГБ) сохраняется
        except (TypeError, ValueError):
            continue
        if n >= 1 and _num_gb(v) > 0:  # 0/пусто = нет override (общая квота)
            out[str(n)] = gb
    return out


def _num_gb(v) -> float:
    """Число ГБ → неотрицательный float (поддержка дробной квоты, напр. 0.5 ГБ
    у бонус-тарифа). Мусор/None → 0.0."""
    try:
        return max(0.0, float(v or 0))
    except (TypeError, ValueError):
        return 0.0


def _clean_gb(v):
    """ГБ для UI/хранения: целое → int (без «.0» в тексте), дробное → float
    (округл. до 0.01). Так «20 ГБ» остаётся «20», а «0.5 ГБ» — «0.5»."""
    g = round(_num_gb(v), 2)
    return int(g) if g == int(g) else g


def tier_quota_gb(user_count, quota_tiers, default_quota_gb):
    """Базовая квота трафика (ГБ) для устройства с N пользователями: если в
    `quota_tiers` есть override для этого N (>0) — берём его, иначе общую
    `default_quota_gb` тарифа. Позволяет в тире «2 чел.» поднять 20→25 ГБ, не
    трогая общую квоту. Докупка (`data_quota_gb_bonus`) прибавляется отдельно
    в `effective_quota_gb`. Дробная квота (0.5 ГБ) поддерживается. Тест=бой."""
    n = user_count if user_count is not None else 1
    for k, v in (quota_tiers or {}).items():
        try:
            if int(k) == int(n) and _num_gb(v) > 0:
                return _clean_gb(v)
        except (TypeError, ValueError):
            continue
    return _clean_gb(default_quota_gb)


def bypass_price(user_count: int, tier_prices: dict) -> Decimal | None:
    """Цена месячного обход-тарифа по числу юзеров N (тир).

    tier_prices — карта {N: цена} из business_settings, напр.
    {1: 200, 2: 350, 4: 480, 5: 550, 6: 600}. Ключи могут быть int или str
    (JSON десериализует в str) — нормализуем. None → тир не продаётся (напр. N=3
    в сетке с пропуском): решение отдаём вызывающему (скрыть кнопку / ошибка)."""
    if user_count is None or user_count < 1:
        return None
    for k, v in (tier_prices or {}).items():
        try:
            if int(k) == int(user_count):
                return Decimal(str(v))
        except (TypeError, ValueError):
            continue
    return None


def tier_prices_sorted(tier_prices) -> list[int]:
    """Тиры (user_count) сетки по возрастанию. ЧИСТАЯ. Мусорные ключи пропускаем.
    Единый разбор ключей сетки — не переписывай его по месту."""
    out: set[int] = set()
    for k in (tier_prices or {}):
        try:
            n = int(k)
        except (TypeError, ValueError):
            continue
        if n >= 1:
            out.add(n)
    return sorted(out)


def min_tier(tier_prices) -> int | None:
    """БАЗОВЫЙ (наименьший) тир сетки — сколько мест в тарифе «по умолчанию».
    None → сетки нет. ЧИСТАЯ (тест=бой).

    Зачем: с дек-2026 сетка ПРЕМИУМ начинается не с 1, а с 2 мест (владелец
    поднял базу: «на тире 1 — 2 устройства»). Поэтому «тир 1» больше НЕ синоним
    базового тира, и хардкод `user_count = 1` в путях покупки/конверсии дал бы
    `bypass_price → None` → «Тариф недоступен». База берётся ОТСЮДА."""
    tiers = tier_prices_sorted(tier_prices)
    return tiers[0] if tiers else None


def tier_for_new(user_count, tier_prices) -> int:
    """Тир для НОВОЙ покупки / смены тарифа / конверсии бонуса. ЧИСТАЯ (тест=бой).

      • запрошенный тир есть в сетке → он и есть (клиент выбрал — уважаем);
      • запрошено меньше базового (в т.ч. не задано / None / 1 у тарифа с базой 2)
        → БАЗОВЫЙ тир сетки (`min_tier`): тариф ведёт себя «как новый»;
      • запрошено больше максимума или попало в пропуск сетки → отдаём как есть,
        чтобы вызывающий получил `bypass_price → None` и честную ошибку
        «это количество недоступно» (молча продать дешевле нельзя);
      • сетки нет → как есть (решает вызывающий).
    """
    try:
        uc = int(user_count or 0)
    except (TypeError, ValueError):
        uc = 0
    tiers = tier_prices_sorted(tier_prices)
    if not tiers:
        return max(1, uc)
    if uc in tiers:
        return uc
    if uc < tiers[0]:
        return tiers[0]
    return uc


def devices_label(n) -> str:
    """«N устройств(о/а)» — подпись тира в клиентских текстах (бот/ЛК/история).
    ЧИСТАЯ. Тир = сколько УСТРОЙСТВ обслуживает подписка (= cap HWID-слотов),
    поэтому с дек-2026 клиенту пишем «устройства», а не «чел.»/«польз.»."""
    from core import utils as _u
    try:
        k = max(1, int(n or 1))
    except (TypeError, ValueError):
        k = 1
    return f"{k} {_u.pluralize_ru(k, ('устройство', 'устройства', 'устройств'))}"


def tier_refund_amount(*, spent, new_price, old_price=None, mode: str = "actual",
                       min_amount: float = 1.0) -> float:
    """Сколько вернуть подписке при СНИЖЕНИИ цены тира. ЧИСТАЯ (тест=бой).

    Два режима (боевой скрипт `scripts/refund_tier_diff.py`):
      • `actual` (по умолчанию, безопасный) — из ФАКТИЧЕСКИ списанного за текущий
        период (`spent`) вычитаем новую цену тира: вернём ровно переплату и ни
        рубля больше. Платил по другой (ещё более старой) сетке или часть периода
        покрыл бонусом — всё учтено, потому что считаем по деньгам, а не по сетке;
      • `grid` — разница сеток (`old_price - new_price`), без учёта того, сколько
        человек реально заплатил: применять только когда владелец хочет вернуть
        «по таблице» всем тиром;
      • `capped` (для разового перехода на новую сетку, `scripts/plan_regrid_once.py`)
        — «фактически списанное, но НЕ больше старой цены тира» минус новая цена:
        `min(spent, old_price) - new_price`. Так и период, оплаченный в ПРОШЛОМ
        календарном месяце, возвращается корректно (окно поиска списаний берём
        шире месяца), и два периода в окне не дают двойного возврата, и тот, кто
        не платил вовсе (подарок/бонус), не получает ничего.

    Возврат округляется ВНИЗ до копейки. Меньше `min_amount` (деф. 1 ₽) → 0.0:
    копеечные возвраты не делаем (запись в истории дороже самой суммы). Нет новой
    цены тира (тир убрали из сетки) / мусор на входе → 0.0 (решает вызывающий,
    такие подписки надо разбирать руками, а не трогать баланс).
    """
    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    np = _num(new_price)
    if np is None or np < 0:
        return 0.0
    md = str(mode)
    if md == "grid":
        base = _num(old_price)
    else:
        base = _num(spent)
        if md == "capped":
            op = _num(old_price)
            if op is not None and base is not None:
                base = min(base, op)          # переплату считаем от СТАРОЙ цены тира
    if base is None or base <= 0:
        return 0.0
    diff = int((base - np) * 100) / 100.0        # вниз до копейки
    if diff < max(0.0, float(min_amount or 0)):
        return 0.0
    return diff


def next_tier_upsell(current_count, tier_prices: dict, need: int = 1) -> dict | None:
    """ЧИСТАЯ (тест=бой): «докупить место вместо ВТОРОЙ подписки» — наименьший
    тир сетки, который вмещает ещё `need` человек поверх текущего
    `current_count`, и доплата разницы по сетке.

    Зачем: при добавлении подписки предлагаем расширить существующую (владелец,
    дек-2026: «лучше предложить докупить устройства, чем создать новую»).
    Доплата считается как разница цен тиров — ровно так списывает существующая
    `device_service.change_user_count` (второй формулы не заводим).

    Возврат {count, price, surcharge} либо None, если подходящего тира нет
    (сетка кончилась / тир с пропуском / нет цены текущего тира)."""
    try:
        cur = max(1, int(current_count or 1))
        want = max(1, int(need or 1))
    except (TypeError, ValueError):
        return None
    cur_price = bypass_price(cur, tier_prices)
    if cur_price is None:
        return None
    counts = []
    for k in (tier_prices or {}):
        try:
            counts.append(int(k))
        except (TypeError, ValueError):
            continue
    for n in sorted(set(counts)):
        if n < cur + want:
            continue
        price = bypass_price(n, tier_prices)
        if price is None:
            continue
        return {"count": n, "price": float(price),
                "surcharge": round(float(price) - float(cur_price), 2)}
    return None


def plan_sellable(plan, *, has_binding: bool = True) -> bool:
    """Можно ли ПРЕДЛАГАТЬ тариф клиенту (корректно настроен для покупки).

    Клиенту НЕ показываем КРИВОЙ тариф (иначе подписка не заработает):
      • `has_binding=False` — у тарифа нет НИ одного привязанного сервера/пула
        (`plan_servers`/`plan_pools` пусты) → `/sub` был бы пустой (нет нод);
      • месячный обход-тариф БЕЗ валидной сетки цен (нет ни одного продаваемого
        тира) → клиент выбрал бы тир без цены → активация `tier_unavailable`.
    Подневный тариф с нодами — всегда продаётся (цена `price_per_day`). Админ
    такой тариф видит (`get_plans(active_only=False)` без фильтра), чтобы починить.
    Чистая, тест=бой.

    `has_binding` вычисляет вызывающий (users_store.get_plans*) одним запросом по
    `plan_servers∪plan_pools`; дефолт True — чтобы unit-тесты/логика без БД не
    требовали биндингов. `plan.price_tiers` — dict или сырая JSONB-строка
    (effective_tier_prices декодит); пустая сетка → `{}` → False."""
    if not has_binding:
        return False
    if (plan.get("billing_period") or "day") == "month":
        return bool(effective_tier_prices(plan.get("price_tiers")))
    return True


def tiers_missing_for_devices(new_price_tiers, used_counts) -> list[int]:
    """Тиры (user_count), которые ИСПОЛЬЗУЮТ действующие устройства тарифа, но
    которых НЕТ в НОВОЙ сетке цен — их нельзя убирать/оставлять без цены, иначе
    эти подписки «повиснут» (`tier_unavailable` на активации/продлении — боевой
    баг окт-2026). `used_counts` — user_count устройств тарифа (любой итерируемый).
    Возврат — отсортированный список осиротевших тиров (пусто → сохранять можно).
    Чистая, тест=бой."""
    grid = effective_tier_prices(new_price_tiers)
    missing: set[int] = set()
    for n in (used_counts or ()):
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if n >= 1 and bypass_price(n, grid) is None:
            missing.add(n)
    return sorted(missing)


def forecast_rows(device_rows, *, default_grid=None,
                  price_per_device: float = 0.0, now=None) -> dict:
    """Разложить строки устройств юзера на входы прогноза остатка подписки (ЛК/бот).

    Единый источник чисел карточки баланса: и «Ежедневная стоимость», и «Остаток
    подписки» берутся из ОДНОГО прохода по устройствам (web.py переиспользует уже
    загруженный список — без лишних запросов; бот делает один запрос).

    device_rows — iterable of dict / asyncpg.Record (оба поддерживают .get). Ключи
    (недостающий → дефолт): billing_period ('day'|'month'), is_paused, is_bonus,
    user_count, price_tiers (dict / сырая JSONB-строка / None), expires_at
    (datetime|None); цена подневного — price_per_day ИЛИ plan_price (float|None →
    price_per_device fallback).

    Возврат (dict):
      daily_all     — Σ цены ВСЕХ платных ПОДНЕВНЫХ (вкл. приостановленные) — для
                      дисплея «Ежедневная стоимость» (паритет со старым
                      calculate_effective_daily_cost);
      daily_active  — Σ цены АКТИВНЫХ платных подневных (вход forecast_days_left;
                      месячные сюда НЕ амортизируются — идут парами);
      monthly_prices— цены активных платных МЕСЯЧНЫХ (для effective_daily_cost — дисплей);
      monthly_pairs — [(days_until_charge, price)] на КАЖДУЮ активную платную месячную
                      (вход forecast_days_left);
      monthly_days_left — макс. дней предоплаты среди активных месячных (None если нет);
      has_paid      — списывается ли что-то дальше (daily_active>0 ИЛИ есть monthly_pairs).

    Приведение к дню (цена/30) и симуляцию делает вызывающий через core.utils
    (effective_daily_cost / forecast_days_left). Бонусные/пробные (is_bonus) и
    месячные без валидного тира — бесплатны, в расчёт не идут. Чистая (now и сетку
    передаём снаружи) → тест=бой."""
    now = now or datetime.now(UTC)
    daily_all = 0.0
    daily_active = 0.0
    monthly_prices: list[float] = []
    monthly_pairs: list[tuple[int, float]] = []
    dues: list[int] = []
    for r in (device_rows or ()):
        if r.get("is_bonus", False):
            continue                           # бонус/пробное — бесплатно
        period = (r.get("billing_period") or "day")
        paused = bool(r.get("is_paused", False))
        if period == "month":
            if paused:
                continue                       # приостановленная месячная не продлевается
            grid = effective_tier_prices(r.get("price_tiers"), default_grid)
            mp = bypass_price(int(r.get("user_count", 1) or 1), grid)
            if mp is None or float(mp) <= 0:
                continue                       # нет валидного тира → цену не прогнозируем
            price = float(mp)
            monthly_prices.append(price)
            exp = r.get("expires_at")
            due = 0
            if exp is not None:
                if getattr(exp, "tzinfo", None) is None:
                    exp = exp.replace(tzinfo=UTC)
                due = max(0, (exp - now).days)
            monthly_pairs.append((due, price))
            dues.append(due)
        else:                                  # подневной
            ppd = r.get("price_per_day")
            if ppd is None:
                ppd = r.get("plan_price")
            if ppd is None:
                ppd = price_per_device
            try:
                ppd = max(0.0, float(ppd))
            except (TypeError, ValueError):
                continue
            daily_all += ppd
            if not paused:
                daily_active += ppd
    return {
        "daily_all": round(daily_all, 2),
        "daily_active": round(daily_active, 2),
        "monthly_prices": monthly_prices,
        "monthly_pairs": monthly_pairs,
        "monthly_days_left": (max(dues) if dues else None),
        "has_paid": daily_active > 0 or bool(monthly_pairs),
    }


def plan_price_label(billing_period, price_per_day, tiers_grid) -> str:
    """Подпись цены тарифа для списка/страницы тарифов. Подневный →
    «X.XX ₽/день»; месячный → «от N ₽/мес» (минимальный тир сетки) либо
    «помесячно», если сетка пуста. `tiers_grid` — уже эффективная карта
    {N: цена} (plan.price_tiers поверх business_settings). Тестируемо без БД."""
    if billing_period == "month":
        prices = []
        for _k, v in (tiers_grid or {}).items():
            try:
                prices.append(float(v))
            except (TypeError, ValueError):
                continue
        if prices:
            return f"от {int(min(prices))} ₽/мес"
        return "помесячно"
    return f"{float(price_per_day or 0):.2f} ₽/день"


def bypass_speed_mbit(user_count: int, base_mbit: float = 5.0,
                      step_mbit: float = 2.5) -> float:
    """Общий кап скорости на ПОДПИСКУ (Мбит/с) при N юзерах: base + step·(N−1).
    1→5, 2→7.5, 5→15. Делится между устройствами клиента. N клампится к ≥1.
    Ставится на клиенте 3x-ui (поле лимита скорости) при провижене/смене тира."""
    n = max(1, int(user_count or 1))
    return float(base_mbit) + float(step_mbit) * (n - 1)


def hwid_decision(known_hwids, incoming_hwid: str, cap: int) -> tuple[bool, bool]:
    """TOFU-решение для N-HWID замка обход-подписки (расширение одиночного
    HWID-замка проекта 1→N). Возвращает (allowed, register):

      • incoming уже среди known → (True, False)  — знакомое устройство.
      • свободный слот (len(known) < cap) → (True, True)  — регистрируем hwid.
      • слоты заняты (len(known) ≥ cap) → (False, False) — лимит юзеров исчерпан.

    Пустой incoming_hwid → (True, False): не блокируем клиентов без hwid (как и
    одиночный SUB_HWID-замок — он тоже мягок к отсутствию hwid)."""
    incoming = (incoming_hwid or "").strip()
    if not incoming:
        return True, False
    known = set(known_hwids or ())
    if incoming in known:
        return True, False
    if len(known) < max(1, int(cap or 1)):
        return True, True
    return False, False


def pick_front(fronts, user_id) -> dict | None:
    """Стики-выбор CDN-фронта для юзера: детерминирован по hash(user_id), ровно
    распределяет юзеров по ВКЛЮЧЁННЫМ фронтам (мульти-провайдер Yandex/Selectel/
    Timeweb). Стабильная сортировка по domain → один и тот же набор фронтов даёт
    один и тот же выбор для юзера (стики). fronts — список dict с ключами domain,
    uplink_method, enabled. Пустой/все выключены → None."""
    enabled = [f for f in (fronts or []) if f.get("enabled", True)]
    if not enabled:
        return None
    enabled = sorted(enabled, key=lambda f: str(f.get("domain", "")))
    h = int(hashlib.sha256(str(user_id).encode()).hexdigest(), 16)
    return enabled[h % len(enabled)]


def exit_path(server_id, prefix: str = "/exit-") -> str:
    """Путь на origin для конкретной exit-ноды (per-exit inbound на origin).
    Так выходной IP не меняется при failover: reserve «Нидерланды» →
    /exit-<nl_id> → origin → NL-exit."""
    return f"{prefix}{server_id}"


def plain_host_labels(*, origin_domain: str, cdn_domain: str,
                      allowed: str) -> list[tuple[str, str]]:
    """Пары `(host, label)` для per-exit plain-ссылок обхода — по флагу
    `SUB_BYPASS_PLAIN_HOSTS` (`own`/`cdn`/оба, comma-sep). `own` = свой домен origin
    (прямой тест тоннеля origin→exit без CDN), `cdn` = CDN-фронт (боевой путь). Пустой/
    отсутствующий домен — пропускаем. Порядок: сначала own, затем cdn. Тест=бой."""
    want = {t.strip().lower() for t in str(allowed or "").split(",") if t.strip()}
    out: list[tuple[str, str]] = []
    od = (origin_domain or "").strip()
    cd = (cdn_domain or "").strip()
    if "own" in want and od:
        out.append((od, "свой домен"))
    if "cdn" in want and cd:
        out.append((cd, "CDN"))
    return out


def build_cdn_ctx(*, uuid: str, front: dict | None,
                  built_in_reserve: bool, cdn_standalone: bool,
                  auto_suffix: str, svoboda_name: str,
                  path_prefix: str = "/exit-") -> dict | None:
    """Собрать cdn_ctx для xray_json.build_subscription из выбранного фронта.
    None → фронтов нет (обход не подмешиваем, подписка как обычная). Числа/имена
    (auto_suffix, svoboda_name) — из business_settings, не хардкод в вызывающем."""
    if not front or not front.get("domain"):
        return None
    return {
        "uuid": uuid,
        "front_domain": front.get("domain"),
        "uplink_method": front.get("uplink_method"),
        "built_in_reserve": bool(built_in_reserve),
        "cdn_standalone": bool(cdn_standalone),
        "auto_suffix": auto_suffix,
        "svoboda_name": svoboda_name,
        "path_for": lambda s: exit_path(s.get("id"), path_prefix),
    }


def strip_origin(server_filter, origin_ids) -> set | None:
    """Убрать origin-мосты из набора «нормальных» серверов /sub — их отдаём
    ТОЛЬКО как СВОБОДА (cdn_ctx), не отдельным JSON-контейнером (инбаунд from-cdn
    без TLS, как контейнер бесполезен). server_filter=None (легаси = все серверы)
    → None. Пустой результат (был только мост) → None (нормальных контейнеров
    нет, будет одна СВОБОДА). Пустой origin_ids → возвращаем набор как есть."""
    if server_filter is None:
        return None
    rest = {s for s in server_filter if s not in (origin_ids or set())}
    return rest or None


def sub_cdn_ctx(*, enabled: bool, device_id: str, is_bypass: bool,
                built_in_reserve: bool, cdn_standalone: bool,
                front: dict | None, auto_suffix: str, svoboda_name: str,
                path_prefix: str = "/exit-") -> dict | None:
    """cdn_ctx для горячего пути /sub. None (обход НЕ подмешиваем — паритет с
    обычной подпиской) если: фича off, тариф не bypass, оба флага
    (built_in_reserve/cdn_standalone) off, или нет активного фронта.
    uuid клиента = device_id: `devices.id` — это VLESS UUID, и тем же id клиент
    провижнится на инбаунд `from-cdn` origin-ноды, так что /sub не нужен
    отдельный lookup UUID в панели. Тонкая тестируемая обёртка над build_cdn_ctx
    (гейт вынесен из web.py, чтобы flag-off parity проверялся тестом)."""
    if not (enabled and is_bypass and (built_in_reserve or cdn_standalone)):
        return None
    return build_cdn_ctx(
        uuid=device_id, front=front,
        built_in_reserve=built_in_reserve, cdn_standalone=cdn_standalone,
        auto_suffix=auto_suffix, svoboda_name=svoboda_name, path_prefix=path_prefix,
    )


# ── месячный биллинг (отдельная ветка, НЕ подневная) ────────────────────────
def next_monthly_expiry(now: datetime, current_expiry: datetime | None = None,
                        hour: int = 12, feb_fallback_days: int = 30,
                        skip_first_day: bool = False) -> datetime:
    """Новый срок месячной подписки: тот же день СЛЕДУЮЩЕГО месяца в `hour`:00
    (8 марта → 8 апреля 12:00). Продлеваем от текущего expiry, если он в будущем
    (не теряем оплаченные дни), иначе от now (новая покупка / протухло).

    ХАРДКОД по требованию: если базовый месяц — февраль (короткий) ИЛИ день не
    существует в целевом месяце (напр. 31-е → 30-дневный месяц), берём
    +`feb_fallback_days` дней (дефолт 30), чтобы клиент не терял дни.

    skip_first_day=True → сегодняшний день (день покупки) НЕ входит в оплаченный
    месяц: срок сдвигается на +1 день (месяц идёт «с завтра»). Только для АКТИВАЦИИ
    месячного (новое устройство / смена daily→month) — в отличие от дневного, где
    считается остаток дня. Для ПРОДЛЕНИЯ (worker, от current_expiry) и смены кол-ва
    пользователей НЕ используется."""
    base = current_expiry if (current_expiry and current_expiry > now) else now
    if base.month == 2:
        target = base + timedelta(days=feb_fallback_days)
    else:
        y = base.year + (1 if base.month == 12 else 0)
        m = 1 if base.month == 12 else base.month + 1
        last_day = calendar.monthrange(y, m)[1]
        if base.day > last_day:
            target = base + timedelta(days=feb_fallback_days)
        else:
            target = base.replace(year=y, month=m)
    target = target.replace(hour=hour, minute=0, second=0, microsecond=0)
    if skip_first_day:
        target = target + timedelta(days=1)
    return target


def pick_front_round_robin(fronts, counter: int) -> dict | None:
    """Round-robin выбор CDN-фронта из упорядоченного списка по внешнему счётчику
    (напр. Redis INCR по origin_server_id). Пустой список → None. Чистая функция:
    состояние (счётчик) держит вызывающий, тут только индекс по кругу."""
    fs = [f for f in (fronts or []) if f and f.get("domain")]
    if not fs:
        return None
    return fs[int(counter) % len(fs)]


def front_params(front: dict | None, defaults: dict) -> dict:
    """Параметры механизма обхода для фронта: front.params (JSON из карточки
    CDN-фронта в админке) поверх дефолтов из config (SUB_CDN_*). Так смену
    механизма (path/uplink/padding/sc*) делают в UI, а не в коде. Ключ
    uplink_method берём и из колонки front.uplink_method (обратная совместимость)."""
    out = dict(defaults or {})
    if front:
        if front.get("uplink_method"):
            out["uplink_method"] = front["uplink_method"]
        p = front.get("params")
        if isinstance(p, dict):
            out.update({k: v for k, v in p.items() if v is not None})
    return out


def resolve_origin_fronts(origin_ids, fronts, sticky_front_id, counter: int,
                          defaults: dict) -> tuple[dict, int | None]:
    """Сопоставить каждой origin-ноде тарифа её CDN-фронт (новая модель обхода:
    origin-сервер = член пула, балансировщик его выбирает, а в /sub он рендерится
    как CDN-контейнер с именем = display_name сервера).

    Для каждого origin_id берём ВКЛЮЧЁННЫЕ фронты этой ноды (cdn_fronts.origin_server_id).
    Выбор фронта:
      • закреплённый (sticky_front_id, из devices.cdn_front_id) если он принадлежит
        этой ноде и ещё включён — профиль клиента не прыгает между refresh'ами;
      • иначе round-robin по внешнему счётчику (counter, напр. Redis INCR) — домены
        раздаются «по кругу», ровно распределяя устройства между фронтами ноды.

    Возврат (origin_map, persist_front_id):
      • origin_map: {origin_id: {"front_id", "front_domain", "params"(merged)}} —
        только ноды, у которых нашёлся фронт;
      • persist_front_id: id фронта для записи в devices.cdn_front_id, если стики
        ещё не был закреплён (иначе None — ничего не пишем).

    Числа/пути (path/uplink/padding) — из defaults (config SUB_CDN_*) с оверрайдом
    из front.params (карточка фронта в админке), без хардкода в вызывающем."""
    by_origin: dict = {}
    for f in (fronts or []):
        if not f or not f.get("domain"):
            continue
        by_origin.setdefault(f.get("origin_server_id"), []).append(f)

    sticky = None
    if sticky_front_id:
        sticky = next((f for f in (fronts or [])
                       if f and f.get("id") == sticky_front_id and f.get("domain")), None)

    out: dict = {}
    for i, oid in enumerate(sorted(origin_ids or [])):
        cands = by_origin.get(oid) or []
        if not cands:
            continue
        chosen = None
        if sticky is not None and sticky.get("origin_server_id") == oid:
            chosen = sticky
        if chosen is None:
            chosen = pick_front_round_robin(cands, counter + i)
        if not chosen:
            continue
        out[oid] = {
            "front_id": chosen.get("id"),
            "front_domain": chosen.get("domain"),
            "params": front_params(chosen, defaults),
            "template": chosen.get("template") or "",  # имя CDN-шаблона (блоб резолвит web.py)
        }

    # Закрепляем выбор в devices.cdn_front_id только если стики ещё не стоял
    # (или протух): берём фронт наименьшей origin-ноды как первичный.
    persist = None
    if sticky is None and out:
        persist = out[sorted(out.keys())[0]]["front_id"]
    return out, persist


def bypass_role_fronts(fronts) -> list:
    """Фронты роли ОБХОД (role_bypass): участвуют в АВТО-дублях/СВОБОДЕ. Легаси-
    строки без колонки (миграция ещё не прошла / тест) считаем role_bypass=True —
    прежнее поведение (все боевые фронты шли в обход). Чистая, тест=бой."""
    return [f for f in (fronts or [])
            if f and f.get("domain") and f.get("role_bypass", True)]


def sub_role_fronts(fronts) -> list:
    """Фронты роли ПОДПИСКА (role_sub): домен-хост URL /sub (Часть 2). Легаси без
    колонки — role_sub=False (по умолчанию фронт НЕ отдаётся как хост подписки).
    Фильтруем выключенные/без домена. Чистая, тест=бой."""
    return [f for f in (fronts or [])
            if f and f.get("domain") and f.get("role_sub", False)]


def fronts_for_plan(fronts, plan_id) -> list:
    """Фронты (role_sub-хост подписки), доступные тарифу `plan_id`. Правило как у
    edge_domains.domains_for_plan: фронт БЕЗ пер-тарифных привязок (`plan_ids` пуст)
    доступен ВСЕМ тарифам; иначе — только если plan_id в его `plan_ids`. plan_id=None
    (нет тарифа у устройства) → не фильтруем (отдаём как есть). Чистая, тест=бой."""
    if plan_id is None:
        return [f for f in (fronts or []) if f and f.get("domain")]
    pid = int(plan_id)
    out = []
    for f in (fronts or []):
        if not f or not f.get("domain"):
            continue
        pids = f.get("plan_ids") or []
        if not pids or pid in {int(x) for x in pids}:
            out.append(f)
    return out


def distribute_exit_fronts(origin_id, bypass_fronts, auto_exit_ids,
                           sticky_front_id, counter: int,
                           defaults: dict) -> tuple[dict, dict | None, int | None]:
    """Раздать CDN-фронты (role_bypass) ОДНОЙ origin-ноды по авто-дублям exit'ов
    устройства: каждому следующему exit — следующий фронт по кругу. Старт — от
    закреплённого фронта (sticky devices.cdn_front_id) либо RR-счётчика.

    Смысл (по требованию): балансировщик выбирает origin-ноду; из неё берётся по
    одному подключению на каждый дублируемый exit; если у ноды ≥2 CDN и у клиента
    >1 авто-дубля — клиенту отдаются РАЗНЫЕ CDN (по одному на дубль). 1 дубль → 1
    CDN (следующий за последним розданным). Какие exit'ы — решено выше; тут
    распределяется только АДРЕС CDN.

    origin_id       — выбранная origin-нода.
    bypass_fronts   — ВКЛЮЧЁННЫЕ role_bypass фронты (любых origin; фильтруем тут).
    auto_exit_ids   — server_id авто-дублей (порядок детерминируем сортировкой).
    sticky_front_id — devices.cdn_front_id (пин старта, чтоб профиль не прыгал).
    counter         — внешний RR-счётчик (Redis INCR) при отсутствии стики.
    defaults        — SUB_CDN_* дефолты для front_params.

    Возврат (primary, by_exit, persist_front_id):
      primary: {front_id, front_domain, params, template} стартового фронта (для
               СВОБОДЫ/идентичности контейнера), None если у origin нет role_bypass;
      by_exit: {exit_id: {front_id, front_domain, params, template}} по дублям;
      persist_front_id: стартовый фронт для записи в devices.cdn_front_id (если
               стики не стоял / протух), иначе None."""
    cands = [f for f in (bypass_fronts or [])
             if f and f.get("domain") and f.get("origin_server_id") == origin_id]
    if not cands:
        return None, {}, None
    n = len(cands)
    start = None
    if sticky_front_id:
        for i, f in enumerate(cands):
            if f.get("id") == sticky_front_id:
                start = i
                break
    persist = None
    if start is None:
        start = int(counter) % n
        persist = cands[start].get("id")

    def _spec(f):
        return {"front_id": f.get("id"), "front_domain": f.get("domain"),
                "params": front_params(f, defaults), "template": f.get("template") or ""}

    primary = _spec(cands[start])
    by_exit = {}
    for j, eid in enumerate(sorted(auto_exit_ids or [])):
        by_exit[eid] = _spec(cands[(start + j) % n])
    return primary, by_exit, persist


_SUB_PATH_RE = re.compile(r"^[A-Za-z0-9]{8}$")


def valid_sub_path(s: str) -> str:
    """Валидный путь подписки (Часть 2): РОВНО 8 букв/цифр, без символов/слэшей.
    Нормализует (strip), не подходит → '' (→ отдаём легаси /sub). Чистая, тест=бой."""
    s = (s or "").strip()
    return s if _SUB_PATH_RE.match(s) else ""


def build_sub_url(device_id: str, *, base_url: str, sub_path: str = "",
                  sub_front_domain: str | None = None, enabled: bool = False) -> str:
    """URL подписки устройства.

    enabled (SUB_HOST_CDN_ENABLED) И задан 8-символьный sub_path → НОВЫЙ путь:
      • есть домен CDN-подписки (role_sub, sticky) → `https://<cdn>/<sub_path>/<id>`
        (CDN фронтит origin→master; при блокировке CDN A-запись переназначают на
        мастер и ссылка продолжает работать);
      • нет домена → мастер новым путём `<base_url>/<sub_path>/<id>`.
    Иначе — ЛЕГАСИ `<base_url>/sub/<id>` (старые ссылки живут вечно). Чистая, тест=бой."""
    base = (base_url or "").rstrip("/")
    if enabled and sub_path:
        if sub_front_domain:
            d = sub_front_domain.strip().rstrip("/")
            if d:
                return f"https://{d}/{sub_path}/{device_id}"
        return f"{base}/{sub_path}/{device_id}"
    return f"{base}/sub/{device_id}"


def pick_sub_front(sub_fronts, sticky_sub_front_id, counter: int) -> tuple[dict | None, int | None]:
    """Выбрать ПОДПИСНОЙ CDN-фронт (role_sub) для устройства — хост URL /sub.
    Закреплённый (devices.sub_front_id) если ещё включён; иначе round-robin по
    счётчику (ротация по клиентам). Назначается при создании ключа и при «Обновить
    ключ» (ссылка/QR всё равно меняются). Нет role_sub фронтов → (None, None) →
    URL остаётся на мастере (service.invalid).

    Возврат (front, persist_sub_front_id): front={id, domain, ...} или None;
    persist — id для записи в devices.sub_front_id, если стики не стоял, иначе None.
    Чистая, тест=бой."""
    fs = [f for f in (sub_fronts or []) if f and f.get("domain")]
    if not fs:
        return None, None
    if sticky_sub_front_id:
        for f in fs:
            if f.get("id") == sticky_sub_front_id:
                return f, None
    chosen = fs[int(counter) % len(fs)]
    return chosen, chosen.get("id")


def split_fronts_by_testing(fronts) -> tuple[list, list]:
    """Разделить CDN-фронты на БОЕВЫЕ (идут в АВТО-дубли/СВОБОДУ) и ТЕСТИРУЕМЫЕ
    (`testing=TRUE` → отдельные контейнеры «Тестирование»). Фронты без домена
    отбрасываем. Порядок сохраняем (list_fronts уже отсортирован). Чистая,
    тест=бой: и /sub, и тесты зовут ровно её, чтобы тестовый фронт НИКОГДА не
    попал в боевую ротацию обхода."""
    prod, test = [], []
    for f in (fronts or []):
        if not f or not f.get("domain"):
            continue
        (test if f.get("testing") else prod).append(f)
    return prod, test


def testing_front_containers(fronts_test, origin_id, *, path, defaults,
                             name: str, valid_paths=None) -> list[dict]:
    """Спеки контейнеров «Тестирование» для origin-ноды: по одному на КАЖДЫЙ
    тестируемый фронт ЭТОЙ ноды (несколько тестовых → несколько контейнеров;
    имена суффиксируются -1/-2…, как дубли в build_subscription).

    Путь инбаунда origin, через который туннелим тест, выбирается ПЕР-ФРОНТ:
      • `front.test_path` (карточка фронта) — если задан и существует среди
        `valid_paths` (реальные пути инбаундов origin, из get_origin_exit_links) →
        тест идёт через ЭТОТ конкретный инбаунд (в т.ч. служебный без маркера
        `| #id`), клиент довешивается на него при провижне;
      • иначе — `path` (общий СВОБОДА-вход origin, прежнее поведение / фолбэк для
        невалидного test_path).
    `valid_paths=None` → проверку существования не делаем (тест-режим без карты
    инбаундов) — test_path применяется как есть. Фронт без годного пути
    (ни test_path, ни `path`) пропускается.

    Механизм обхода каждого теста — свой (front_params: колонка uplink_method +
    params поверх дефолтов SUB_CDN_*), как у боевых фронтов. Чистая, тест=бой."""
    cands = [f for f in (fronts_test or [])
             if f and f.get("domain") and f.get("origin_server_id") == origin_id]
    # Разрешаем путь каждому фронту ДО нумерации, чтобы пропущенные не оставляли
    # дырок в суффиксах -1/-2.
    resolved: list[tuple[dict, str]] = []
    for f in cands:
        tp = (f.get("test_path") or "").strip()
        if tp and (valid_paths is None or tp in valid_paths):
            use = tp
        else:
            use = path
        if use:
            resolved.append((f, use))
    out: list[dict] = []
    for i, (f, use) in enumerate(resolved):
        out.append({
            "name": name if len(resolved) == 1 else f"{name}-{i + 1}",
            "front_domain": f.get("domain"),
            "front_params": front_params(f, defaults),
            "path": use,
            "template": f.get("template") or "",  # имя CDN-шаблона (блоб резолвит web.py)
            # test_uuid задан → контейнер использует ЕГО (не UUID устройства); клиента
            # на тест-инбаунд НЕ довешиваем (владелец держит этот UUID на инбаунде сам).
            "uuid": (f.get("test_uuid") or "").strip() or None,
        })
    return out


def monthly_renewal_decision(now: datetime, expires_at: datetime | None,
                             auto_renew: bool, price, balance) -> tuple[str, Decimal]:
    """Решение по месячной БС-подписке на прогоне воркера. Возврат
    (action, charge):
      • expires_at в будущем              → ('keep', 0)   — ещё оплачено.
      • протухло + auto_renew + баланс≥цены → ('renew', price) — списать и продлить.
      • протухло, иначе                    → ('expire', 0) — отключить (hard-stop).
    Отдельная ветка от подневного _BULK_BILLING_SQL (там месячные исключены)."""
    if expires_at is not None and expires_at > now:
        return ("keep", Decimal("0"))
    if auto_renew and price is not None:
        try:
            if Decimal(str(balance)) >= Decimal(str(price)):
                return ("renew", Decimal(str(price)))
        except (TypeError, ValueError):
            pass
    return ("expire", Decimal("0"))


def plan_monthly_actions(rows, now: datetime, tier_prices=None, *,
                         deferred: bool = False) -> list[dict]:
    """Чистое решение месячного воркера по списку устройств (тест = бой). rows —
    итерируемое mapping'ов с ключами device_id, user_id, expires_at, auto_renew,
    user_count, balance, was_paused, **price_tiers** (сетка ТАРИФА, JSONB-строка/dict).
    Возврат: [{device_id, user_id, action, charge, new_expiry|None}] — action из
    monthly_renewal_decision, цена по сетке ТАРИФА (user_count → price_tiers; тир
    без цены, напр. 3 отсутствует в сетке тарифа → expire). Воркер применяет ровно
    это, сам не считает.

    ⚠️ Цена — ИСКЛЮЧИТЕЛЬНО из сетки тарифа каждого устройства (`price_tiers`),
    через `effective_tier_prices` (требование владельца окт-2026). Глобальная сетка
    НЕ источник: параметр `tier_prices` оставлен для совместимости вызова и
    ИГНОРИРУЕТСЯ. Нет сетки у тарифа → тир не продаётся → expire (не откат на дефолт).

    ⚠️ `deferred=True` (DEFERRED_ACTIVATION_ENABLED): УЖЕ приостановленную подписку
    (`was_paused`) воркер НЕ трогает — action `'hold'` (no-op). Возобновление
    приостановленной месячной — ТОЛЬКО по первому /sub (`resume_device_on_sub`), а
    не ночным прогоном: иначе sihabypass в 05:00 списал бы месяц БЕЗ реального
    подключения юзера (и мимо правила «резюм по /sub»). Заодно убирает лишний
    ночной bulkDisable давно-истёкших (их action был 'expire' → ре-дизейбл каждую
    ночь). АКТИВНУЮ (не paused) месячную при истечении продлеваем как и прежде
    (это обычный авто-ренью используемой подписки, не воскрешение мёртвой)."""
    out: list[dict] = []
    for r in rows:
        dox = bool(r.get("delete_on_expiry"))
        # delete_on_expiry (помечена «Удалить») обходит hold: её не держим, а удаляем
        # по истечении оплаченного месяца (ниже action→'delete').
        if deferred and bool(r.get("was_paused")) and not dox:
            out.append({
                "device_id": r.get("device_id"), "user_id": r.get("user_id"),
                "action": "hold", "charge": Decimal("0"), "new_expiry": None,
            })
            continue
        # Тиры ТОЛЬКО из сетки тарифа (per-row price_tiers), НЕ из глобальной.
        grid = effective_tier_prices(r.get("price_tiers"))
        price = bypass_price(int(r.get("user_count") or 1), grid)
        action, charge = monthly_renewal_decision(
            now, r.get("expires_at"), bool(r.get("auto_renew", True)),
            price, r.get("balance"),
        )
        # Отложенное удаление: подписка помечена «Удалить» и оплаченный месяц кончился
        # (decision != 'keep' → истекла; dox-подписка auto_renew=FALSE → не 'renew') →
        # УДАЛЯЕМ, а не паузим. В пределах оплаченного периода ('keep') — не трогаем.
        if dox and action != "keep":
            action, charge = "delete", Decimal("0")
        new_expiry = (next_monthly_expiry(now, r.get("expires_at"))
                      if action == "renew" else None)
        out.append({
            "device_id": r.get("device_id"), "user_id": r.get("user_id"),
            "action": action, "charge": charge, "new_expiry": new_expiry,
        })
    return out


def monthly_resume_price(user_count, price_tiers, tier_prices=None):
    """Цена возобновления МЕСЯЧНОГО устройства (Decimal|None) = месяц по сетке
    ТАРИФА (тир = user_count). None → тир не продаётся (нет сетки у тарифа / пропуск
    тира) → возобновление недоступно. Ровно та же цена, что месячное продление
    (`monthly_renewal_decision`/add_device), НЕ подневная pro-rata. Чистая, тест=бой.
    ⚠️ `tier_prices` (глобальная сетка) БОЛЬШЕ НЕ источник — цена только из сетки
    тарифа (`price_tiers`); параметр оставлен для совместимости и игнорируется."""
    grid = effective_tier_prices(price_tiers)
    return bypass_price(int(user_count or 1), grid)


def monthly_resume_on_topup(price, balance) -> bool:
    """Возобновлять ли МЕСЯЧНОЕ устройство с ✓автопродлением при пополнении баланса
    (мгновенно, как подневные): цена месяца задана, СТРОГО > 0 и баланса хватает.
    price None/≤0 (СВОБОДА free, `price_per_day=0`) → False — иначе истёкшее бесплатное
    устройство воскресало бы на любое пополнение (боевой баг окт-2026). Чистая, тест = бой."""
    if price is None:
        return False
    try:
        p = Decimal(str(price))
        return p > 0 and Decimal(str(balance)) >= p
    except (TypeError, ValueError, ArithmeticError):
        return False


def monthly_expire_note(device_short, auto_renew: bool = True) -> tuple[str, str]:
    """(title, description) для amount-0 записи в историю (transactions type='action')
    при остановке истёкшей МЕСЯЧНОЙ подписки (обход/СВОБОДА) — чтобы стоп был виден в ЛК
    (`plan_monthly_actions` → action='expire'). Причина: не хватило денег (auto_renew) или
    снятое автопродление. Чистая, тест = бой."""
    short = str(device_short or "—")
    reason = ("Недостаточно средств для продления — подписка приостановлена. "
              "Пополните счёт для возобновления." if auto_renew
              else "Автопродление выключено — подписка приостановлена.")
    return ("Месячная подписка остановлена", f"Устройство {short}: {reason}")


def monthly_renew_note(plan_name, device_short, user_count=1) -> tuple[str, str]:
    """(title, description) для записи СПИСАНИЯ при продлении месячной подписки
    (`plan_monthly_actions` → action='renew'). Показываем РЕАЛЬНЫЙ тариф и число
    пользователей (тир) вместо хардкода «Обход/БС — месяц»: из истории видно, за что
    списано, и месячная БЕЗ обхода не пишет «Обход/БС». Чистая, тест = бой."""
    name = str(plan_name or "").strip() or "Месячная подписка"
    short = str(device_short or "—")
    try:
        n = max(1, int(user_count or 1))
    except (TypeError, ValueError):
        n = 1
    return (f"{name} — месяц",
            f"Продление месячной подписки {short} · {devices_label(n)}")


def effective_quota_gb(base_gb, bonus_gb):
    """Итоговый лимит трафика подписки (ГБ) = квота тарифа + докупленные ГБ.
    Ставится в totalGB клиента 3x-ui (нативный hard-stop). base_gb None → 0.
    Дробные ГБ суммируются (0.5 квота + 2 докупка → 2.5), целое → int."""
    return _clean_gb(_num_gb(base_gb) + _num_gb(bonus_gb))


_GB_BYTES = 1024 ** 3


def quota_bytes(gb) -> int:
    """ГБ → байты для totalGB клиента 3x-ui (нативный hard-stop). <=0 → 0
    (в 3x-ui totalGB=0 = без лимита; для БС всегда задаём >0 из тарифа+докупки).
    Дробная квота (0.5 ГБ → 536870912 байт) поддерживается — округл. до байта."""
    return int(round(_num_gb(gb) * _GB_BYTES))


def quota_progress(used_bytes, total_gb) -> dict:
    """Прогресс по квоте для UI (бар в ЛK / строка на карточке): байты
    использованного трафика + итоговая квота (ГБ) → {used_gb, total_gb, percent}.
    used_gb округляем до 0.01 ГБ; percent — целое, клампится в [0,100]
    (total 0 → percent 0, «без лимита»). total_gb дробный сохраняется. Тест=бой."""
    ub = max(0, int(used_bytes or 0))
    total = _num_gb(total_gb)
    used_gb = round(ub / _GB_BYTES, 2)
    percent = min(100, round(used_gb / total * 100)) if total > 0 else 0
    return {"used_gb": used_gb, "total_gb": _clean_gb(total), "percent": percent}


def carry_bonus_gb(used_gb, base_gb, bonus_gb):
    """Сколько ГБ докупленного пакета переносится на следующий месяц при сбросе.

    Вариант A (подтверждён): тарифная квота `base` — бесплатная, обновляется
    каждый месяц (не переносится). Докупленный пакет `bonus` тратится ТОЛЬКО на
    трафик СВЕРХ квоты и переносится, пока не израсходуется (не сгорает).

        consumed_bonus = max(0, used − base)      # трафик сверх квоты
        new_bonus      = max(0, bonus − consumed_bonus)

    Пример (квота 20, перенос 3 → totalGB 23): used 19 → consumed 0 → перенос 3
    (неиспользованная квота НЕ переносится); used 21 → consumed 1 → перенос 2.
    Все величины — целые ГБ (used берём floor от байт панели: частичный ГБ сверх
    квоты не режем, пока не набежит полный — в пользу клиента). Тестируемо."""
    used = _num_gb(used_gb)
    base = _num_gb(base_gb)
    bonus = _num_gb(bonus_gb)
    consumed_bonus = max(0.0, used - base)
    return _clean_gb(max(0.0, bonus - consumed_bonus))


def gb_pack_rows(packs) -> list[list[int]]:
    """Разбить пресеты докупки на ряды кнопок: 2→[2], 3→[3], 4→[2,2], иначе по 3
    в ряд. Кнопка «Другое» вешается вызывающим отдельным рядом. Чистая (тест)."""
    ps = [int(p) for p in (packs or []) if p]
    n = len(ps)
    if n <= 3:
        return [ps] if ps else []
    if n == 4:
        return [ps[:2], ps[2:]]
    return [ps[i:i + 3] for i in range(0, n, 3)]


def gb_purchase_price(gb, price_per_gb) -> float:
    """Цена докупки N ГБ = N × ₽/ГБ (округл. до копейки). Чистая функция —
    цена берётся из business_settings (`overage_price_per_gb`), без хардкода."""
    n = max(0, int(gb or 0))
    return round(n * float(price_per_gb or 0), 2)


def bypass_limits(base_quota_gb, bonus_gb=0) -> dict:
    """Лимиты клиента для провижена BS-устройства на инбаунд from-cdn:
    totalGB = (квота тарифа + докупка) в байтах — нативный hard-stop 3x-ui;
    limitIp = 0 — без IP-лимита (обход ограничиваем по xHWID, не по IP).
    Передаётся как `limits` в xray_api.add_client_to_all_servers."""
    return {
        "totalGB": quota_bytes(effective_quota_gb(base_quota_gb, bonus_gb)),
        "limitIp": 0,
    }
