"""П.13: Промокоды — генерация, активация, cleanup.

Модель:
  • `promo_codes(code PK, bonus_amount, max_uses, current_uses, expires_at, ...)` —
    сам код. `code` в БД всегда UPPERCASE, сравнение регистро-независимое
    через `.upper().strip()` в `activate`.
  • `user_promo_activations(user_id, code, activated_at, bonus_credited)` —
    история активаций. НЕТ FK на promo_codes.code — cleanup удаляет исчерпанные
    коды, а история должна оставаться для аудита и кулдаун-проверки.

Anti-abuse:
  • Cooldown `billing_settings.promo_cooldown_seconds` (default 6h) — один юзер может
    активировать ЛЮБОЙ код не чаще раза в 6 часов.
  • `pg_advisory_xact_lock(user_id)` — сериализует параллельные попытки
    от одного юзера, отсекает race «отправил код дважды в разные вкладки».
  • Атомарный `UPDATE ... WHERE current_uses < max_uses` защищает от
    over-use (два разных юзера успели попасть на last-uses кода).
  • PRIMARY KEY(user_id, code) в activations не даёт юзеру повторно
    активировать тот же самый код.

Race-safe activation flow (одна транзакция):
  BEGIN;
  SELECT pg_advisory_xact_lock(user_id);
  -- 1. cooldown check
  SELECT activated_at FROM user_promo_activations
   WHERE user_id=$1 AND activated_at > NOW() - <cooldown>
   ORDER BY activated_at DESC LIMIT 1;
  -- if row → return {status:'cooldown', wait_seconds}
  -- 2. atomic UPDATE промокода с валидацией лимитов
  UPDATE promo_codes
     SET current_uses = current_uses + 1
   WHERE code = $2
     AND (max_uses IS NULL OR current_uses < max_uses)
     AND (expires_at IS NULL OR expires_at > NOW())
   RETURNING code, bonus_amount;
  -- 0 rows → invalid/exhausted/expired
  -- 3. INSERT activations + credit balance + transactions запись
  COMMIT;
"""

from __future__ import annotations

from core.time_utils import parse_instant, utc_now
import logging
import re
import secrets
from datetime import datetime, UTC
from decimal import Decimal

from core import config

from core import db


log = logging.getLogger(__name__)


# ─────────────── Генерация ───────────────
# Alphabet без 0/1/I/O/L — устраняем ошибки при чтении/наборе.
# 24 буквы + 8 цифр = 32 → 5^5 = 32^5 ≈ 33.5M комбинаций.
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_DEFAULT_LEN = 5
# Ручной код: только alphanumeric ASCII, длина 3-20.
_MANUAL_RE = re.compile(r"^[A-Z0-9]{3,20}$")


def generate_code(length: int = _DEFAULT_LEN) -> str:
    """Cryptographic-random код указанной длины из безопасного алфавита.
    Ре-ролл при редком совпадении с цензур-подстрокой (blocked_code_reason) —
    чтобы автосгенерированный код случайно не сложился в бранное слово."""
    for _ in range(30):
        code = "".join(secrets.choice(_ALPHABET) for _ in range(length))
        if blocked_code_reason(code) is None:
            return code
    return code  # практически недостижимо (подстроки ≥3, алфавит без гласных O/I/L)


def normalize(code: str) -> str:
    """Нормализация введённого кода: strip + upper. Всё сравнение идёт
    по нормализованному значению — юзер вводит «start », «START», «StArT»
    → всё превращается в 'START'."""
    return (code or "").strip().upper()


def eligible_bonus_for_extend(bonus_devices, now: datetime | None = None) -> list:
    """Кандидаты на продление промокодом = бонусные устройства (is_bonus, фильтруется SQL
    вызывающего), которые АКТИВНЫ (`expires_at` NULL или в будущем) И НЕ на паузе
    (`is_paused` ложно). На паузе ИСКЛЮЧАЕМ: пауза у бонус-устройства = оно
    конвертировалось в платный тариф и встало по нехватке средств → промо не должен его
    бесплатно воскрешать. Возврат — список (копии строк), отсортированный по `created_at`
    (самое старое = пробная первым). Чистая (тест=бой)."""
    now = now or utc_now()
    eligible = []
    for d in (bonus_devices or []):
        if bool(d.get("is_paused")):
            continue
        exp = d.get("expires_at")
        if exp is not None:
            exp_aware = exp if getattr(exp, "tzinfo", None) else exp.replace(tzinfo=UTC)
            if exp_aware <= now:
                continue
        eligible.append(d)
    eligible.sort(key=lambda d: (d.get("created_at") or now))
    return eligible


def pick_promo_extend_target(bonus_devices, now: datetime | None = None):
    """«Защита от дурака»: КАКОЕ одно бонусное устройство продлить, когда выбор НЕ нужен
    (ровно один активный кандидат / авто-режим). Берёт самое старое активное НЕ-на-паузе
    (= пробную подписку) из `eligible_bonus_for_extend`; нет кандидатов → None (создать
    новое). При 2+ активных кандидатах вызывающий (бот/веб) даёт ВЫБОР с подтверждением —
    см. `eligible_bonus_for_extend`. Чистая (тест=бой)."""
    eligible = eligible_bonus_for_extend(bonus_devices, now)
    return eligible[0] if eligible else None


