"""Ленивая активация подписки (эпик окт-2026) — ЧИСТЫЕ решения.

Модель: подписка создаётся БЕЗ списания (`devices.activated_at IS NULL` = pending),
провижена на xray. Деньги списываются при ПЕРВОМ `GET /sub/{id}` (приложение тянет
конфиг) — pro-rata за остаток суток НА ТОТ момент (подневный) / цена по сетке
(месячный) / 0 (free/бонус). Хватает → активируем (`activated_at=NOW()`), пишем
в историю «Активирована подписка». Не хватает → остаётся pending + пауза с lifeline;
следующий /sub с деньгами активирует. Гейт — `config.DEFERRED_ACTIVATION_ENABLED`.

Здесь — только чистые функции (без БД), чтобы тестируемый путь = боевой
(`tests/test_activation.py`). Тяжёлая часть (списание + смена состояния под
advisory-lock) — `device_service.activate_device`; хук в `web._get_subscription_impl`.
"""
from __future__ import annotations

from datetime import datetime

from stores import bypass as _bypass
from stores import hwid_connections as _hwid
from stores import prorate as _prorate


def is_pending(device: dict) -> bool:
    """Подписка ещё не активирована (создана, но не оплачена/не запущена)."""
    return device.get("activated_at") is None


def can_activate(balance: float, required: float, *, eps: float = 0.009) -> bool:
    """Хватает ли баланса на активацию. required<=0 (free/бонус) — всегда да.
    eps — допуск на копеечную неточность float (0.009 < шаг округления 0.10₽)."""
    return required <= 0 or (float(balance) + eps) >= float(required)


def sub_wake_action(*, activated_at, is_paused: bool, stopped: bool,
                    auto_renew: bool) -> str:
    """Что делать с подпиской при входящем /sub (флаг DEFERRED_ACTIVATION_ENABLED).
    Единый источник правила «пробуждения» подписки — боевой хук в
    `web._get_subscription_impl` берёт действие отсюда (тест=бой). Возвращает:

      • 'activate' — pending (`activated_at IS NULL`): подписка создана, но ещё не
        оплачена → ПЕРВЫЙ /sub списывает и активирует (`device_service.activate_device`).
      • 'resume'   — уже активирована, но биллинг поставил на паузу
        (`is_paused`) или остановил весь ЛК (`stopped`) И включено ✓автопродление →
        возобновляем ПРИ /sub, а не при пополнении (`device_service.resume_device_on_sub`).
      • 'none'     — активна и работает (обычный путь /sub) ЛИБО на паузе/стопе с
        ✗автопродлением (юзер выключил сам → возврат только кнопкой «Возобновить»/
        тумблером, не автоматически по /sub).

    ⚠️ Возобновление перенесено с топапа на /sub намеренно: пополнил баланс + стоит
    галочка автопродления → подписка оживает при первом заходе приложения за конфигом,
    а не мгновенно на пополнении (иначе — списание на топапе И повторно при /sub)."""
    if activated_at is None:
        return "activate"
    if (bool(is_paused) or bool(stopped)) and bool(auto_renew):
        return "resume"
    return "none"


def is_free_activation(*, is_bonus: bool, has_expiry: bool,
                       is_monthly: bool) -> bool:
    """Бесплатна ли активация pending-подписки (чистая, тест=бой). Бесплатно, если
    бонус/подарок/триал (`is_bonus`) ЛИБО у ПОДНЕВНОГО тарифа уже стоит `expires_at`
    (free-клок от создания, списания нет).

    ⚠️ Платный МЕСЯЧНЫЙ тоже имеет `expires_at` (и при Части-3-сбросе в pending
    тем более) — бесплатным его считать НЕЛЬЗЯ, иначе активируется ДАРОМ. Поэтому
    expires-ветка — только для НЕ-месячных. (Нельзя опираться просто на
    «expires_at задан → free».)"""
    return bool(is_bonus) or (bool(has_expiry) and not bool(is_monthly))