# ─────────────── Цензура кода ───────────────
# Запрещённые ПОДСТРОКИ в РУЧНЫХ/vanity-кодах (партнёрских, админских ручных,
# подарочных — всё, что идёт через validate_manual). Матч регистро-независимый,
# по нормализованному (UPPER, ASCII) коду. Список ЗАВЕДОМО неполон — обойти можно
# транслитом/вставками; цель — закрыть ИЗВЕСТНЫЕ бранные слова + зарезервированные
# бренд/религ./полит. (RAMADAN, MARSHO — просьба владельца). Правится ЗДЕСЬ (+ тест
# test_promo_censor.py), НЕ в business_settings: это статический фильтр, а не
# бизнес-настройка. Осознанный трейд-офф: подстрочный матч изредка ловит невинные
# коды (GRAPE→RAPE) — для vanity-кода не критично, юзер выберет другой.
_BLOCKED_SUBSTRINGS: frozenset[str] = frozenset({
    # Зарезервированные (бренд / религиозное / политическое) — не отдаём партнёрам.
    "RAMADAN", "MARSHO",
    # English profanity / hate (well-known)
    "FUCK", "SHIT", "CUNT", "NIGGER", "NIGGA", "FAGGOT", "BITCH",
    "PUSSY", "WHORE", "RAPE", "NAZI", "HITLER",
    # Russian mat (latin-транслит — код всегда ASCII A-Z0-9)
    "HUY", "HUI", "XUY", "XUI", "PIZD", "EBAT", "EBAL", "EBLO", "EBAN",
    "BLYAD", "BLYAT", "BLIAD", "SUKA", "MUDAK", "MUDIL", "GONDON", "GANDON",
    "PIDOR", "PIDR", "ZALUP", "DROCH", "MRAZ", "UBLUD",
})


def blocked_code_reason(code: str) -> str | None:
    """Чистая: причина запрета кода (цензура/резерв) либо None если код чист.
    Матч — регистро-независимая ПОДСТРОКА по нормализованному коду. Текст
    возвращается короткий и НЕ раскрывает список/пойманное слово."""
    norm = normalize(code)
    for bad in _BLOCKED_SUBSTRINGS:
        if bad in norm:
            return "Такой промокод недоступен, выберите другой."
    return None


def validate_manual(code: str) -> str:
    """Ручной ввод: 3-20 ASCII alphanumeric, БЕЗ бранных/зарезервированных слов.
    Возвращает нормализованный. Бросает ValueError с человекочитаемым текстом."""
    normalized = normalize(code)
    if not _MANUAL_RE.match(normalized):
        raise ValueError(
            "Промокод должен быть 3-20 символов (латиница A-Z и цифры 0-9)."
        )
    reason = blocked_code_reason(normalized)
    if reason:
        raise ValueError(reason)
    return normalized


# ─────────────── Создание (админ) ───────────────
async def create_manual(conn, *, code: str, bonus_amount: float,
                         max_uses: int | None, expires_at: datetime | None,
                         created_by: str = "admin") -> str:
    """Создать один ручной код. Возвращает сохранённый (uppercase) код.
    Бросает ValueError при коллизии/невалидном формате/невалидных лимитах."""
    normalized = validate_manual(code)
    if bonus_amount <= 0:
        raise ValueError("bonus_amount должен быть > 0")
    if max_uses is not None and max_uses <= 0:
        raise ValueError("max_uses должен быть > 0 либо NULL (безлимит)")
    try:
        await conn.execute(
            """INSERT INTO promo_codes
                  (code, bonus_amount, max_uses, expires_at, created_by)
               VALUES ($1, $2, $3, $4, $5)""",
            normalized, Decimal(str(round(float(bonus_amount), 2))),
            max_uses, expires_at, created_by,
        )
    except Exception as e:
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            raise ValueError(f"Код {normalized!r} уже существует") from e
        raise
    return normalized


async def create_bulk_random(conn, *, count: int, bonus_amount: float,
                              max_uses: int | None,
                              expires_at: datetime | None,
                              length: int = _DEFAULT_LEN,
                              created_by: str = "admin") -> list[str]:
    """Пачка случайных кодов. Возвращает список созданных.

    Обход коллизий: генерим partition c некоторым запасом, INSERT ...
    ON CONFLICT DO NOTHING, потом добираем недостающие. На 5-символьном
    алфавите с 33M комбинаций коллизии редки (только при массовой генерации
    в уже забитом space); идиома «INSERT + retry» проще batch-SELECT'а
    для дедупа.
    """
    if count <= 0 or count > 10_000:
        raise ValueError("count должен быть 1..10000")
    if bonus_amount <= 0:
        raise ValueError("bonus_amount должен быть > 0")
    amount_dec = Decimal(str(round(float(bonus_amount), 2)))

    produced: list[str] = []
    max_attempts = 10  # защита от бесконечного цикла если alphabet заполнен
    for _ in range(max_attempts):
        need = count - len(produced)
        if need <= 0:
            break
        # Генерим с запасом 20% — покроем коллизии одним раундом.
        batch = [generate_code(length) for _ in range(int(need * 1.2) + 1)]
        # Дедуп внутри батча (secrets.choice может повторяться).
        batch = list(dict.fromkeys(batch))
        rows = await conn.fetch(
            """INSERT INTO promo_codes
                  (code, bonus_amount, max_uses, expires_at, created_by)
               SELECT c, $2, $3, $4, $5
                 FROM UNNEST($1::text[]) AS c
               ON CONFLICT DO NOTHING
               RETURNING code""",
            batch, amount_dec, max_uses, expires_at, created_by,
        )
        produced.extend(r["code"] for r in rows)
        if len(produced) >= count:
            produced = produced[:count]
            break
    if len(produced) < count:
        log.warning("create_bulk_random: запрошено %s, создано %s "
                    "(остальное — коллизии, alphabet заполнен)",
                    count, len(produced))
    return produced


# ─────────────── Активация ───────────────
class PromoError(Exception):
    """Понятная ошибка юзеру. code: cooldown/invalid/exhausted/expired/already."""
    def __init__(self, code: str, msg: str, **extra):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.extra = extra


async def activate(conn, user_id: int, code_input: str) -> dict:
    """Активировать код от имени юзера. ACID, гонки-безопасно.

    Возвращает `{"status":"ok", "code":..., "bonus_credited":...}` при успехе.
    Бросает PromoError с говорящим `.code`:
      • cooldown     — юзер уже активировал что-то < PROMO_COOLDOWN_SECONDS назад.
      • invalid      — кода нет в БД.
      • exhausted    — все max_uses уже потрачены.
      • expired      — expires_at < NOW().
      • already      — этот юзер уже активировал этот код.
      • bad_format   — не прошёл валидацию (пусто / не alphanum).
    """
    normalized = normalize(code_input)
    if not normalized or not _MANUAL_RE.match(normalized):
        raise PromoError("bad_format", "Введи промокод (латиница A-Z и цифры)")

    cooldown = await conn.fetchval("SELECT promo_cooldown_seconds FROM billing_settings WHERE id=1")

    async with conn.transaction():
        # 1. Advisory lock — сериализуем параллельные попытки одного user_id.
        #    Транзакционный, отпускается на COMMIT/ROLLBACK.
        await db.lock_user(conn, int(user_id))

        # 2. Cooldown check. Читаем последнюю активацию юзера.
        if cooldown > 0:
            row = await conn.fetchrow(
                """SELECT activated_at,
                          EXTRACT(EPOCH FROM (NOW() - activated_at))::int AS age_sec
                     FROM user_promo_activations
                    WHERE user_id = $1
                    ORDER BY activated_at DESC LIMIT 1""",
                int(user_id),
            )
            if row and int(row["age_sec"]) < cooldown:
                wait = cooldown - int(row["age_sec"])
                raise PromoError(
                    "cooldown",
                    f"Следующий промокод можно активировать через "
                    f"{_fmt_wait(wait)}.",
                    wait_seconds=wait,
                )

        # 3. Atomic UPDATE — валидность + счётчик в одном statement.
        row = await conn.fetchrow(
            """UPDATE promo_codes
                  SET current_uses = current_uses + 1
                WHERE code = $1
                  AND (max_uses IS NULL OR current_uses < max_uses)
                  AND (expires_at IS NULL OR expires_at > NOW())
                RETURNING code, bonus_amount, max_uses, current_uses,
                          expires_at""",
            normalized,
        )
        if not row:
            # Определяем ПОЧЕМУ update ничего не тронул: код существует
            # но exhausted/expired — иначе invalid.
            reason = await conn.fetchrow(
                """SELECT max_uses, current_uses, expires_at,
                          (max_uses IS NOT NULL AND current_uses >= max_uses) AS exhausted,
                          (expires_at IS NOT NULL AND expires_at <= NOW())    AS expired
                     FROM promo_codes WHERE code = $1""",
                normalized,
            )
            if not reason:
                raise PromoError("invalid", "Промокод не найден.")
            if bool(reason["expired"]):
                raise PromoError("expired", "Срок действия промокода истёк.")
            if bool(reason["exhausted"]):
                raise PromoError("exhausted", "Все активации промокода уже использованы.")
            # Гонка: между UPDATE и SELECT кто-то забрал последнюю. Trate как exhausted.
            raise PromoError("exhausted", "Все активации промокода уже использованы.")

        bonus = row["bonus_amount"]

        # 4. INSERT activation. PK(user_id, code) даёт защиту от re-activation.
        try:
            await conn.execute(
                """INSERT INTO user_promo_activations
                      (user_id, code, bonus_credited)
                   VALUES ($1, $2, $3)""",
                int(user_id), normalized, bonus,
            )
        except Exception as e:
            if "duplicate" in str(e).lower() or "unique" in str(e).lower():
                # Юзер уже активировал этот код (гонка обошла advisory lock —
                # маловероятно, но покрываем). Откатываем счётчик кода.
                await conn.execute(
                    "UPDATE promo_codes SET current_uses = current_uses - 1 "
                    "WHERE code = $1",
                    normalized,
                )
                raise PromoError("already", "Ты уже активировал этот промокод.") from e
            raise

        # 5. Начисляем bonus_balance + запись в transactions.
        await conn.execute(
            "UPDATE users SET balance_bonus = balance_bonus + $1 "
            "WHERE user_id = $2",
            bonus, int(user_id),
        )
        await conn.execute(
            """INSERT INTO transactions
                  (user_id, type, title, description, amount, amount_num)
               VALUES ($1, 'income', 'Промокод', $2, $3, $4)""",
            int(user_id),
            f"Активирован промокод {normalized}",
            f"+{float(bonus):.0f}₽",
            bonus,
        )

    return {
        "status": "ok",
        "code": normalized,
        "bonus_credited": float(bonus),
    }