def activation_amount(*, is_monthly: bool, price_per_day: float,
                      user_count: int, now: datetime,
                      prorate_enabled: bool, prorate_step: float,
                      grid: dict | None) -> float:
    """Сколько списать при активации pending-подписки (₽). Совпадает с
    `device_service.add_quote` charge_now, но считается на МОМЕНТ активации (now),
    а не создания:
      • месячный → цена по сетке тира user_count (None из сетки → 0, тариф
        недоступен для этого числа — решается выше по месту);
      • подневный → pro-rata остатка суток (полные часы до полуночи, округл. вниз
        до prorate_step) при prorate_enabled, иначе полный день.
    now — время СЕРВЕРА (datetime.now()), чтобы совпало с реальным списанием.
    Тест=бой: `tests/test_activation.py` сверяет с add_quote."""
    if is_monthly:
        # Тир ниже БАЗОВОГО тира сетки → базовый (зеркало add_quote/add_device:
        # у ПРЕМИУМ с дек-2026 сетка начинается с 2 мест, «тир 1» ≠ база).
        price = _bypass.bypass_price(
            _bypass.tier_for_new(user_count, grid or {}), grid or {})
        return 0.0 if price is None else round(float(price), 2)
    daily = round(float(price_per_day or 0), 2)
    amt = _prorate.prorate_amount(daily, now, prorate_step) if prorate_enabled else daily
    return round(float(amt), 2)


def activation_tx(device_short: str, name: str, plan_name: str,
                  amount: float, *, is_monthly: bool, hours: int | None,
                  is_free: bool) -> tuple[str, str]:
    """(title, description) транзакции «Активирована подписка» для истории.
    На подписку теперь 2 записи: «Добавлена подписка» (создание) и эта (первый /sub)."""
    title = f"Активирована подписка {device_short}"
    if is_free:
        price = "бесплатно"
    elif is_monthly:
        price = f"{amount:.2f}₽/мес"
    else:
        hrs = f", остаток дня {hours} ч" if hours is not None else ""
        price = f"{amount:.2f}₽ (тариф {plan_name}{hrs})"
    return title, f"ID {device_short} {name} — {price}"


# ────────── Неактивированная подписка: напоминания и авто-удаление ──────────
# Боевое наблюдение ноя-2026: 11 подписок (8 из них «Приветственный бонус») созданы
# 25–46 дней назад, ни одного запроса за конфигом — человек получил подписку и не
# дошёл до установки приложения. Деньги за них не списываются (биллинг пропускает
# pending), но клиент НЕ получил того, за чем пришёл. Поэтому: напоминаем в боте
# (кнопка «Активировать» → штатный выбор приложения) / письмом со ссылкой в ЛК,
# а совсем забытую подписку убираем, чтобы не висела включённой на всех нодах.
_DEFAULT_NUDGE_DAYS = (1, 3, 7)
# Часовая дорожка (бот v2): 2 ч → 12 ч → 24 ч после создания.
_DEFAULT_NUDGE_HOURS = (2, 12, 24)


def _parse_positive_csv(raw, default) -> list[int]:
    """«1,3,7» → возрастающий список целых > 0 без повторов. Мусор/пусто → default."""
    out: list[int] = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
        except ValueError:
            continue
        if v > 0:
            out.append(v)
    return sorted(set(out)) if out else sorted(set(default))


def parse_nudge_days(raw, default=_DEFAULT_NUDGE_DAYS) -> list[int]:
    """ЧИСТАЯ (тест=бой): `PENDING_ACTIVATION_NUDGE_DAYS` («1,3,7») → возрастающий
    список дней > 0 без повторов. Мусор/пусто → default."""
    return _parse_positive_csv(raw, default)


def parse_nudge_hours(raw, default=_DEFAULT_NUDGE_HOURS) -> list[int]:
    """ЧИСТАЯ (тест=бой): `PENDING_ACTIVATION_NUDGE_HOURS` («2,12,24») → возрастающий
    список ЧАСОВ > 0. Часовая дорожка — для бота v2 (раздельное версионирование):
    человек ставит приложение в тот же вечер, а не «через день», поэтому первое
    напоминание через пару часов, пока он ещё помнит, зачем оформлял подписку."""
    return _parse_positive_csv(raw, default)