# ─────────────── Партнёрские (блогерские) промокоды ───────────────
# kind='partner': активация делает активировавшего РЕФЕРАЛОМ владельца (если ещё не
# реферал) + даёт бонус-подписку на N дней (config.PARTNER_PROMO_SUB_DAYS/PLAN_ID),
# БЕЗ денег на баланс. bonus_amount не используется (NULL). Дальше владелец получает
# 10% с пополнений реферала в выводимый сейф (эпик «Партнёрка», M2).
async def create_partner_code(conn, owner_user_id: int, *, code: str | None = None,
                              max_uses: int | None = None,
                              expires_at: datetime | None = None,
                              created_by: str = "admin") -> str:
    """Создать персональный промокод партнёра (kind='partner', владелец=owner).
    owner ДОЛЖЕН быть партнёром (is_partner). code=None → случайный."""
    is_partner = await conn.fetchval(
        "SELECT COALESCE(is_partner, FALSE) FROM users WHERE user_id = $1",
        int(owner_user_id),
    )
    if not is_partner:
        raise ValueError("Промокоды может создавать только партнёр (включите статус в карточке)")
    normalized = validate_manual(code) if code else generate_code()
    if max_uses is not None and max_uses <= 0:
        raise ValueError("max_uses должен быть > 0 либо NULL (безлимит)")
    try:
        await conn.execute(
            """INSERT INTO promo_codes
                  (code, kind, owner_user_id, bonus_amount, max_uses, expires_at, created_by)
               VALUES ($1, 'partner', $2, NULL, $3, $4, $5)""",
            normalized, int(owner_user_id), max_uses, expires_at, created_by,
        )
    except Exception as e:
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            raise ValueError(f"Код {normalized!r} уже существует") from e
        raise
    return normalized


async def create_gift_code(conn, *, code: str | None = None, until,
                           grant_plan_id: int, max_uses: int | None = None, grant_days=None, grant_devices=None,
                           created_by: str = "admin") -> str:
    """Создать подарочный код (kind='gift', админский) с ФИКСИРОВАННОЙ датой окончания.
    `until` (datetime) — и валидность кода, и дата окончания выданного устройства (тот же
    cutoff): активировал раньше — устройство живёт дольше, но ВСЕ заканчиваются в `until`.
    `grant_plan_id` — бонус-тариф, который выдаётся. code=None → случайный."""
    if until is None:
        raise ValueError("Укажите дату окончания подарочного кода")
    if not grant_plan_id:
        raise ValueError("Выберите бонус-тариф для подарочного кода")
    ok = await conn.fetchrow("SELECT price_tiers,billing_period FROM plans WHERE id=$1",int(grant_plan_id))
    if ok and ok["billing_period"]=="term":
        from stores.subscriptions import unpack
        tiers = unpack(ok["price_tiers"])
        if grant_devices is None:
            grant_devices = min(map(int,tiers))
        if type(grant_devices) is not int or str(grant_devices) not in tiers:
            raise ValueError("Выберите доступный тир подарка.")
    if grant_days is not None and (type(grant_days) is not int or not 0<grant_days<=2147483647):
        raise ValueError("Срок подарка задаётся целым числом дней больше нуля.")
    if not ok:
        raise ValueError("Выбранный бонус-тариф не найден")
    normalized = validate_manual(code) if code else generate_code()
    if max_uses is not None and max_uses <= 0:
        raise ValueError("max_uses должен быть > 0 либо NULL (безлимит)")
    try:
        await conn.execute(
            """INSERT INTO promo_codes
                  (code, kind, grant_plan_id, bonus_amount, max_uses, expires_at, created_by,grant_days,grant_devices)
               VALUES ($1, 'gift', $2, NULL, $3, $4, $5,$6,$7)""",
            normalized, int(grant_plan_id), max_uses, until, created_by, grant_days,grant_devices,
        )
    except Exception as e:
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            raise ValueError(f"Код {normalized!r} уже существует") from e
        raise
    return normalized


# ── Самообслуживание: партнёр сам создаёт/удаляет свои коды (бот + ЛК) ──
def can_create_code(current_count: int, max_codes: int) -> bool:
    """Чистая: не превышен ли лимит промокодов партнёра (антиспам)."""
    return int(current_count) < int(max_codes)


async def count_partner_codes(conn, owner_user_id: int) -> int:
    return int(await conn.fetchval(
        "SELECT COUNT(*) FROM promo_codes WHERE kind = 'partner' AND owner_user_id = $1",
        int(owner_user_id)) or 0)


async def list_partner_codes(conn, owner_user_id: int) -> list[dict]:
    """Коды партнёра для показа во вкладке: {code, uses}."""
    rows = await conn.fetch(
        "SELECT code, current_uses FROM promo_codes "
        "WHERE kind = 'partner' AND owner_user_id = $1 ORDER BY created_at DESC",
        int(owner_user_id))
    return [{"code": r["code"], "uses": int(r["current_uses"] or 0)} for r in rows]


async def partner_create_own_code(conn, owner_user_id: int, code: str,
                                  max_codes: int) -> str:
    """Партнёр создаёт СВОЙ vanity-код (kind='partner'). Гейт: is_partner (в
    create_partner_code) + лимит max_codes. code валидируется (латиница A-Z/цифры,
    3-20). Бросает ValueError с текстом юзеру."""
    n = await count_partner_codes(conn, owner_user_id)
    if not can_create_code(n, max_codes):
        raise ValueError(
            f"Достигнут лимит промокодов ({int(max_codes)}). Удалите ненужный код.")
    return await create_partner_code(
        conn, int(owner_user_id), code=code, created_by=f"partner:{owner_user_id}")


async def partner_delete_own_code(conn, owner_user_id: int, code_input: str) -> bool:
    """Удалить СВОЙ партнёрский код (по владению). История активаций сохраняется
    (нет FK на promo_codes.code). Возвращает True если удалён."""
    row = await conn.fetchval(
        "DELETE FROM promo_codes WHERE code = $1 AND kind = 'partner' "
        "AND owner_user_id = $2 RETURNING code",
        normalize(code_input), int(owner_user_id))
    return bool(row)


async def code_kind(conn, code_input: str) -> str | None:
    """Тип кода по нормализованному значению: 'balance'|'partner'|'gift'|None (нет кода).
    Для роутинга ввода в боте/ЛК: partner/gift идут по флоу подписки (реферал/фикс. дата),
    balance — начисление на баланс."""
    return await conn.fetchval(
        "SELECT kind FROM promo_codes WHERE code = $1", normalize(code_input))


async def subscription_code_active(conn, code_input: str) -> bool | None:
    """None means unknown. The activation transaction still rechecks availability."""
    return await conn.fetchval("""
        SELECT (max_uses IS NULL OR current_uses<max_uses)
           AND (expires_at IS NULL OR expires_at>statement_timestamp())
        FROM promo_codes WHERE code=$1 AND kind IN ('gift','partner')
    """,normalize(code_input),timeout=3)


async def _partner_code_row(conn, code: str):
    return await conn.fetchrow(
        """SELECT owner_user_id, max_uses, current_uses, expires_at,
                  (max_uses IS NOT NULL AND current_uses >= max_uses) AS exhausted,
                  (expires_at IS NOT NULL AND expires_at <= NOW())    AS expired
             FROM promo_codes WHERE code = $1 AND kind = 'partner'""",
        code,
    )


async def validate_gift_code(conn, user_id: int, code_input: str) -> dict:
    """Проверить подарочный код БЕЗ consume (превью в боте/ЛК): существует, не истёк, есть
    активации. Возвращает {code, days, until}. Бросает PromoError."""
    from datetime import datetime
    ncode = normalize(code_input)
    row = await conn.fetchrow(
        "SELECT expires_at, grant_days, "
        "  (max_uses IS NOT NULL AND current_uses >= max_uses) AS exhausted, "
        "  (expires_at IS NOT NULL AND expires_at <= NOW()) AS expired "
        "FROM promo_codes WHERE code = $1 AND kind = 'gift'", ncode)
    if not row:
        raise PromoError("invalid", "Промокод не найден.")
    if bool(row["expired"]):
        raise PromoError("expired", "Срок действия подарка истёк.")
    if bool(row["exhausted"]):
        raise PromoError("exhausted", "Все активации промокода уже использованы.")
    until = row["expires_at"]
    ua = until if getattr(until, "tzinfo", None) else until.replace(tzinfo=UTC)
    days = row["grant_days"] or max(1, (ua - utc_now()).days)
    return {"code": ncode, "days": days, "until": ua}


async def validate_partner_code(conn, user_id: int, code_input: str) -> dict:
    """Read-only проверка партнёрского кода ПЕРЕД активацией (чтобы UI спросил
    «продлить/новое»). Бросает PromoError. Возвращает {code, owner_id, days, plan_id}."""
    normalized = normalize(code_input)
    if not normalized or not _MANUAL_RE.match(normalized):
        raise PromoError("bad_format", "Введи промокод (латиница A-Z и цифры)")
    row = await _partner_code_row(conn, normalized)
    if not row:
        raise PromoError("invalid", "Промокод не найден.")
    if bool(row["expired"]):
        raise PromoError("expired", "Срок действия промокода истёк.")
    if bool(row["exhausted"]):
        raise PromoError("exhausted", "Все активации промокода уже использованы.")
    if int(row["owner_user_id"]) == int(user_id):
        raise PromoError("self", "Это твой промокод — его активируют другие.")
    already = await conn.fetchval(
        "SELECT 1 FROM user_promo_activations WHERE user_id = $1 AND code = $2",
        int(user_id), normalized,
    )
    if already:
        raise PromoError("already", "Ты уже активировал этот промокод.")
    # Партнёрский код блокируем ТОЛЬКО если юзер уже реферал ДРУГОГО партнёра
    # (переманивание). Если он уже реферал ЭТОГО ЖЕ партнёра (пришёл по его
    # ссылке, а потом ввёл его же код) — пускаем: привязка та же, конфликта нет.
    _inv = await conn.fetchval(
        "SELECT invited_by FROM users WHERE user_id = $1", int(user_id))
    if _inv is not None and int(_inv) != int(row["owner_user_id"]):
        raise PromoError("has_inviter",
                         "Промокод недоступен: вы уже участвуете в реферальной "
                         "программе другого пользователя.")
    return {
        "code": normalized,
        "owner_id": int(row["owner_user_id"]),
        "days": int(config.PARTNER_PROMO_SUB_DAYS),
        "plan_id": int(config.PARTNER_PROMO_PLAN_ID) or None,
    }