def pending_age_hours(created_at: datetime, now: datetime) -> int:
    """ЧИСТАЯ: возраст подписки в ПОЛНЫХ часах. Будущая дата/мусор → 0."""
    if created_at is None or now is None:
        return 0
    c, n = created_at, now
    if c.tzinfo is None and n.tzinfo is not None:
        c = c.replace(tzinfo=n.tzinfo)
    elif n.tzinfo is None and c.tzinfo is not None:
        n = n.replace(tzinfo=c.tzinfo)
    return max(0, int((n - c).total_seconds() // 3600))


def hour_stage(age_hours: int, nudge_hours, grace_hours: int = 24) -> int:
    """ЧИСТАЯ (тест=бой): какое ЧАСОВОЕ окно напоминания наступило — самое
    ПОЗДНЕЕ достигнутое (пропущенный прогон не шлёт пачку старых подряд), 0 —
    рано/нет окон. Дедуп всё равно по ref_key, но слать надо актуальное.

    `grace_hours`: после последнего окна дорожка закрывается (последнее окно +
    grace). Иначе ПОЧАСОВОЙ прогон каждый час дёргал бы дедуп-запрос по каждой
    старой pending-подписке — на 100к юзеров это лишняя нагрузка, а нового
    напоминания всё равно не будет."""
    try:
        age = int(age_hours)
    except (TypeError, ValueError):
        return 0
    if age < 0:
        return 0
    windows = sorted(set(int(x) for x in (nudge_hours or ()) if int(x) > 0))
    if not windows:
        return 0
    if age > windows[-1] + max(0, int(grace_hours or 0)):
        return 0
    reached = [h for h in windows if h <= age]
    return reached[-1] if reached else 0


# Прежнее имя — почасовые окна нужны не только неактивированной подписке
# (ещё и напоминанию о свободных слотах), но ломать вызовы незачем.
pending_hour_stage = hour_stage


def age_phrase(hours: int) -> str:
    """ЧИСТАЯ (тест=бой): «2 часа» / «12 часов» / «сутки» / «2 дня» — сколько
    назад оформлена подписка (для текста напоминания)."""
    h = max(0, int(hours or 0))
    if h < 24:
        return f"{h} {_hwid.ru_plural(h, ('час', 'часа', 'часов'))}"
    days = h // 24
    if days == 1:
        return "сутки"
    return f"{days} {_hwid.ru_plural(days, ('день', 'дня', 'дней'))}"


def pending_age_days(created_at: datetime, now: datetime) -> int:
    """ЧИСТАЯ: возраст подписки в ПОЛНЫХ сутках. Будущая дата/мусор → 0."""
    if created_at is None or now is None:
        return 0
    c, n = created_at, now
    if c.tzinfo is None and n.tzinfo is not None:
        c = c.replace(tzinfo=n.tzinfo)
    elif n.tzinfo is None and c.tzinfo is not None:
        n = n.replace(tzinfo=c.tzinfo)
    return max(0, int((n - c).total_seconds() // 86400))


def pending_action(age_days: int, *, nudge_days: list[int] | tuple[int, ...],
                   delete_days: int) -> str:
    """ЧИСТАЯ (тест=бой): что делать с НЕАКТИВИРОВАННОЙ подпиской сегодня.

    `'delete'` — возраст дорос до `delete_days` (подписку забыли совсем);
    `'nudge:<N>'` — наступил день N из `nudge_days` (самый ПОЗДНИЙ достигнутый, чтобы
    пропущенный прогон не слал пачку старых напоминаний разом; дедуп всё равно по
    ref_key, но слать надо актуальное);
    `''` — ещё рано / между окнами.

    Удаление всегда важнее напоминания: на 9-й день шлём не «активируйте», а удаляем.
    `delete_days <= 0` → удаление выключено (только напоминания)."""
    try:
        age = int(age_days)
    except (TypeError, ValueError):
        return ""
    if age < 0:
        return ""
    try:
        dd = int(delete_days or 0)
    except (TypeError, ValueError):
        dd = 0
    if dd > 0 and age >= dd:
        return "delete"
    reached = [d for d in sorted(set(int(x) for x in (nudge_days or ()))) if 0 < d <= age]
    return f"nudge:{reached[-1]}" if reached else ""


def pending_ref_key(stage: int, device_short: str, unit: str = "") -> str:
    """ЧИСТАЯ: ключ дедупа напоминания — одно на (подписку × окно) за всю жизнь
    подписки (device_short стабилен, пересоздание даёт новый).

    `unit=""` — дневное окно (прежний формат байт-в-байт: уже разосланные
    напоминания не должны продублироваться), `unit="h"` — часовое окно бота v2
    («pending-2h-ABC12»), поэтому дорожки не пересекаются."""
    return f"pending-{int(stage)}{unit}-{str(device_short or '').strip()}"


def delete_allowed(done: int, max_per_run: int) -> bool:
    """ЧИСТАЯ (тест=бой): можно ли удалить ещё одну забытую подписку в ЭТОМ прогоне.

    Предохранитель к тумблеру из админки: удаление необратимо, а прогон раз в сутки
    — значит потолок за прогон ограничивает цену ошибочного включения (за сутки
    максимум N, а не «все сразу»). `max_per_run <= 0` → без потолка."""
    try:
        cap = int(max_per_run or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return True
    try:
        return int(done) < cap
    except (TypeError, ValueError):
        return True