async def activate_partner_code(conn, user_id: int, code_input: str, *,
                                name: str = "Промо", os: str = "android",
                                extend_device_id: str | None = None, term_plan=None) -> dict:
    """Активировать партнёрский код АТОМАРНО: consume + реферал + выдача бонус-подписки
    (в одной транзакции — при ошибке выдачи откатывается всё, код не «сгорает»).
    extend_device_id → продлить это устройство на N дней; иначе → новое устройство.
    Возвращает {status:'ok', days, referral_set, device_id, sub_url?}. Бросает PromoError."""
    from stores import device_service, users_store

    normalized = normalize(code_input)
    cooldown = await conn.fetchval("SELECT promo_cooldown_seconds FROM billing_settings WHERE id=1")
    # Тариф / дни / приёмник — из КАРТОЧКИ ТАРИФА (роль 'promo'), не из config.
    if term_plan:
        bonus_plan=await conn.fetchrow("""SELECT p.id,coalesce(x.grant_days,nullif(p.bonus_days,0),p.duration_days) AS bonus_days,
             x.grant_devices FROM promo_codes x JOIN plans p ON p.id=coalesce(x.grant_plan_id,$2)
             WHERE x.code=$1 AND p.id=$2 AND p.billing_period='term' AND p.is_active FOR SHARE""",normalized,term_plan)
    else:
        bonus_plan = await users_store.get_bonus_plan(conn, "promo")
    if not bonus_plan or int(bonus_plan["bonus_days"]) <= 0:
        raise PromoError("disabled", "Промокоды временно недоступны "
                                     "(бонусный тариф не настроен).")
    plan_id = int(bonus_plan["id"])
    days = int(bonus_plan["bonus_days"])
    convert_to = bonus_plan.get("convert_to")

    async with conn.transaction():
        await db.lock_user(conn, int(user_id))
        if cooldown > 0:
            r = await conn.fetchrow(
                """SELECT EXTRACT(EPOCH FROM (NOW() - activated_at))::int AS age
                     FROM user_promo_activations WHERE user_id = $1
                    ORDER BY activated_at DESC LIMIT 1""", int(user_id))
            if r and int(r["age"]) < cooldown:
                wait = cooldown - int(r["age"])
                raise PromoError("cooldown",
                                 f"Следующий промокод можно активировать через {_fmt_wait(wait)}.",
                                 wait_seconds=wait)
        row = await conn.fetchrow(
            """UPDATE promo_codes SET current_uses = current_uses + 1
                WHERE code = $1 AND kind = 'partner'
                  AND (max_uses IS NULL OR current_uses < max_uses)
                  AND (expires_at IS NULL OR expires_at > NOW())
              RETURNING owner_user_id""", normalized)
        if not row:
            reason = await _partner_code_row(conn, normalized)
            if not reason:
                raise PromoError("invalid", "Промокод не найден.")
            if bool(reason["expired"]):
                raise PromoError("expired", "Срок действия промокода истёк.")
            raise PromoError("exhausted", "Все активации промокода уже использованы.")
        owner_id = int(row["owner_user_id"])
        if owner_id == int(user_id):
            raise PromoError("self", "Это твой промокод — его активируют другие.")
        # Реферал ДРУГОГО партнёра → нельзя (переманивание). Реферал этого же
        # партнёра (пришёл по его ссылке) → пускаем. Под lock, гонка исключена.
        _inv = await conn.fetchval(
            "SELECT invited_by FROM users WHERE user_id = $1", int(user_id))
        if _inv is not None and int(_inv) != owner_id:
            raise PromoError("has_inviter",
                             "Промокод недоступен: вы уже участвуете в реферальной "
                             "программе другого пользователя.")
        try:
            await conn.execute(
                """INSERT INTO user_promo_activations (user_id, code, bonus_credited)
                   VALUES ($1, $2, 0)""", int(user_id), normalized)
        except Exception as e:
            if "duplicate" in str(e).lower() or "unique" in str(e).lower():
                await conn.execute(
                    "UPDATE promo_codes SET current_uses = current_uses - 1 WHERE code = $1",
                    normalized)
                raise PromoError("already", "Ты уже активировал этот промокод.") from e
            raise
        # Реферал: ставим invited_by=owner только если юзер ещё не чей-то реферал
        # (существующую привязку НЕ меняем).
        referral_set = bool(await conn.fetchval(
            "UPDATE users SET invited_by = $2 WHERE user_id = $1 AND invited_by IS NULL "
            "RETURNING user_id", int(user_id), owner_id))
        if term_plan:
            from stores import subscriptions
            from uuid import uuid4
            sid=None
            if extend_device_id:
                sid=await conn.fetchval("SELECT id FROM subscriptions WHERE user_id=$1 AND device_id=$2 AND plan_id=$3",
                                        user_id,extend_device_id,plan_id)
                if not sid:
                    raise PromoError("invalid","Выберите подписку на этот тариф.")
            result=await subscriptions.execute(conn,uid=user_id,operation="gift",sid=sid,plan_id=plan_id,
                tier=bonus_plan["grant_devices"],gift_days=days,actor=f"user:{user_id}",request_id=uuid4())
            return dict(status="ok",days=days,subscription=result["id"],extended=bool(sid))
        # Выдача бонус-подписки (внутри той же tx → атомарно с consume/рефералом).
        if extend_device_id:
            await device_service.extend_device_free_days(conn, extend_device_id, days)
            # Суммирование квоты: промо, продлевающий welcome-устройство, добавляет
            # свою квоту трафика к общей (0.5 приветственный + 2 промо → 2.5).
            await device_service.add_bonus_quota_from_plan(
                conn, int(user_id), extend_device_id, plan_id)
            return {"status": "ok", "days": days, "referral_set": referral_set,
                    "device_id": extend_device_id, "extended": True}
        res = await device_service.add_device(
            conn, int(user_id), name, os, plan_id=plan_id, free_days=days,
            is_bonus=True, bonus_convert_plan_id=convert_to)
    return {"status": "ok", "days": days, "referral_set": referral_set,
            "device_id": res["device_id"], "sub_url": res.get("sub_url"), "extended": False}


async def activate_gift_code(conn, user_id: int, code_input: str, *,
                             name: str = "Подарок", os: str = "android",
                             extend_device_id: str | None = None) -> dict:
    """Активировать подарочный код (kind='gift'): consume + выдача бонус-устройства с
    АБСОЛЮТНОЙ датой окончания (= code.expires_at). БЕЗ реф-привязки (админ-код, нет owner).
    Атомарно. Возвращает {status, days, device_id, extended, sub_url?}. Бросает PromoError."""
    from datetime import datetime
    from stores import device_service

    normalized = normalize(code_input)
    cooldown = await conn.fetchval("SELECT promo_cooldown_seconds FROM billing_settings WHERE id=1")

    async with conn.transaction():
        await db.lock_user(conn, int(user_id))
        if cooldown > 0:
            r = await conn.fetchrow(
                """SELECT EXTRACT(EPOCH FROM (NOW() - activated_at))::int AS age
                     FROM user_promo_activations WHERE user_id = $1
                    ORDER BY activated_at DESC LIMIT 1""", int(user_id))
            if r and int(r["age"]) < cooldown:
                wait = cooldown - int(r["age"])
                raise PromoError("cooldown",
                                 f"Следующий промокод можно активировать через {_fmt_wait(wait)}.",
                                 wait_seconds=wait)
        row = await conn.fetchrow(
            """UPDATE promo_codes SET current_uses = current_uses + 1
                WHERE code = $1 AND kind = 'gift'
                  AND (max_uses IS NULL OR current_uses < max_uses)
                  AND (expires_at IS NULL OR expires_at > NOW())
              RETURNING grant_plan_id, expires_at, grant_days, grant_devices""", normalized)
        if not row:
            ex = await conn.fetchrow(
                "SELECT (expires_at IS NOT NULL AND expires_at <= NOW()) AS expired "
                "FROM promo_codes WHERE code = $1 AND kind = 'gift'", normalized)
            if not ex:
                raise PromoError("invalid", "Промокод не найден.")
            if bool(ex["expired"]):
                raise PromoError("expired", "Срок действия подарка истёк.")
            raise PromoError("exhausted", "Все активации промокода уже использованы.")
        grant_plan_id = row["grant_plan_id"]
        until = row["expires_at"]
        if not grant_plan_id or until is None:
            await conn.execute(
                "UPDATE promo_codes SET current_uses = current_uses - 1 WHERE code = $1",
                normalized)
            raise PromoError("invalid", "Подарочный код настроен неверно (нет тарифа/даты).")
        used = await conn.fetchval("""
            INSERT INTO user_promo_activations(user_id,code,bonus_credited)
            VALUES($1,$2,0) ON CONFLICT DO NOTHING RETURNING TRUE
        """,int(user_id),normalized)
        if not used:
            raise PromoError("already","Этот промокод уже использован.")
        if await conn.fetchval("SELECT billing_period='term' FROM plans WHERE id=$1",grant_plan_id):
            from stores import subscriptions
            from uuid import uuid4
            sid = None
            if extend_device_id:
                sid = await conn.fetchval("""
                    SELECT id FROM subscriptions WHERE device_id=$1 AND user_id=$2 AND plan_id=$3
                """,extend_device_id,user_id,grant_plan_id)
                if not sid:
                    raise PromoError("invalid","Выберите свою подписку на этот тариф.")
            try:
                result = await subscriptions.execute(conn,uid=user_id,operation="gift",
                    plan_id=grant_plan_id,sid=sid,tier=row["grant_devices"],gift_days=row["grant_days"],
                    gift_until=None if row["grant_days"] else until,os=os,
                    actor=f"user:{user_id}",request_id=uuid4())
            except subscriptions.Invalid as exc:
                raise PromoError("invalid",str(exc)) from exc
            did = await conn.fetchval("SELECT device_id FROM subscriptions WHERE id=$1",result["id"])
            return dict(status="ok",days=row["grant_days"] or max(1,(until-utc_now()).days),
                        device_id=did,extended=bool(sid),sub_url=await device_service._sub_url(did,conn))
        conv = await conn.fetchval(
            "SELECT bonus_convert_to_plan_id FROM plans WHERE id = $1", int(grant_plan_id))
        _now = utc_now()
        _until_aware = until if getattr(until, "tzinfo", None) else until.replace(tzinfo=UTC)
        days = max(1, (_until_aware - _now).days)
        if extend_device_id:
            await device_service.extend_device_to(conn, extend_device_id, until)
            # Суммирование квоты донора при стыковке бонусов (см. промо-путь).
            await device_service.add_bonus_quota_from_plan(
                conn, int(user_id), extend_device_id, int(grant_plan_id))
            return {"status": "ok", "days": days,
                    "device_id": extend_device_id, "extended": True}
        res = await device_service.add_device(
            conn, int(user_id), name, os, plan_id=int(grant_plan_id),
            is_bonus=True, bonus_convert_plan_id=conv, bonus_until=until)
    return {"status": "ok", "days": days,
            "device_id": res["device_id"], "sub_url": res.get("sub_url"), "extended": False}


def _fmt_wait(sec: int) -> str:
    """Человекочитаемое время ожидания: '5 ч 32 мин' / '48 мин' / '30 сек'."""
    if sec < 60:
        return f"{sec} сек"
    if sec < 3600:
        return f"{sec // 60} мин"
    h = sec // 3600
    m = (sec % 3600) // 60
    return f"{h} ч {m} мин" if m else f"{h} ч"


# ─────────────── Admin CRUD ───────────────
async def list_active(conn, limit: int = 500) -> list[dict]:
    """Активные + истёкшие/исчерпанные (пока cleanup не удалил).
    Сортировка: свежие сверху. Отдельная колонка `status` = live / exhausted / expired."""
    rows = await conn.fetch(
        """SELECT code, kind, grant_days, grant_devices, bonus_amount, max_uses, current_uses, expires_at,
                  created_at, created_by,
                  (max_uses IS NOT NULL AND current_uses >= max_uses)    AS is_exhausted,
                  (expires_at IS NOT NULL AND expires_at <= NOW())       AS is_expired
             FROM promo_codes
            ORDER BY created_at DESC
            LIMIT $1""",
        int(limit),
    )
    out = []
    for r in rows:
        if r["is_expired"]:
            status = "expired"
        elif r["is_exhausted"]:
            status = "exhausted"
        else:
            status = "live"
        out.append({
            "code":         r["code"],
            "bonus_amount": float(r["bonus_amount"] or 0),
            "kind":r["kind"],"grant_days":r["grant_days"],"grant_devices":r["grant_devices"],
            "max_uses":     int(r["max_uses"]) if r["max_uses"] else None,
            "current_uses": int(r["current_uses"]),
            "expires_at":   r["expires_at"].isoformat() if r["expires_at"] else None,
            "created_at":   r["created_at"].isoformat() if r["created_at"] else None,
            "created_by":   r["created_by"],
            "status":       status,
        })
    return out


async def delete(conn, code: str) -> None:
    """Физическое удаление кода админом. История активаций сохраняется."""
    await conn.execute("DELETE FROM promo_codes WHERE code = $1", normalize(code))


# ─────────────── Cleanup (cron) ───────────────
async def cleanup_expired_and_exhausted(conn) -> int:
    """Физически удаляет коды которые: exhausted (max_uses != NULL и
    current_uses >= max_uses) ИЛИ expired (expires_at != NULL и < NOW()).
    Возвращает число удалённых. История в user_promo_activations сохраняется
    (нет FK).
    """
    row = await conn.fetchrow(
        """WITH del AS (
             DELETE FROM promo_codes
              WHERE (max_uses IS NOT NULL AND current_uses >= max_uses)
                 OR (expires_at IS NOT NULL AND expires_at < NOW())
             RETURNING code
           )
           SELECT COUNT(*) AS n FROM del"""
    )
    return int(row["n"] or 0) if row else 0


# ─────────────── Helpers для UI ───────────────
def parse_expires_at(spec: str | None) -> datetime | None:
    """Парсит спецификацию времени истечения из админ-формы:
      - 'never' / None / '' → None (безлимит)
      - '1h', '6h', '1d', '7d', '30d' → NOW() + delta
      - ISO datetime → datetime
    """
    from datetime import timedelta
    if not spec or spec == "never":
        return None
    quick = {
        "1h":  timedelta(hours=1),
        "6h":  timedelta(hours=6),
        "1d":  timedelta(days=1),
        "7d":  timedelta(days=7),
        "30d": timedelta(days=30),
    }
    if spec in quick:
        return utc_now() + quick[spec]
    try:
        return parse_instant(spec)
    except ValueError as e:
        raise ValueError(f"expires_at: неверный формат {spec!r}") from e
