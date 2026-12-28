"""Пользователи для админ-панели.

По каждому пользователю считает:
  • topup_total  — сумма пополнений (income-транзакции)
  • topup_count  — сколько раз пополнял
  • topup_streak — самая длинная серия пополнений подряд (по календарным дням)
  • device_count — количество устройств
  • balance      — текущий баланс

Изменение баланса записывается в transactions как 'action' — чтобы не портить
статистику реальных пополнений.

Дополнительно: per-device email-резолверы.
Email клиента xray = «{user_short}_{device_short}», 7 hex + _ + 4 hex uppercase
(например A1B2C3D_A1B2). user_short хранится в users, device_short в devices.
"""

import json
import secrets
import string
from decimal import Decimal

from core import config
from core.utils import msk_char


def _parse_price_tiers(raw):
    """plans.price_tiers (JSONB) → dict {N: цена}. asyncpg отдаёт JSONB строкой —
    парсим; пусто/битый → {} (fallback на business_settings в вызывающем)."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def _with_parsed_tiers(rows) -> list[dict]:
    """asyncpg-строки тарифов → list[dict] с распарсенным price_tiers (JSONB→dict)."""
    out = []
    for r in rows:
        d = dict(r)
        if "price_tiers" in d:
            d["price_tiers"] = _parse_price_tiers(d.get("price_tiers"))
        if "quota_tiers" in d:
            d["quota_tiers"] = _parse_price_tiers(d.get("quota_tiers"))
        out.append(d)
    return out



# ────────── Генераторы и резолверы для per-device email ──────────
_HEX_UPPER = string.digits + "ABCDEF"


def _gen_hex_upper(n: int) -> str:
    """n символов из [0-9A-F] — формат, который мы используем для user_short
    (7 chars) и device_short (4 chars). Совместимо с валидацией 3x-ui 3.2.5."""
    return "".join(secrets.choice(_HEX_UPPER) for _ in range(n))


def email_for_device(user_short: str, device_short: str) -> str:
    """Формат «A1B2C3D_A1B2» — то, что попадает в email клиента 3x-ui."""
    return f"{user_short}_{device_short}"


def derive_user_short(user_id: int) -> str:
    """REG-030/032: обратимое перемешивание user_id (Knuth multiplicative)
    в 7-символьный hex user_short. Защита от enumeration attack — последо-
    вательные user_id (1, 2, 3) дают непредсказуемые user_short.

    Биекция на Z/2^28: gcd(158003017, 2^28) = 1 (prime нечётное), поэтому
    affine permutation `(a*x + b) mod n` — perfect hash, коллизий нет
    для user_id ∈ [0, 268435455]. После 16^7 = 268M юзеров — переполнение,
    надо расширить колонку user_short (но это не на этой версии).

    Не SELECT в БД, не зависит от внешнего state — детерминированно."""
    scrambled = (int(user_id) * 158003017 + 123456789) % 268435456
    return f"{scrambled:07X}"


async def allocate_user_short(conn) -> str:
    """Backward-compat: используется в migrate_to_per_device.py для старых
    юзеров. Новый код вызывает derive_user_short(user_id) напрямую."""
    for _ in range(10):
        candidate = _gen_hex_upper(7)
        exists = await conn.fetchval(
            "SELECT 1 FROM users WHERE user_short = $1", candidate,
        )
        if not exists:
            return candidate
    raise RuntimeError("Не смог выделить user_short за 10 попыток (что-то не так)")


async def allocate_device_short(conn, user_id: int) -> str:
    """Уникальный 4-символьный device_short — UNIQUE per user, не глобально.
    16⁴ = 65 536 на юзера — заведомо много для бытового сценария."""
    for _ in range(10):
        candidate = _gen_hex_upper(4)
        exists = await conn.fetchval(
            "SELECT 1 FROM devices WHERE user_id = $1 AND device_short = $2",
            int(user_id), candidate,
        )
        if not exists:
            return candidate
    raise RuntimeError("Не смог выделить device_short за 10 попыток")


async def ensure_user_short(conn, user_id: int) -> str:
    """Возвращает user_short, выделяя его, если у юзера ещё нет (миграция
    старых записей при первом обращении). REG-029: используем deterministic
    derive_user_short(user_id) — без проверки коллизий."""
    current = await conn.fetchval(
        "SELECT user_short FROM users WHERE user_id = $1", int(user_id),
    )
    if current:
        return current
    new_short = derive_user_short(int(user_id))
    await conn.execute(
        "UPDATE users SET user_short = $1 WHERE user_id = $2 AND user_short IS NULL",
        new_short, int(user_id),
    )
    # Гонка: если кто-то уже проставил — берём актуальное значение.
    return await conn.fetchval(
        "SELECT user_short FROM users WHERE user_id = $1", int(user_id),
    )


async def ensure_device_short(conn, device_id: str, user_id: int) -> str:
    """Возвращает device_short, выделяя его, если у устройства ещё нет."""
    current = await conn.fetchval(
        "SELECT device_short FROM devices WHERE id = $1", device_id,
    )
    if current:
        return current
    new_short = await allocate_device_short(conn, user_id)
    await conn.execute(
        "UPDATE devices SET device_short = $1 WHERE id = $2 AND device_short IS NULL",
        new_short, device_id,
    )
    return await conn.fetchval(
        "SELECT device_short FROM devices WHERE id = $1", device_id,
    )


async def get_user_by_tg_id(conn, tg_id: int) -> dict | None:
    """Поиск юзера по Telegram ID. Возвращает полную строку."""
    r = await conn.fetchrow("SELECT * FROM users WHERE tg_id = $1", int(tg_id))
    return dict(r) if r else None


async def get_user_by_google_id(conn, google_id: str) -> dict | None:
    """Поиск юзера по Google account ID. Возвращает полную строку."""
    r = await conn.fetchrow("SELECT * FROM users WHERE google_id = $1", str(google_id))
    return dict(r) if r else None


async def get_user_by_email(conn, email: str) -> dict | None:
    """Поиск юзера по email (case-insensitive). Возвращает полную строку."""
    r = await conn.fetchrow(
        "SELECT * FROM users WHERE LOWER(email) = LOWER($1)", str(email).strip(),
    )
    return dict(r) if r else None


def referral_cap_applies(is_partner: bool) -> bool:
    """Применять ли дневной cap атрибуции к инвайтеру. ПАРТНЁРОВ (блогеров) НЕ
    ограничиваем: у них объём рефералов — смысл программы, а молчаливый дроп по
    cap терял их заработок (реф не привязывался → 0 в partner_earnings). Обычным
    юзерам cap оставляем (анти-накрутка). Чистая, тест=бой."""
    return not bool(is_partner)


async def attribute_referral(conn, user_id, inviter_uid) -> int | None:
    """Проставить `users.invited_by`, ЕСЛИ он ещё не задан (write-when-NULL, БЕЗ
    перезатирания — прежний реферер / промокод сохраняются). Единый путь атрибуции
    для бота и веба (окт-2026): раньше ref писался ТОЛЬКО при первом INSERT (REG-046),
    поэтому существующий юзер по ref-ссылке / Google-регистрация / реактивация реф НЕ
    получали. Теперь — у любого, у кого `invited_by IS NULL`.

    Дневной cap инвайтера — кроме партнёров (`referral_cap_applies`). Самоссылку
    отсекаем. Возвращает user_id нового реферала если проставили (для
    `notify_ref_registered`), иначе None. Промо-код-путь (`promo_store`) не ломается —
    он тоже `invited_by IS NULL`, first-writer-wins."""
    try:
        uid = int(user_id)
        inv = int(inviter_uid)
    except (TypeError, ValueError):
        return None
    if inv == uid:
        return None                       # самоссылка
    is_partner = bool(await conn.fetchval(
        "SELECT COALESCE(is_partner, FALSE) FROM users WHERE user_id = $1", inv))
    if referral_cap_applies(is_partner):
        cap_hit = await conn.fetchval(
            """SELECT COUNT(*) >= $1 FROM users
                WHERE invited_by = $2 AND created_at > NOW() - INTERVAL '24 hours'""",
            int(config.REFERRAL_DAILY_CAP), inv)
        if cap_hit:
            import logging
            logging.getLogger("users_store").warning(
                "Referral cap hit: inviter=%s — invited_by dropped", inv)
            return None
    return await conn.fetchval(
        """UPDATE users SET invited_by = $1
            WHERE user_id = $2 AND invited_by IS NULL
            RETURNING user_id""",
        inv, uid)


async def create_or_get_google_user(conn, google_id: str, email: str,
                                    full_name: str = "") -> tuple[int, bool]:
    """Найти или создать юзера для входа через Google. Возвращает (user_id,
    is_new). Порядок:
      1) по google_id → существующий (обычный повторный вход);
      2) по email/canonical_email → привязываем google_id к существующему
         аккаунту (юзер регистрировался по email, теперь входит через Google);
      3) иначе создаём нового (email от Google уже верифицирован).
    Бонус за регистрацию НЕ начисляем (антифрод-логика бонусов — отдельно)."""
    from core import email_normalize
    google_id = str(google_id)
    email = (email or "").strip().lower()

    u = await get_user_by_google_id(conn, google_id)
    if u:
        return int(u["user_id"]), False

    canonical = email_normalize.get_canonical_email(email) if email else ""
    existing = None
    if email:
        existing = await conn.fetchrow(
            "SELECT user_id FROM users "
            "WHERE (LOWER(email) = $1 OR canonical_email = $2) "
            "  AND COALESCE(is_deleted, FALSE) = FALSE LIMIT 1",
            email, canonical or email,
        )
    if existing:
        uid = int(existing["user_id"])
        await conn.execute(
            "UPDATE users SET google_id = COALESCE(google_id, $1), "
            "email_verified_at = COALESCE(email_verified_at, NOW()) "
            "WHERE user_id = $2",
            google_id, uid,
        )
        if email:
            await remember_identity(conn, uid, "email", email)
        return uid, False

    uid = await allocate_user_id(conn)
    user_short = derive_user_short(uid)
    username = (full_name or "").strip()[:64] or None
    try:
        await conn.execute(
            """INSERT INTO users (user_id, user_short, email, canonical_email,
                                  google_id, username, full_name, email_verified_at,
                                  magic_token, magic_token_expires_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8,
                       NOW() + INTERVAL '90 days')""",
            uid, user_short, email or None, canonical or None, google_id,
            username, username, secrets.token_hex(16),
        )
    except Exception:
        # Гонка/коллизия canonical_email — перечитываем и отдаём существующего.
        again = await get_user_by_google_id(conn, google_id)
        if again:
            return int(again["user_id"]), False
        if email:
            byem = await get_user_by_email(conn, email)
            if byem:
                return int(byem["user_id"]), False
        raise
    if email:
        await remember_identity(conn, uid, "email", email)
    return uid, True


async def remember_identity(
    conn, user_id: int, identity_type: str, identity_value,
    *, received_bonus: bool = False,
) -> None:
    """REG-024/027/028: идемпотентная запись в identity_history.
    identity_type: 'tg' | 'email' | 'phone'.

    Логика:
      1. НАСЛЕДОВАНИЕ — если по type/value уже есть received_bonus=TRUE
         где-нибудь в history (другой user_id, даже удалённый), новая
         запись тоже TRUE. Защита от false negative.
      2. UPSERT-like: если (user_id, type, value) уже есть — UPDATE на
         received_bonus = OR (только TRUE может «появиться», не пропадает).
         Если нет — INSERT. Без UNIQUE constraint в схеме обходимся
         SELECT-then-UPDATE-or-INSERT внутри одной транзакции.

    Без try/except — если падает (permission denied / etc), транзакция
    должна откатиться, иначе silent-data-loss и повторный бонус."""
    if not identity_value:
        return
    value = str(identity_value).strip()
    if not value:
        return
    if identity_type == "email":
        value = value.lower()
    # 1. Наследование: есть ли где-либо TRUE по этому value?
    inherited = await conn.fetchval(
        """SELECT 1 FROM identity_history
           WHERE identity_type = $1
             AND LOWER(identity_value) = LOWER($2)
             AND received_bonus = TRUE
           LIMIT 1""",
        identity_type, value,
    )
    effective_bonus = bool(received_bonus) or bool(inherited)
    # 2. UPSERT — id записи для (user_id, type, value).
    existing_id = await conn.fetchval(
        """SELECT id FROM identity_history
           WHERE user_id = $1
             AND identity_type = $2
             AND LOWER(identity_value) = LOWER($3)
           LIMIT 1""",
        int(user_id), identity_type, value,
    )
    if existing_id:
        # OR-логика: TRUE не сбрасывается, только может появиться.
        if effective_bonus:
            await conn.execute(
                """UPDATE identity_history
                      SET received_bonus = TRUE,
                          bonus_at = COALESCE(bonus_at, NOW())
                    WHERE id = $1""",
                existing_id,
            )
    else:
        await conn.execute(
            """INSERT INTO identity_history
                   (user_id, identity_type, identity_value, received_bonus,
                    bonus_at)
               VALUES ($1, $2, $3, $4, CASE WHEN $4 THEN NOW() ELSE NULL END)""",
            int(user_id), identity_type, value, effective_bonus,
        )


async def identity_received_bonus(
    conn, identity_type: str, identity_value,
) -> bool:
    """REG-024: проверка по identity_history — был ли когда-либо выдан
    welcome-бонус на этот tg_id/email (даже на удалённом user_id).
    Используется в act_bonus_subscribe и web.api_auth_verify ПЕРЕД выдачей."""
    if not identity_value:
        return False
    value = str(identity_value).strip()
    if not value:
        return False
    if identity_type == "email":
        value = value.lower()
    row = await conn.fetchval(
        """SELECT 1 FROM identity_history
           WHERE identity_type = $1
             AND LOWER(identity_value) = LOWER($2)
             AND received_bonus = TRUE
           LIMIT 1""",
        identity_type, value,
    )
    return bool(row)


async def mark_identities_bonused(conn, user_id: int) -> None:
    """REG-042 deprecated: раньше помечал ВСЕ identity юзера как received_bonus,
    смешивая TG-бонус и email-бонус. Это блокировало «апгрейд» email→email+TG
    (юзер не мог получить TG-бонус если уже получил email-бонус).
    Новый код должен использовать mark_identity_bonused(conn, uid, type, value)
    с конкретным каналом. Оставлено для backward compat — сейчас никем
    не вызывается."""
    await conn.execute(
        """UPDATE identity_history
              SET received_bonus = TRUE,
                  bonus_at = COALESCE(bonus_at, NOW())
            WHERE user_id = $1""",
        int(user_id),
    )


async def mark_identity_bonused(
    conn, user_id: int, identity_type: str, identity_value,
) -> None:
    """REG-042: помечает ОДНУ конкретную identity как received_bonus=TRUE.
    Разделение TG-бонуса и email-бонуса:
      - выдан TG-бонус → mark_identity_bonused(uid, 'tg', tg_id).
      - выдан email-бонус → mark_identity_bonused(uid, 'email', email).
    Inheritance в remember_identity наследует по типу: tg-history → tg,
    email-history → email. Чистый TG, привязанный к email-аккаунту
    (получавшему только email-bonus), сможет получить свой TG-бонус.

    Идемпотентно: если запись (user_id, type, value) уже есть — UPDATE
    received_bonus=TRUE; если нет — INSERT (через remember_identity)."""
    await remember_identity(
        conn, int(user_id), identity_type, identity_value,
        received_bonus=True,
    )


# ────────── Реферальная система v2 (REG-043) ──────────
_REFERRAL_CPA_FLAG_COLUMNS = {
    "first_device": "referral_first_device_bonus_given",
    "first_topup":  "referral_first_topup_bonus_given",
}


def _mask_email(email: str) -> str:
    """REG-048: маскируем email для показа третьим лицам (инвайтер видит
    своего реферала). Защита от деанонимизации и spam-targeting: инвайтер
    видит, что юзер существует и провайдера почты, но не сам адрес.
    Формат: 'joh***@gmail.com'. Очень короткие локальные части
    (≤ 3 символов) маскируются полностью: 'a@b.co' → '***@b.co'.
    Невалидный вход (нет '@' / пустой домен) — возвращаем '' чтобы
    caller свалился на universal phrase «Ваш реферал …»."""
    if not email or "@" not in email:
        return ""
    local, _, domain = email.partition("@")
    if not domain:
        return ""
    if len(local) <= 3:
        masked_local = "***"
    else:
        masked_local = local[:3] + "***"
    return f"{masked_local}@{domain}"


def _mask_login(login: str) -> str:
    """REG-048: маскируем admin-выданный login. Показываем первые 3
    символа, остальное звёздочки: 'my_login' → 'my_***'. Очень короткий
    (≤ 3 символов) — первый символ + ***: 'ab' → 'a***'. Пустой — ''."""
    if not login:
        return ""
    if len(login) <= 3:
        return (login[:1] or "") + "***"
    return login[:3] + "***"


async def get_referral_display_name(conn, user_id: int) -> str:
    """REG-047 / REG-048: безопасное ИМЯ реферала для UI и пушей инвайтеру.
    НИКОГДА не возвращает user_id, @username или телефон.

    Приоритет: full_name → email(маск.) → login(маск.). Возвращает:
      * 'Mi Lk' — отображаемое имя (TG first+last / введённое), НЕ кликабельный
        handle. По нему нельзя перейти в чат реферала.
      * 'joh•••@gmail.com' — email маскирован (PII).
      * 'my_•••' — login маскирован (PII).
      * '' — имени нет, caller подставит universal phrase «Ваш реферал …».

    ⚠️ @username НЕ показываем: это прямая ссылка в личный чат реферала
    (деанонимизация + спам-таргетинг). Телефон — тем более. Раньше отдавали
    '@username' — утечка ПДн в обычной реф-программе, убрано.
    """
    row = await conn.fetchrow(
        "SELECT full_name, email, login FROM users WHERE user_id = $1",
        int(user_id),
    )
    if not row:
        return ""
    full_name = (row["full_name"] or "").strip()
    email = (row["email"] or "").strip()
    login = (row["login"] or "").strip()
    if full_name:
        # На всякий случай срезаем ведущий '@' — чтобы TG не сделал имя мешеном.
        return full_name.lstrip("@").strip() or ""
    if email:
        return _mask_email(email)
    if login:
        return _mask_login(login)
    return ""


def format_referral_phrase(display_name: str, action: str) -> str:
    """REG-047: 'Реферал @user добавил первое устройство' если есть
    display_name (от get_referral_display_name), иначе универсальное
    'Ваш реферал добавил первое устройство'. Используется в
    transactions.description и в пушах (caller HTML-escape'ит при
    необходимости)."""
    if display_name:
        return f"Реферал {display_name} {action}"
    return f"Ваш реферал {action}"


async def grant_referral_cpa_bonus(
    conn,
    inviter_id: int,
    referral_id: int,
    kind: str,
    amount: float,
    *,
    description: str,
) -> bool:
    """REG-043: атомарно выдаёт CPA-бонус инвайтеру если флаг на стороне
    реферала ещё не выставлен (one-shot per-referral). Возвращает True
    если бонус действительно начислен.

    Защита от race: lock_user(referral_id) — гарантирует что при
    одновременных вызовах (например параллельные add_device или одновременный
    webhook + admin-sync) выдача случится ровно один раз.

    Caller отвечает за вызов внутри `async with conn.transaction()` —
    мы не открываем вложенную, чтобы не делиться lock'ом.

    kind ∈ {'first_device', 'first_topup'} → колонка флага в users.
    """
    from core import db  # локальный импорт чтобы избежать circular на старте
    column = _REFERRAL_CPA_FLAG_COLUMNS.get(kind)
    if not column:
        raise ValueError(f"grant_referral_cpa_bonus: unknown kind={kind!r}")
    if amount <= 0:
        return False
    await db.lock_user(conn, int(referral_id))
    already = bool(await conn.fetchval(
        f"SELECT {column} FROM users WHERE user_id = $1",
        int(referral_id),
    ))
    if already:
        return False
    await add_balance(
        conn, int(inviter_id), float(amount),
        "Бонус за приведённого друга",
        description,
        is_bonus=True,
    )
    await conn.execute(
        f"UPDATE users SET {column} = TRUE WHERE user_id = $1",
        int(referral_id),
    )
    return True


async def mark_referral_activated(conn, referral_id: int) -> bool:
    """REG-043: ставит referral_activated_notified=TRUE если ещё FALSE.
    Возвращает True если флаг переключился (caller должен отправить
    activation-notify). Иначе False (уже уведомили раньше).

    Под lock_user(referral_id) — защита от двойного срабатывания при
    параллельных событиях (одновременный add_device + первое пополнение)."""
    from core import db

    await db.lock_user(conn, int(referral_id))
    row = await conn.fetchrow(
        "SELECT referral_activated_notified FROM users WHERE user_id = $1",
        int(referral_id),
    )
    if not row or bool(row["referral_activated_notified"]):
        return False
    await conn.execute(
        "UPDATE users SET referral_activated_notified = TRUE WHERE user_id = $1",
        int(referral_id),
    )
    return True


async def bump_referral_revshare(conn, referral_id: int, amount: float) -> None:
    """REG-043: суммируем выплаченный RevShare per-referral для аналитики
    (cap в v2 не применяется). Caller должен уже держать lock на referral_id
    или быть единственным писателем в этой tx."""
    if amount <= 0:
        return
    await conn.execute(
        "UPDATE users SET referral_revshare_total = referral_revshare_total + $1 "
        "WHERE user_id = $2",
        Decimal(str(round(float(amount), 2))), int(referral_id),
    )


def revshare_destination(is_partner: bool) -> str:
    """Куда идёт реф-revshare: партнёр (блогер) → выводимый сейф ('vault',
    partner_earnings, откатываемо → конвертация в USDT), обычный пригласивший →
    тратимый balance_bonus ('balance', как раньше). Чистая, тест = бой."""
    return "vault" if is_partner else "balance"


def revshare_amount(amount: float, percent: float) -> float:
    """Сумма реф-revshare с пополнения (округл. до копеек). Чистая, тест = бой."""
    return round(float(amount) * float(percent) / 100.0, 2)


def partner_accrual_gated_by_mode() -> bool:
    """Зависит ли начисление партнёрского сейфа от бонус-режима (PROMO_MODE)?
    НЕТ: партнёр (блогер) зарабатывает 10% с пополнений своих рефералов при ЛЮБОМ
    BONUS_MODE (cpa/revshare/sub_trial). Раньше в cpa-режиме сейф молчал (гейт
    `if PROMO_MODE: return` съедал начисление) — это был баг. Чистая, тест = бой."""
    return False


def apply_partner_debt(gross_rub: float, debt_rub: float) -> dict:
    """Гашение скрытого долга партнёра из нового начисления. Долг возник, когда
    реферал вернул платёж после конвертации (converted снять нельзя). Новое
    начисление сперва гасит долг, партнёру капает остаток.
      net = max(0, gross − debt); consumed = min(gross, debt);
      remaining_debt = debt − consumed.
    Возвращает {net, consumed, remaining_debt}. Чистая (тест = бой)."""
    gross = max(0.0, round(float(gross_rub or 0), 2))
    debt = max(0.0, round(float(debt_rub or 0), 2))
    consumed = round(min(gross, debt), 2)
    return {
        "net": round(gross - consumed, 2),
        "consumed": consumed,
        "remaining_debt": round(debt - consumed, 2),
    }


async def accrue_partner_earning(conn, partner_id: int, referral_id: int,
                                 amount_rub: float, source_payment_ref: str | None) -> float:
    """Записать pending-accrual реф-заработка партнёра (в RUB, привязка к платежу для
    отката). Конвертация в USDT — cron через PARTNER_CONVERT_DELAY_DAYS дней; откат
    при возврате реферала — void pending этого платежа. Caller уже в транзакции.

    Перед начислением ГАСИТ скрытый долг партнёра (`users.partner_debt_rub`) —
    долг возникает, когда реферал вернул платёж после конвертации (converted снять
    нельзя). Партнёру капает ТОЛЬКО остаток после гашения. Возвращает фактически
    начисленную (net) сумму — 0, если долг съел всё."""
    if amount_rub <= 0:
        return 0.0
    debt = float(await conn.fetchval(
        "SELECT COALESCE(partner_debt_rub, 0)::float8 FROM users WHERE user_id = $1",
        int(partner_id)) or 0.0)
    plan = apply_partner_debt(float(amount_rub), debt)
    if plan["consumed"] > 0:
        await conn.execute(
            "UPDATE users SET partner_debt_rub = $1 WHERE user_id = $2",
            Decimal(str(plan["remaining_debt"])), int(partner_id))
    net = float(plan["net"])
    if net <= 0:
        return 0.0
    # debt_offset_rub — сколько из этого начисления ушло на погашение долга
    # (прозрачно: видно в детали начисления в ЛК).
    await conn.execute(
        """INSERT INTO partner_earnings
              (partner_id, referral_id, source_payment_ref, amount_rub, state, debt_offset_rub)
           VALUES ($1, $2, $3, $4, 'pending', $5)""",
        int(partner_id), int(referral_id), (source_payment_ref or None),
        Decimal(str(round(net, 2))), Decimal(str(round(plan["consumed"], 2))),
    )
    return net


def is_earning_clawbackable(state: str) -> bool:
    """Можно ли снять accrual при возврате реферала: только `pending` (converted —
    уже в USDT, зафиксирован; voided — уже снят). Чистая, тест = бой."""
    return state == "pending"


async def _process_partner_refund_rows(conn, rows) -> int:
    """Обработать возврат для набора accrual'ов партнёра. Для КАЖДОГО пишем
    ОТДЕЛЬНУЮ строку возврата (state='refund', amount_rub<0) — строку прихода
    (начисление) НЕ мутируем в минус, она остаётся видимой (математика прозрачна:
    +приход и −возврат отдельными строками). Затем:
      • pending  → помечаем accrual state='refunded' (сумма остаётся +, но БОЛЬШЕ
        НЕ конвертируется) + clawback_debited;
      • converted (уже в USDT, вернуть нельзя) → сумму вешаем долгом партнёра
        (`users.partner_debt_rub`, «заморозка» уходит в минус, гасится из будущих
        начислений) + clawback_debited.
    Идемпотентно (обрабатываем только clawback_debited=FALSE). Возвращает число
    возвращённых pending-начислений."""
    n_pending = 0
    for r in rows:
        amt = round(float(r["a"] or 0), 2)
        if amt <= 0:
            continue
        await conn.execute(
            """INSERT INTO partner_earnings
                  (partner_id, referral_id, source_payment_ref, amount_rub, state)
               VALUES ($1, $2, $3, $4, 'refund')""",
            int(r["partner_id"]), r["referral_id"], r["source_payment_ref"],
            Decimal(str(-amt)))
        if r["state"] == "pending":
            await conn.execute(
                "UPDATE partner_earnings SET state = 'refunded', clawback_debited = TRUE "
                "WHERE id = $1", int(r["id"]))
            n_pending += 1
        else:  # converted → долг партнёра
            await conn.execute(
                "UPDATE users SET partner_debt_rub = ROUND(partner_debt_rub + $1, 2) "
                "WHERE user_id = $2", Decimal(str(amt)), int(r["partner_id"]))
            await conn.execute(
                "UPDATE partner_earnings SET clawback_debited = TRUE WHERE id = $1",
                int(r["id"]))
    return n_pending


async def void_partner_earnings_for_payment(conn, source_payment_ref: str | None) -> int:
    """Возврат конкретного платежа: по каждому реф-начислению этого платежа пишем
    отдельную строку возврата (приход остаётся видимым). pending → 'refunded' (не
    конвертируется), converted → долг партнёра. Идемпотентно. Возвращает число
    возвращённых pending-начислений."""
    if not source_payment_ref:
        return 0
    rows = await conn.fetch(
        """SELECT id, partner_id, referral_id, source_payment_ref,
                  amount_rub::float8 AS a, state
             FROM partner_earnings
            WHERE source_payment_ref = $1 AND state IN ('pending', 'converted')
                  AND clawback_debited = FALSE""",
        str(source_payment_ref))
    return await _process_partner_refund_rows(conn, rows)


async def void_partner_earnings_for_referral(conn, referral_id: int) -> int:
    """Возврат всех реф-начислений этого реферала (общий возврат, не привязан к
    платежу). Механика та же, что и `_for_payment`. Идемпотентно."""
    rows = await conn.fetch(
        """SELECT id, partner_id, referral_id, source_payment_ref,
                  amount_rub::float8 AS a, state
             FROM partner_earnings
            WHERE referral_id = $1 AND state IN ('pending', 'converted')
                  AND clawback_debited = FALSE""",
        int(referral_id))
    return await _process_partner_refund_rows(conn, rows)


async def apply_topup_referral_rewards(
    conn,
    referral_user_id: int,
    amount: float,
    payment_ref: str,
) -> dict:
    """REG-045: общий helper для PROMO=False рефералки на пополнение.
    Используется и в payments.apply_payment_status (Platega webhook),
    и в admin_panel.api_user_topup (ручное пополнение через админку).

    Caller должен:
      * Уже находиться внутри `async with conn.transaction()`.
      * Уже взять lock на user_id реферала (через lock_user или lock_two_users
        — если есть инвайтер). Если lock не взят, мы НЕ берём его второй раз
        (lock_user safe для повторного вызова в той же tx, но caller знает
        контекст лучше).
      * Уже сделать add_balance/INSERT в payments — мы СЧИТАЕМ что текущее
        пополнение включено в cumulative SUM (для CPA-порога).

    Что делает (только если referral_user_id имеет invited_by И PROMO_MODE=False):
      1. CPA first_topup — если cumulative confirmed payments ≥ threshold
         и флаг ещё не выставлен → выдаёт инвайтеру CPA_FIRST_TOPUP_BONUS_RUB.
      2. Activation-notify — ставит referral_activated_notified=TRUE
         (idempotent). Если CPA выдан — флаг = TRUE, но отдельный пуш
         НЕ шлётся (caller увидит cpa_topup_granted=True и пошлёт только CPA).
      3. RevShare REFERRAL_REVSHARE_PERCENT % с этого пополнения →
         balance_bonus инвайтера + bump_referral_revshare.

    Что НЕ делает:
      * Не шлёт уведомления — это caller'у после commit (через
        notifications.notify_ref_*). Возвращаемый dict содержит весь
        контекст для решения какие пуши отправлять.

    Возвращает:
      {
          "inviter_id":           int | None,   # None если рефералки нет
          "cpa_topup_granted":    bool,         # был ли выдан CPA-бонус
          "cpa_topup_amount":     float,        # сумма CPA (для пуша)
          "activation_notify":    bool,         # надо ли слать ref_activated
          "revshare_amount":      float,        # 0 если не было RevShare
          "revshare_percent":     float,
          "display_name":         str,          # REG-047: для пушей и UI
                                                #  '' = у реферала ничего нет
      }
    """
    from core import config  # локально, чтобы избежать circular
    result = {
        "inviter_id":        None,
        "cpa_topup_granted": False,
        "cpa_topup_amount":  0.0,
        "activation_notify": False,
        "revshare_amount":   0.0,
        "revshare_percent":  float(config.REFERRAL_REVSHARE_PERCENT),
        "revshare_to_vault": False,
        "display_name":      "",
    }
    inviter = await conn.fetchrow(
        """SELECT invited_by,
                  (SELECT COALESCE(is_partner, FALSE) FROM users i
                    WHERE i.user_id = u.invited_by) AS inviter_is_partner
             FROM users u WHERE u.user_id = $1""",
        int(referral_user_id),
    )
    inviter_id = inviter["invited_by"] if inviter else None
    if not inviter_id:
        return result
    result["inviter_id"] = int(inviter_id)
    inviter_is_partner = bool(inviter["inviter_is_partner"])
    result["revshare_to_vault"] = inviter_is_partner
    # REG-047: display_name реферала для UI/пушей вместо user_id.
    display_name = await get_referral_display_name(conn, int(referral_user_id))
    result["display_name"] = display_name

    # Партнёрский сейф (выводимые 10%) НЕ зависит от бонус-режима: партнёр (блогер)
    # зарабатывает с КАЖДОГО пополнения своих рефералов при любом BONUS_MODE. Считаем и
    # начисляем ДО гейта `if PROMO_MODE` — раньше в cpa-режиме гейт съедал начисление,
    # сейф молчал (Bug B). Обычный (не-партнёр) revshare — ниже, только вне PROMO_MODE.
    revshare = revshare_amount(amount, config.REFERRAL_REVSHARE_PERCENT)
    if inviter_is_partner and revshare > 0:
        # Выводимый сейф (RUB pending, откатываемо → USDT), НЕ тратимый balance_bonus.
        # accrue гасит скрытый долг партнёра — партнёру капает net (может быть 0).
        net_accrued = await accrue_partner_earning(
            conn, int(inviter_id), int(referral_user_id), revshare, payment_ref,
        )
        if net_accrued > 0:
            await bump_referral_revshare(conn, int(referral_user_id), net_accrued)
        result["revshare_amount"] = net_accrued

    if config.PROMO_MODE:
        # PROMO=True: обычным за пополнения ничего не платим, balance-RevShare выключен,
        # CPA только за первое устройство (выдаётся в device_service). Партнёрский сейф
        # выше УЖЕ начислен (он от режима не зависит).
        return result

    # ПАРТНЁРСКАЯ программа = ТОЛЬКО 10% в выводимый сейф (accrue выше). Никаких
    # обычных реф-бонусов: ни CPA-50₽ за первое пополнение, ни balance-revshare,
    # ни activation-пуша. Партнёрский реферал (пришёл по промокоду/ссылке партнёра)
    # не участвует в обычной реф-программе. Всё ниже — только для НЕ-партнёра.
    if inviter_is_partner:
        return result

    # CPA first_topup: cumulative confirmed payments этого юзера ≥ threshold.
    # Текущее пополнение УЖЕ включено (caller сделал INSERT payments + UPDATE
    # status=confirmed ДО вызова этого helper'а).
    if config.CPA_FIRST_TOPUP_BONUS_RUB > 0:
        total_confirmed = await conn.fetchval(
            """SELECT COALESCE(SUM(amount), 0) FROM payments
               WHERE user_id = $1 AND status = 'confirmed'""",
            int(referral_user_id),
        )
        if float(total_confirmed) >= config.CPA_FIRST_TOPUP_THRESHOLD_RUB:
            granted = await grant_referral_cpa_bonus(
                conn,
                inviter_id=int(inviter_id),
                referral_id=int(referral_user_id),
                kind="first_topup",
                amount=float(config.CPA_FIRST_TOPUP_BONUS_RUB),
                # REG-047: имя/email/login вместо user_id.
                description=format_referral_phrase(
                    display_name,
                    f"достиг {config.CPA_FIRST_TOPUP_THRESHOLD_RUB:.0f}₽ пополнений",
                ),
            )
            if granted:
                result["cpa_topup_granted"] = True
                result["cpa_topup_amount"] = float(config.CPA_FIRST_TOPUP_BONUS_RUB)

    # Activation-notify: совмещаем с CPA (REG-043, решение Мухаммада). Флаг
    # ставим TRUE параллельно, но пуш ref_activated НЕ шлётся если уже
    # отправлен ref_cpa_topup — он информативнее.
    activated_now = await mark_referral_activated(conn, int(referral_user_id))
    result["activation_notify"] = activated_now and not result["cpa_topup_granted"]

    # RevShare с КАЖДОГО пополнения → тратимый balance_bonus. ТОЛЬКО для НЕ-партнёра:
    # партнёру уже начислили в выводимый сейф выше (до гейта PROMO_MODE). cap в v2 нет.
    if not inviter_is_partner and revshare > 0:
        # REG-047: текст вида '10% от пополнения @user' / '… реферала' — без user_id.
        revshare_target = display_name if display_name else "реферала"
        await add_balance(
            conn, int(inviter_id), revshare,
            "Реферальное вознаграждение",
            f"{config.REFERRAL_REVSHARE_PERCENT:.0f}% от пополнения {revshare_target}",
            is_bonus=True,
        )
        await bump_referral_revshare(conn, int(referral_user_id), revshare)
        result["revshare_amount"] = revshare
    return result


async def allocate_user_id(conn) -> int:
    """REG-029: native PostgreSQL SEQUENCE. nextval всегда выдаёт следующее
    значение, никогда не возвращается назад — даже после hard_delete
    последнего юзера. Это критично: иначе orphan-данные из identity_history /
    device_traffic_snapshots / других таблиц прицепляются к новому юзеру.

    sequence создан в migrate.py с START 10^13 — чтобы не пересекаться с
    историческими user_id = tg_id (< 10^10) и старыми email-юзерами
    (10^12..10^13)."""
    val = await conn.fetchval("SELECT nextval('users_user_id_seq')")
    return int(val)


async def allocate_email_user_id(conn) -> int:
    """Backward-compat alias на allocate_user_id (REG-025/029)."""
    return await allocate_user_id(conn)


# ────────── Тарифы (эпик C) ──────────
async def get_plans(conn, *, active_only: bool = True) -> list[dict]:
    from stores import bypass
    where = "WHERE is_active AND NOT COALESCE(is_private, FALSE) " if active_only else ""
    rows = await conn.fetch(
        f"SELECT id, name, price_per_day::float8 AS price_per_day, description, "
        f"       is_active, sort_order, COALESCE(is_private, FALSE) AS is_private, "
        f"       COALESCE(sub_format, 'plain') AS sub_format, "
        f"       COALESCE(billing_period, 'day') AS billing_period, "
        f"       COALESCE(is_bypass, FALSE) AS is_bypass, "
        f"       COALESCE(built_in_reserve, FALSE) AS built_in_reserve, "
        f"       COALESCE(cdn_standalone, FALSE) AS cdn_standalone, "
        f"       COALESCE(cdn_testing, FALSE) AS cdn_testing, "
        f"       data_quota_gb, price_tiers, quota_tiers, "
        f"       bonus_role, bonus_days, bonus_convert_to_plan_id, announce, "
        f"       device_slots, duration_days, base_tickets "
        f"FROM plans {where}ORDER BY sort_order, id"
    )
    out = []
    for r in rows:
        d = dict(r)
        d["price_tiers"] = _parse_price_tiers(d.get("price_tiers"))
        d["quota_tiers"] = _parse_price_tiers(d.get("quota_tiers"))
        out.append(d)
    # Клиентский список (active_only) — прячем КРИВО настроенные тарифы: месячный
    # без валидной сетки цен (клиент не активирует) И тариф без привязанных
    # серверов/пулов (пустой /sub). Админ (active_only=False) видит всё, чтобы
    # починить. Чистая bypass.plan_sellable (тест=бой); has_binding — один запрос
    # plan_servers∪plan_pools.
    if active_only:
        _bound = {r["plan_id"] for r in await conn.fetch(
            "SELECT plan_id FROM plan_servers UNION SELECT plan_id FROM plan_pools")}
        out = [p for p in out
               if bypass.plan_sellable(p, has_binding=(p["id"] in _bound))]
    return out


async def get_plan(conn, plan_id) -> dict | None:
    r = await conn.fetchrow(
        "SELECT id, name, price_per_day::float8 AS price_per_day, description, "
        "       is_active, sort_order, COALESCE(is_private, FALSE) AS is_private, "
        "       COALESCE(sub_format, 'plain') AS sub_format, "
        "       COALESCE(billing_period, 'day') AS billing_period, "
        "       COALESCE(is_bypass, FALSE) AS is_bypass, "
        "       COALESCE(built_in_reserve, FALSE) AS built_in_reserve, "
        "       COALESCE(cdn_standalone, FALSE) AS cdn_standalone, "
        "       data_quota_gb, price_tiers, quota_tiers, "
        "       bonus_role, bonus_days, bonus_convert_to_plan_id, device_slots, duration_days, base_tickets "
        "FROM plans WHERE id = $1",
        int(plan_id),
    )
    if not r:
        return None
    d = dict(r)
    d["price_tiers"] = _parse_price_tiers(d.get("price_tiers"))
    d["quota_tiers"] = _parse_price_tiers(d.get("quota_tiers"))
    return d


async def selectable_plan(conn, plan_id, user_id):
    """Ручной выбор, включая старые кнопки бота и прямой запрос по ID."""
    plan = await get_plan(conn, plan_id)
    if not plan or not plan["is_active"]:
        return None
    if plan["is_private"]:
        if user_id is None:
            return None
        allowed = await get_plans_for_user(conn, user_id)
        if not any(p["id"] == plan["id"] for p in allowed):
            return None
    return plan


async def get_bonus_plan(conn, role: str) -> dict | None:
    """Тариф, помеченный бонусной ролью в карточке ('welcome' — приветственный/пробный,
    'promo' — промокод). Роль — синглтон (гарантирует api_plans_save), берём активный.
    Возвращает {id, name, bonus_days, convert_to, billing_period} или None (роль не
    назначена → грант недоступен, fail-soft)."""
    r = await conn.fetchrow(
        "SELECT id, name, COALESCE(bonus_days, 0) AS bonus_days, "
        "       bonus_convert_to_plan_id AS convert_to, "
        "       COALESCE(billing_period, 'day') AS billing_period "
        "  FROM plans WHERE bonus_role = $1 AND is_active = TRUE "
        " ORDER BY id LIMIT 1",
        str(role),
    )
    return dict(r) if r else None


# ────────── Private plans (grant/revoke) ──────────
async def list_user_allowed_plans(conn, user_id: int) -> list[dict]:
    """Приватные тарифы к которым у юзера есть grant. Для админ-модалки."""
    rows = await conn.fetch(
        """SELECT p.id, p.name, uap.granted_at, uap.granted_by
             FROM user_allowed_plans uap
             JOIN plans p ON p.id = uap.plan_id
            WHERE uap.user_id = $1
            ORDER BY p.sort_order, p.id""",
        int(user_id),
    )
    return [
        {"plan_id": r["id"], "plan_name": r["name"],
         "granted_at": r["granted_at"].isoformat() if r["granted_at"] else None,
         "granted_by": r["granted_by"]}
        for r in rows
    ]


async def grant_plan_access(conn, user_id: int, plan_id: int,
                             granted_by: str = "admin") -> None:
    """Выдать доступ юзеру к приватному тарифу. Idempotent (ON CONFLICT)."""
    await conn.execute(
        """INSERT INTO user_allowed_plans (user_id, plan_id, granted_by)
           VALUES ($1, $2, $3)
           ON CONFLICT (user_id, plan_id) DO NOTHING""",
        int(user_id), int(plan_id), granted_by,
    )


async def revoke_plan_access(conn, user_id: int, plan_id: int) -> None:
    """Отозвать доступ. Не удаляет уже созданные устройства этого тарифа —
    это отдельная админ-операция."""
    await conn.execute(
        "DELETE FROM user_allowed_plans WHERE user_id = $1 AND plan_id = $2",
        int(user_id), int(plan_id),
    )


async def get_plans_for_user(conn, user_id: int,
                              *, active_only: bool = True) -> list[dict]:
    """Тарифы доступные конкретному юзеру.

    Три слоя:
      1. tariff_access allow-list — если есть строки kind='allow', возвращаем
         только эти plans (сильнее всего остального).
      2. **Приватные тарифы**: `plans.is_private=TRUE` видны только тем, у
         кого есть строка в `user_allowed_plans`.
      3. tariff_access deny-list — исключение по-plan.

    Публичные тарифы (`is_private=FALSE`) видны всем; приватные — только
    юзерам с явным grant.

    Используется в кабинете (добавление устройства, смена тарифа), биллинге.
    Админ-вкладка Тарифы по-прежнему использует `get_plans` (полный список).
    """
    from stores import bypass
    # Тарифы с привязанными нодами (plan_servers∪plan_pools) — для фильтра кривых
    # (без нод → пустой /sub). Считаем один раз, только для клиентского списка.
    _bound = ({r["plan_id"] for r in await conn.fetch(
        "SELECT plan_id FROM plan_servers UNION SELECT plan_id FROM plan_pools")}
        if active_only else set())
    allow_ids = await conn.fetch(
        "SELECT plan_id FROM tariff_access WHERE user_id = $1 AND kind = 'allow'",
        int(user_id),
    )
    if allow_ids:
        # allow-list перекрывает всё. is_private тут игнорируется — если
        # админ явно указал allow, значит хочет чтобы юзер видел.
        ids = [int(r["plan_id"]) for r in allow_ids]
        where = "WHERE id = ANY($1::int[])"
        if active_only:
            where += " AND is_active = TRUE"
        rows = await conn.fetch(
            f"SELECT id, name, price_per_day::float8 AS price_per_day, "
            f"       description, is_active, sort_order, "
            f"       COALESCE(is_private, FALSE) AS is_private, "
            f"       COALESCE(billing_period, 'day') AS billing_period, "
            f"       COALESCE(is_bypass, FALSE) AS is_bypass, "
            f"       data_quota_gb, price_tiers, quota_tiers, duration_days "
            f"FROM plans {where} ORDER BY sort_order, id",
            ids,
        )
        _out = _with_parsed_tiers(rows)
        return ([p for p in _out
                 if bypass.plan_sellable(p, has_binding=(p["id"] in _bound))]
                if active_only else _out)
    where = []
    params: list = [int(user_id)]
    if active_only:
        where.append("p.is_active = TRUE")
    where_clause = (" AND " + " AND ".join(where)) if where else ""
    rows = await conn.fetch(
        f"""SELECT p.id, p.name, p.price_per_day::float8 AS price_per_day,
                  p.description, p.is_active, p.sort_order,
                  COALESCE(p.is_private, FALSE) AS is_private,
                  COALESCE(p.billing_period, 'day') AS billing_period,
                  COALESCE(p.is_bypass, FALSE) AS is_bypass,
                  p.data_quota_gb, p.price_tiers, p.quota_tiers, p.duration_days
           FROM plans p
           WHERE p.id NOT IN (
               SELECT plan_id FROM tariff_access
               WHERE user_id = $1 AND kind = 'deny'
           )
             AND (
                 COALESCE(p.is_private, FALSE) = FALSE
                 OR EXISTS (
                     SELECT 1 FROM user_allowed_plans
                      WHERE user_id = $1 AND plan_id = p.id
                 )
             ){where_clause}
           ORDER BY p.sort_order, p.id""",
        *params,
    )
    _out = _with_parsed_tiers(rows)
    # Прячем криво настроенные тарифы от клиента (месячный без сетки цен / без нод). См. get_plans.
    return ([p for p in _out
             if bypass.plan_sellable(p, has_binding=(p["id"] in _bound))]
            if active_only else _out)


async def get_tariff_access(conn, user_id: int) -> list[dict]:
    """Все строки tariff_access для юзера. Используется в админ-модалке."""
    rows = await conn.fetch(
        """SELECT ta.plan_id, ta.kind, ta.created_at,
                  p.name AS plan_name
           FROM tariff_access ta
           JOIN plans p ON p.id = ta.plan_id
           WHERE ta.user_id = $1
           ORDER BY p.sort_order, p.id""",
        int(user_id),
    )
    return [dict(r) for r in rows]


async def set_tariff_access(conn, user_id: int, plan_id: int,
                             kind: str | None) -> None:
    """kind='allow'|'deny' — UPSERT; kind=None — DELETE (сброс к default)."""
    if kind is None:
        await conn.execute(
            "DELETE FROM tariff_access WHERE user_id = $1 AND plan_id = $2",
            int(user_id), int(plan_id),
        )
        return
    if kind not in ("allow", "deny"):
        raise ValueError(f"kind must be allow/deny/None, got {kind!r}")
    await conn.execute(
        """INSERT INTO tariff_access (user_id, plan_id, kind)
           VALUES ($1, $2, $3)
           ON CONFLICT (user_id, plan_id) DO UPDATE SET kind = EXCLUDED.kind""",
        int(user_id), int(plan_id), kind,
    )


async def create_admin_user(conn, login: str, password_hash: str,
                             balance_main: float = 0.0,
                             balance_bonus: float = 0.0) -> int:
    """Создаёт кабинет без email/TG (только login+password). Используется
    админ-endpoint'ом «+ Создать ЭК». Возвращает user_id."""
    login_norm = (login or "").strip()
    if not login_norm:
        raise ValueError("login required")
    user_id = await allocate_user_id(conn)
    user_short = derive_user_short(user_id)
    await conn.execute(
        """INSERT INTO users (user_id, login, user_short, password_hash,
                              balance_main, balance_bonus, email_verified_at)
           VALUES ($1, $2, $3, $4, $5::numeric, $6::numeric, CURRENT_TIMESTAMP)""",
        int(user_id), login_norm, user_short, password_hash,
        Decimal(str(float(balance_main))), Decimal(str(float(balance_bonus))),
    )
    return int(user_id)


# Резервный «служебный» юзер — владелец debug-ключей из админки (api/admin/
# debug_keys.py). Логин заведомо невалидный для входа (не bcrypt-хеш пароля),
# баланс 0 — debug-устройства не биллятся. Создаётся один раз, лениво.
DEBUG_KEYS_LOGIN = "__debug_keys__"


async def ensure_debug_user(conn) -> int:
    """user_id служебного владельца debug-ключей (создаёт при первом вызове)."""
    row = await conn.fetchrow(
        "SELECT user_id FROM users WHERE login = $1", DEBUG_KEYS_LOGIN,
    )
    if row:
        return int(row["user_id"])
    return await create_admin_user(
        conn, DEBUG_KEYS_LOGIN, "!disabled-debug-account", 0.0, 0.0,
    )


async def get_user_by_login(conn, login: str) -> dict | None:
    """Точное совпадение по users.login (для /auth/login)."""
    login_norm = (login or "").strip()
    if not login_norm:
        return None
    r = await conn.fetchrow(
        """SELECT user_id, login, email, password_hash, email_verified_at,
                  balance_main::float8 AS balance_main,
                  balance_bonus::float8 AS balance_bonus
           FROM users WHERE login = $1""",
        login_norm,
    )
    return dict(r) if r else None


# ────────── Трафик (эпик G) ──────────
_BYTE_UNITS = ("Б", "КБ", "МБ", "ГБ", "ТБ")


def format_bytes(n: int | float | None) -> str:
    """Человекочитаемое представление: '12.3 МБ' / '1.5 ГБ' / '— Б' для 0."""
    n = float(n or 0)
    if n < 1024:
        return f"{int(n)} Б"
    for unit in _BYTE_UNITS[1:]:
        n /= 1024
        if n < 1024:
            # Без знаков после запятой если ≥100, иначе 1 знак
            return f"{n:.0f} {unit}" if n >= 100 else f"{n:.1f} {unit}"
    return f"{n:.1f} {_BYTE_UNITS[-1]}"


async def get_device_traffic_period(conn, device_id: str, since, until) -> dict:
    """Сумма дельт по устройству за период. Возвращает {up, down, total}."""
    r = await conn.fetchrow(
        """SELECT COALESCE(SUM(delta_up_bytes), 0)::bigint   AS up,
                  COALESCE(SUM(delta_down_bytes), 0)::bigint AS down
           FROM device_traffic_snapshots
           WHERE device_id = $1 AND captured_at >= $2 AND captured_at < $3""",
        str(device_id), since, until,
    )
    up = int(r["up"]) if r else 0
    down = int(r["down"]) if r else 0
    return {"up": up, "down": down, "total": up + down}


async def get_user_traffic_period(conn, user_id: int, since, until) -> dict:
    """Сумма дельт по всем устройствам юзера за период.
    Использует user_id из snapshots (а не JOIN с devices) — статистика
    юзера сохраняется даже после удаления устройства."""
    r = await conn.fetchrow(
        """SELECT COALESCE(SUM(delta_up_bytes), 0)::bigint   AS up,
                  COALESCE(SUM(delta_down_bytes), 0)::bigint AS down
           FROM device_traffic_snapshots
           WHERE user_id = $1 AND captured_at >= $2 AND captured_at < $3""",
        int(user_id), since, until,
    )
    up = int(r["up"]) if r else 0
    down = int(r["down"]) if r else 0
    return {"up": up, "down": down, "total": up + down}


async def get_default_plan(conn) -> dict | None:
    """Первый активный тариф по sort_order — используется когда юзер не выбрал
    тариф явно (старые клиенты, добавление через бот без выбора)."""
    plan_id = await conn.fetchval(
        "SELECT id FROM plans WHERE is_active AND NOT COALESCE(is_private, FALSE) "
        "ORDER BY sort_order, id LIMIT 1"
    )
    return await selectable_plan(conn, plan_id, None) if plan_id else None


async def calculate_daily_cost(conn, user_id: int, *,
                               exclude_bonus: bool = False) -> float:
    """Сумма price_per_day ПОДНЕВНЫХ устройств юзера. У устройств без plan_id
    (на случай если миграция не прошла) используется PRICE_PER_DEVICE.

    Phase 5: месячные (обход) устройства (plans.billing_period='month') НЕ входят
    в дневную стоимость — они оплачены разово по сетке и продлеваются раз в месяц
    (воркер sihabypass). Иначе кабинет считал бы их дневную цену и уводил юзера в
    «остановлено», когда денег нет, хотя месячное устройство ещё активно.

    `exclude_bonus=True` (карточка баланса) — не считать БОНУС/пробные подневные
    устройства: они бесплатны (биллинг их не трогает, см. _BULK_BILLING_SQL), поэтому
    подневной бонус-триал не должен давать «ежедневную стоимость» и «0 дней красным»
    (симметрично месячному бонусу в calculate_effective_daily_cost)."""
    sql = ("SELECT COALESCE(SUM(COALESCE(p.price_per_day, $2::numeric)), 0)::float8 "
           "FROM devices d LEFT JOIN plans p ON p.id = d.plan_id "
           "WHERE d.user_id = $1 AND COALESCE(p.billing_period, 'day') = 'day'")
    if exclude_bonus:
        sql += " AND NOT COALESCE(d.is_bonus, FALSE)"
    val = await conn.fetchval(sql, int(user_id), config.PRICE_PER_DEVICE)
    return float(val or 0)


async def subscription_overview(conn, user_id: int, balance: float) -> dict:
    """Числа карточки баланса (ЛК + бот) ОДНИМ запросом: дневная стоимость, остаток
    подписки (прогноз последней отключённой подписки) и счётчики устройств.

    Раньше бот делал ТРИ запроса (calculate_daily_cost + месячные строки + счётчики);
    теперь один проход по устройствам юзера + чистые `bypass.forecast_rows`
    (разложение) и `utils.subscription_card_numbers` (дисплей-цена + прогноз с ∞).
    Бонусные/пробные и приостановленные в прогноз не идут (не списываются).

    Возврат (dict):
      eff_daily_cost — «Ежедневная стоимость» (подневные + месячные/30);
      days_left      — остаток подписки (дней; DAYS_INFINITE → «неопределено»);
      days_approx    — прогноз оценочный (было продление месячной) → UI метит «≈»;
      device_count   — всего подписок у юзера;
      active_count   — не приостановленных;
      funds_paused   — приостановленных ОТ НЕХВАТКИ средств (is_paused И автопродление) —
                       для жёлтого бейджа/индикатора.

    Остаток/стоимость — чистые функции (тест=бой); этот слой лишь собирает строки."""
    from core import utils
    from stores import bypass, bypass_settings
    rows = await conn.fetch(
        """SELECT COALESCE(p.billing_period, 'day') AS billing_period,
                  COALESCE(d.is_paused, FALSE) AS is_paused,
                  COALESCE(d.auto_renew, TRUE) AS auto_renew,
                  COALESCE(d.is_bonus, FALSE) AS is_bonus,
                  COALESCE(d.user_count, 1) AS user_count,
                  p.price_tiers,
                  p.price_per_day::float8 AS plan_price,
                  d.expires_at
             FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
            WHERE d.user_id = $1""",
        int(user_id),
    )
    fr = bypass.forecast_rows(rows, default_grid=bypass_settings.tier_prices(),
                              price_per_device=config.PRICE_PER_DEVICE)
    active_count = sum(1 for r in rows if not r["is_paused"])
    funds_paused = sum(1 for r in rows if r["is_paused"] and r["auto_renew"])
    eff, days_left, days_approx = utils.subscription_card_numbers(
        fr, balance, has_active=active_count > 0)
    return {
        "eff_daily_cost": eff,
        "days_left": days_left,
        "days_approx": days_approx,
        "device_count": len(rows),
        "active_count": active_count,
        "funds_paused": funds_paused,
    }


async def get_device_with_plan(conn, device_id: str) -> dict | None:
    """Устройство + текущий тариф + plan_changed_at — для смены тарифа."""
    r = await conn.fetchrow(
        """SELECT d.id, d.user_id, d.plan_id, d.plan_changed_at, d.term_blocked,
                  d.device_short, d.short_id,
                  COALESCE(d.is_paused, FALSE) AS is_paused,
                  p.name AS plan_name, p.price_per_day::float8 AS plan_price,
                  COALESCE(p.billing_period, 'day') AS billing_period
           FROM devices d
           LEFT JOIN plans p ON p.id = d.plan_id
           WHERE d.id = $1""",
        str(device_id),
    )
    return dict(r) if r else None


# Разрешённые сортировки. Ключ приходит из панели, значение — безопасный SQL.
# Блок C.2: SORT_FIELDS — sort + order. Frontend передаёт sort=<field>&order=<asc|desc>.
# Старые ключи (newest/oldest/topup_total) сохранены в SORT_MAP для backward-compat.
SORT_FIELDS = {
    "topup_total":   "q.topup_total",
    "topup_count":   "q.topup_count",
    "topup_streak":  "q.topup_streak",
    "balance":       "q.balance",
    "devices":       "q.device_count",
    "devices_total": "(q.device_count + q.devices_deleted_count)",
    "traffic":       "q.traffic_bytes",
    "created":       "q.created_ts",
    "inactive":      "q.is_inactive",
    "failures":      "q.broadcast_failures",
}

SORT_MAP = {
    "topup_total":  "q.topup_total DESC NULLS LAST, q.user_id DESC",
    "topup_count":  "q.topup_count DESC, q.user_id DESC",
    "topup_streak": "q.topup_streak DESC, q.topup_count DESC",
    "balance":      "q.balance DESC",
    "devices":      "q.device_count DESC, q.user_id DESC",
    "newest":       "q.created_ts DESC",
    "oldest":       "q.created_ts ASC",
    "inactive":     "q.is_inactive DESC, q.broadcast_failures DESC, q.user_id DESC",
    "failures":     "q.broadcast_failures DESC, q.user_id DESC",
    "traffic":      "q.traffic_bytes DESC, q.user_id DESC",
    "devices_total": "(q.device_count + q.devices_deleted_count) DESC, q.user_id DESC",
}


def _resolve_sort(sort: str, order: str) -> str:
    """Возвращает фрагмент ORDER BY. Если sort есть в SORT_FIELDS и задан order
    (asc/desc) — собирает динамически с tie-breaker'ом по user_id. Иначе
    fallback на SORT_MAP (старое поведение). NULLS LAST добавляем всегда —
    чтобы NULL'и не всплывали наверх ни при DESC, ни при ASC."""
    if sort in SORT_FIELDS:
        direction = "ASC" if (order or "").lower() == "asc" else "DESC"
        return f"{SORT_FIELDS[sort]} {direction} NULLS LAST, q.user_id DESC"
    return SORT_MAP.get(sort, SORT_MAP["topup_total"])

# Фильтры по статусу. Sprint 4: «Активен/Остановлен» завязано на
# subscription_stopped (флаг ставит билинг-cron при неудачном списании).
# Ручное уменьшение баланса админом — НЕ ставит статус «Остановлен».
STATUS_MAP = {
    "all":          "TRUE",
    "active":       "q.device_count > 0 AND COALESCE(q.subscription_stopped, FALSE) = FALSE",
    "stopped":      "q.device_count > 0 AND COALESCE(q.subscription_stopped, FALSE) = TRUE",
    "with_devices": "q.device_count > 0",
    "no_devices":   "q.device_count = 0",
    "inactive":     "q.is_inactive = TRUE",
}

# Sprint 3.D: статистика юзера (topup_count/total/streak, device_count/daily_cost)
# теперь хранится в materialized view user_topup_stats (refresh раз в час через
# arq cron). Этот запрос — лёгкий JOIN: users (PK) ←→ user_topup_stats (UNIQUE
# на user_id), без CTE и оконных функций per-request. Новый юзер появится в
# mview после ближайшего REFRESH; до этого LEFT JOIN отдаст 0 во всех полях.
_INNER = f"""
SELECT u.user_id,
       u.username,
       u.phone,
       u.email,
       u.google_email,
       u.login,
       u.tg_id,
       u.user_short,
       u.balance_main::float8                              AS balance_main,
       u.balance_bonus::float8                             AS balance_bonus,
       (u.balance_main + u.balance_bonus)::float8          AS balance,
       {msk_char('u.created_at', 'DD.MM.YYYY')}                 AS created,
       CAST(EXTRACT(EPOCH FROM u.created_at) AS BIGINT)    AS created_ts,
       u.is_inactive,
       {msk_char('u.inactive_since', 'DD.MM.YYYY HH24:MI')}      AS inactive_since,
       u.broadcast_failures,
       COALESCE(u.subscription_stopped, FALSE)             AS subscription_stopped,
       COALESCE(u.excluded_from_analytics, FALSE)          AS excluded_from_analytics,
       COALESCE(s.topup_count, 0)                          AS topup_count,
       COALESCE(s.topup_total, 0)::float8                  AS topup_total,
       COALESCE(s.topup_streak, 0)                         AS topup_streak,
       COALESCE(s.device_count, 0)                         AS device_count,
       COALESCE(s.daily_cost, 0)::float8                   AS daily_cost,
       COALESCE(tr.total_bytes, 0)::bigint                 AS traffic_bytes,
       (
         SELECT COUNT(*) FROM devices_history dh
         WHERE dh.user_id = u.user_id
       )                                                   AS devices_deleted_count
FROM users u
LEFT JOIN user_topup_stats   s  ON s.user_id  = u.user_id
LEFT JOIN user_traffic_total tr ON tr.user_id = u.user_id
WHERE u.is_deleted = FALSE
"""


def search_prefix(search: str) -> str:
    """Готовит параметр для поиска по ПРЕФИКСУ (начинается с): экранирует LIKE-
    спецсимволы (\\ % _) и добавляет '%' в конец. Пусто → ''. Чистая (тест=бой).
    Напр. 'siha' → 'siha%' (найдёт sihaclaude, но не claudesiha)."""
    s = (search or "").strip()
    if not s:
        return ""
    esc = s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc + "%"


def _build_filtered(search: str, status: str):
    """Возвращает (sql, params) с применёнными фильтрами (без сортировки/лимита).
    Поиск — по ПРЕФИКСУ (начинается с) по: user_id, TG id, username, short id,
    email, login, телефон И id устройства (EXISTS по devices)."""
    status_sql = STATUS_MAP.get(status, "TRUE")
    params: list = []
    where = [status_sql]
    prefix = search_prefix(search)
    if prefix:
        params.append(prefix)
        p = f"${len(params)}"
        where.append(
            f"(CAST(q.user_id AS TEXT) LIKE {p} ESCAPE '\\' OR "
            f" CAST(q.tg_id AS TEXT) LIKE {p} ESCAPE '\\' OR "
            f" q.username ILIKE {p} ESCAPE '\\' OR "
            f" COALESCE(q.user_short,'') ILIKE {p} ESCAPE '\\' OR "
            f" COALESCE(q.phone,'') ILIKE {p} ESCAPE '\\' OR "
            f" COALESCE(q.email,'') ILIKE {p} ESCAPE '\\' OR "
            f" COALESCE(q.google_email,'') ILIKE {p} ESCAPE '\\' OR "
            f" COALESCE(q.login,'') ILIKE {p} ESCAPE '\\' OR "
            f" EXISTS (SELECT 1 FROM devices d "
            f"          WHERE d.user_id = q.user_id AND "
            f"          (d.id ILIKE {p} ESCAPE '\\' OR "
            f"           COALESCE(d.device_short,'') ILIKE {p} ESCAPE '\\')))"
        )
    base = f"SELECT q.* FROM ({_INNER}) q WHERE {' AND '.join(where)}"
    return base, params


async def get_users(conn, *, search: str = "", status: str = "all",
                    sort: str = "topup_total", order: str = "desc",
                    page: int = 1, page_size: int = 25) -> dict:
    sort_sql = _resolve_sort(sort, order)

    page = max(1, int(page))
    page_size = min(100, max(1, int(page_size)))
    offset = (page - 1) * page_size

    base, params = _build_filtered(search, status)
    total = await conn.fetchval(f"SELECT COUNT(*) FROM ({base}) cnt", *params)

    limit_p = f"${len(params) + 1}"
    offset_p = f"${len(params) + 2}"
    rows = await conn.fetch(
        f"{base} ORDER BY {sort_sql} LIMIT {limit_p} OFFSET {offset_p}",
        *params, page_size, offset,
    )

    return {
        "users": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    }


_RECALC_EXPIRES_SQL = """
UPDATE users u
SET subscription_expires_at = CASE
    WHEN COALESCE(uc.daily_cost, 0) <= 0 THEN NULL
    WHEN (u.balance_main + u.balance_bonus) < uc.daily_cost THEN NULL
    ELSE NOW() + (
        ((u.balance_main + u.balance_bonus)::numeric / uc.daily_cost)
        * interval '1 day'
    )
END
FROM (
    SELECT
        $1::bigint AS user_id,
        COALESCE(SUM(COALESCE(p.price_per_day, $2::numeric)), 0)::numeric AS daily_cost
    FROM devices d
    LEFT JOIN plans p ON p.id = d.plan_id
    WHERE d.user_id = $1::bigint
) uc
WHERE u.user_id = uc.user_id
"""


async def recalc_expires_at(conn, user_id: int) -> None:
    """Sprint 4 (denorm): пересчитывает users.subscription_expires_at
    по текущему balance и daily_cost. Вызывать после любого изменения
    balance / devices / plans. NULL если устройств нет ИЛИ балансу не
    хватает даже на день (stopped)."""
    await conn.execute(_RECALC_EXPIRES_SQL, int(user_id), config.PRICE_PER_DEVICE)


def balance_change_record(old, new, label: str, default_note: str,
                          title: str | None = None,
                          comment: str | None = None,
                          record_kind: str = "action") -> dict | None:
    """Что записать в историю при admin-КОРРЕКТИРОВКЕ баланса. Чистая, тест=бой.

    None → баланс НЕ изменился (delta==0): запись НЕ пишем (не плодим +0.00₽ —
    боевой баг: правили один баланс, а запись приходила и по нетронутому).
    Иначе {type, title, description, amount, delta}:
      • type — вкладка истории ЛК (web._history_filters): `record_kind='action'`
        (деф.) → 'action' («Действия», как обычная админ-правка); `'transaction'`
        → по знаку: плюс → 'income' («Пополнения»+«Транзакции»), минус → 'expense'
        («Транзакции»). Для возврата ошибочного списания удобно 'transaction'.
        ⚠️ Меняется ТОЛЬКО категория истории — баланс ставится напрямую, рефералка/
        CPA НЕ триггерятся (CPA-кумулятив читает `payments`, не `transactions`).
      • title — свой заголовок (`title`), иначе дефолт `default_note`
        («Изменение … баланса (админ)»);
      • description — свой комментарий (`comment`), иначе
        «{label}: было X₽ → стало Y₽» (как на экране истории)."""
    o = round(float(old), 2)
    n = round(float(new), 2)
    delta = round(n - o, 2)
    if delta == 0:
        return None
    sign = "+" if delta >= 0 else "-"
    t = (title or "").strip() or default_note
    d = (comment or "").strip() or f"{label}: было {o:.2f}₽ → стало {n:.2f}₽"
    if record_kind == "transaction":
        tx_type = "income" if delta > 0 else "expense"
    else:
        tx_type = "action"
    return {"type": tx_type, "title": t, "description": d,
            "amount": f"{sign}{abs(delta):.2f}₽", "delta": delta}


async def _set_balance_column(conn, user_id, column: str, new_value, note: str, label: str,
                              *, title: str | None = None, comment: str | None = None,
                              record_kind: str = "action"):
    """Общая логика для set_balance_main / set_balance_bonus. Пишет транзакцию
    ТОЛЬКО если баланс реально изменился (см. balance_change_record) и уважает
    свои title/comment + record_kind (вкладка истории) админа (пусто → дефолт)."""
    async with conn.transaction():
        row = await conn.fetchrow(
            f"SELECT {column} AS val FROM users WHERE user_id = $1 FOR UPDATE",
            int(user_id),
        )
        if not row:
            return None
        old = float(row["val"])
        nb = round(float(new_value), 2)
        rec = balance_change_record(old, nb, label, note, title=title, comment=comment,
                                    record_kind=record_kind)
        if rec is not None:          # баланс изменился → UPDATE + запись в историю
            await conn.execute(
                f"UPDATE users SET {column} = $1 WHERE user_id = $2",
                Decimal(str(nb)), int(user_id),
            )
            await conn.execute(
                """INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                int(user_id), rec["type"], rec["title"], rec["description"],
                rec["amount"], Decimal(str(rec["delta"])),
            )
        # Sprint 4: после ручного изменения баланса админом — снимаем
        # subscription_stopped если новый balance уже покрывает daily_cost.
        await maybe_resume_subscription(conn, int(user_id))
    return nb


async def set_balance_main(conn, user_id, new_value,
                            note: str = "Изменение основного баланса (админ)",
                            *, title: str | None = None, comment: str | None = None,
                            record_kind: str = "action"):
    """Устанавливает основной баланс (реальные пополнения). title/comment/record_kind
    — свои заголовок/комментарий + вкладка истории админа (пусто → дефолт)."""
    return await _set_balance_column(conn, user_id, "balance_main", new_value, note,
                                     "Основной", title=title, comment=comment,
                                     record_kind=record_kind)


async def set_balance_bonus(conn, user_id, new_value,
                             note: str = "Изменение бонусного баланса (админ)",
                             *, title: str | None = None, comment: str | None = None,
                             record_kind: str = "action"):
    """Устанавливает бонусный баланс (бонусы + рефералка). title/comment/record_kind
    — свои заголовок/комментарий + вкладка истории админа (пусто → дефолт)."""
    return await _set_balance_column(conn, user_id, "balance_bonus", new_value, note,
                                     "Бонусный", title=title, comment=comment,
                                     record_kind=record_kind)


async def add_balance(conn, user_id: int, amount: float, title: str, description: str,
                      *, is_bonus: bool = False) -> None:
    """Атомарное начисление: при is_bonus=True попадает в balance_bonus
    (бонусы, рефералка), иначе — в balance_main (реальные пополнения).
    Параллельно пишется запись в transactions. Sprint 4: после
    пополнения снимает subscription_stopped если новый balance уже
    покрывает daily_cost."""
    column = "balance_bonus" if is_bonus else "balance_main"
    async with conn.transaction():
        await conn.execute(
            f"UPDATE users SET {column} = {column} + $1 WHERE user_id = $2",
            Decimal(str(round(float(amount), 2))), int(user_id),
        )
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
               VALUES ($1, 'income', $2, $3, $4, $5)""",
            int(user_id), title, description, f"+{float(amount):.0f}₽",
            Decimal(str(round(float(amount), 2))),
        )
        await maybe_resume_subscription(conn, int(user_id))


async def charge_activation(conn, user_id: int, amount: float, title: str,
                            description: str, items: list[dict] | None = None) -> float:
    """Списание за pro-rata активацию (остаток дня) + запись transactions
    type='expense'. Тонкая обёртка над существующим `charge_balance` (main→bonus,
    в минус не уходит). Возвращает фактически списанное. Вызывать ВНУТРИ
    транзакции вызывающего (add_device / maybe_resume / change_device_plan /
    set_auto_renew).

    items — детализация по устройствам (для «Детали» в истории ЛК): список dict
    с ключами device_id, device_short, device_name, plan_id, plan_name,
    price_per_day, hours, amount. Пишутся в transaction_items, привязанные к
    созданной транзакции. None → без детализации (как раньше)."""
    amt = round(float(amount), 2)
    if amt <= 0:
        return 0.0
    from_main, from_bonus = await charge_balance(conn, int(user_id), amt)
    charged = round(from_main + from_bonus, 2)
    if charged <= 0:
        return 0.0
    # A.1: сохраняем разложение списания (основной vs бонусный) для аналитики.
    txn_id = await conn.fetchval(
        """INSERT INTO transactions
              (user_id, type, title, description, amount, amount_num,
               spent_from_main, spent_from_bonus)
           VALUES ($1, 'expense', $2, $3, $4, $5, $6, $7) RETURNING id""",
        int(user_id), title, description,
        f"-{charged:.2f}₽", Decimal(str(-charged)),
        Decimal(str(round(from_main, 2))), Decimal(str(round(from_bonus, 2))),
    )
    if items:
        await _insert_transaction_items(conn, txn_id, items)
    return charged


async def _insert_transaction_items(conn, txn_id: int, items: list[dict]) -> None:
    """Пакетная вставка детализации транзакции (transaction_items). price_per_day
    NOT NULL в схеме → дефолт 0. amount/hours — опциональны (None допустим)."""
    rows = [
        (
            int(txn_id), it.get("device_id"), it.get("device_short"),
            it.get("device_name"), it.get("plan_id"), it.get("plan_name"),
            Decimal(str(it.get("price_per_day") or 0)),
            (int(it["hours"]) if it.get("hours") is not None else None),
            (Decimal(str(it["amount"])) if it.get("amount") is not None else None),
        )
        for it in items
    ]
    await conn.executemany(
        """INSERT INTO transaction_items
              (transaction_id, device_id, device_short, device_name,
               plan_id, plan_name, price_per_day, hours, amount_num)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
        rows,
    )


async def maybe_resume_subscription(conn, user_id: int) -> bool:
    """При пополнении баланса восстанавливаем устройства ОТ СТАРЫХ К НОВЫМ,
    пока баланс покрывает их суммарную стоимость (cumulative-fit, тот же
    порядок и порог, что и в billing.py). Работает в двух состояниях:
      • subscription_stopped=TRUE — весь ЛК был остановлен (не хватило даже
        на старейшее устройство). Снимаем флаг, если теперь хоть что-то
        помещается, и включаем помещающиеся устройства.
      • partial (subscription_stopped=FALSE, но часть устройств is_paused=
        TRUE) — на прошлом биллинге приостановили новейшие. На пополнении
        возвращаем их по одному, пока хватает баланса.

    Устройства, которые всё ещё не помещаются, остаются is_paused=TRUE и
    disable в панели (их не трогаем — лишний HTTP не нужен).

    Возвращает True если что-то восстановили (сняли stopped ИЛИ un-paused
    хотя бы одно устройство). Side-effect: ВСЕГДА пересчитывает
    subscription_expires_at — denorm консистентен после любого пополнения.

    МЕСЯЧНЫЕ (обход/СВОБОДА) с ✓автопродлением возобновляются ПЕРВЫМИ, отдельным
    проходом (списание месяца по сетке + reset&carry, а НЕ подневная cumulative-fit;
    бесплатные не воскрешаем) — он уменьшает баланс, поэтому подневной cumulative-fit
    ниже видит уже остаток. ✗автопродление месячных сюда не попадает (кнопка «Возобновить»).

    ⚠️ Ленивая активация (DEFERRED_ACTIVATION_ENABLED): возобновление паузы/стопа
    ПЕРЕНЕСЕНО с пополнения на ПЕРВЫЙ /sub (`device_service.resume_device_on_sub`,
    хук в `web._get_subscription_impl`). Пополнил баланс + стоит ✓автопродление →
    подписка оживает при заходе приложения за конфигом, НЕ мгновенно на топапе (иначе
    списание на топапе И повторно при /sub — боевой double-charge окт-2026). Поэтому
    при флаге топап/правка баланса/удаление НЕ возобновляют и НЕ списывают — только
    держат денорм `subscription_expires_at` консистентным; саму паузу/стоп снимет /sub
    (per-device). Флаг OFF → прежнее мгновенное возобновление пополнением (ниже).
    """
    # Заморозка по спору (Platega Disputed): НЕ возобновляем подписки (VPN off и
    # биллинг на паузе до разрешения). Денорм держим консистентным. Заморозку
    # снимет вебхук Platega (Confirmed — спор в нашу пользу) или админ вручную.
    if await conn.fetchval(
        "SELECT COALESCE(is_frozen, FALSE) FROM users WHERE user_id = $1",
        int(user_id),
    ):
        await recalc_expires_at(conn, int(user_id))
        return False
    if config.DEFERRED_ACTIVATION_ENABLED:
        # Возобновление делает /sub (resume_device_on_sub). Тут — только денорм.
        await recalc_expires_at(conn, int(user_id))
        return False

    # Месячный проход — до чтения баланса подневной логикой (он его меняет).
    from stores import device_service
    monthly_resumed = await device_service.resume_monthly_devices_on_topup(
        conn, int(user_id))

    await recalc_expires_at(conn, int(user_id))
    urow = await conn.fetchrow(
        """SELECT COALESCE(subscription_stopped, FALSE) AS stopped,
                  (balance_main + balance_bonus)::float8 AS total,
                  user_short
           FROM users WHERE user_id = $1""",
        int(user_id),
    )
    if not urow:
        return monthly_resumed
    # Есть ли что восстанавливать? Ничего не остановлено и не приостановлено
    # → выходим (частый путь, дешёвый EXISTS).
    has_paused = await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM devices "
        "WHERE user_id = $1 AND COALESCE(is_paused, FALSE) = TRUE)",
        int(user_id),
    )
    if not urow["stopped"] and not has_paused:
        return monthly_resumed

    total = float(urow["total"] or 0.0)

    # Все устройства юзера от старых к новым, с ценой и текущим is_paused.
    devs = await conn.fetch(
        """SELECT d.id, d.device_short, d.name, d.plan_id, d.expires_at,
                  p.name AS plan_name,
                  COALESCE(p.billing_period, 'day') AS billing_period,
                  COALESCE(p.price_per_day, $2::numeric)::float8 AS price
           FROM devices d
           LEFT JOIN plans p ON p.id = d.plan_id
           WHERE d.user_id = $1
             AND NOT d.term_blocked
             -- auto_renew=FALSE устройства НЕ авто-возобновляем пополнением
             -- (юзер выключил их сам; включает только тумблер set_auto_renew).
             AND COALESCE(d.auto_renew, TRUE) = TRUE
             -- БОНУС/пробные (is_bonus) биллинг/топап НЕ трогают вообще: их ведёт
             -- только почасовой sihabonus (конверсия в приёмник или отключение). После
             -- конверсии is_bonus=FALSE → устройство обычное → попадает сюда штатно.
             AND NOT COALESCE(d.is_bonus, FALSE)
             -- Ленивая активация: pending-подписку (activated_at IS NULL) топап НЕ
             -- возобновляет/не списывает — она активируется ТОЛЬКО первым /sub
             -- (иначе двойное списание: тут pro-rata + ещё раз в activate_device).
             -- Флаг OFF → все activated_at NOT NULL → без изменений.
             AND d.activated_at IS NOT NULL
           ORDER BY d.created_at ASC, d.id ASC""",
        int(user_id), config.PRICE_PER_DEVICE,
    )
    # Месячные (СВОБОДА/обход) НЕ авто-возобновляем пополнением — их ведёт
    # sihabypass (renew списывает месяц + expires_at + квота). Иначе price_per_day=0
    # → «влезают» в любой бюджет и воскресали бы бесплатно (billing.resume_billable).
    # ПРЕДОПЛАЧЕННЫЕ (пробный/промо/подарок — будущий expires_at) тоже исключаем:
    # они активны и оплачены до срока, топап НЕ должен списывать за них pro-rata
    # (баланс остаётся на месте до конца триала) — зеркало prepaid-гейта биллинга.
    from stores.billing import drop_prepaid_on_resume, resume_billable
    from datetime import UTC
    from datetime import datetime as _dt
    devs = drop_prepaid_on_resume(
        resume_billable([dict(d) for d in devs]), _dt.now(UTC))
    if not devs:
        # Устройств нет — просто снять stopped, если стоял.
        if urow["stopped"]:
            await conn.execute(
                "UPDATE users SET subscription_stopped = FALSE, "
                "subscription_stopped_at = NULL WHERE user_id = $1",
                int(user_id),
            )
            return True
        return monthly_resumed

    # Cumulative-fit: помещающиеся устройства (первые N) — включаем,
    # остальные (nofit) — гарантированно помечаем is_paused (их /sub должен
    # отдавать paused-stub, а не реальный конфиг для disable-клиента).
    # partition_devices_by_budget — единый источник правила (та же логика в
    # billing SQL), сохраняет id как строки (devices.id — VARCHAR UUID).
    from stores.billing import partition_devices_by_budget

    fit_ids, nofit_ids = partition_devices_by_budget(
        [(str(d["id"]), float(d["price"])) for d in devs], total,
    )

    if not fit_ids:
        return monthly_resumed  # подневным не хватает даже на старейшее (но месячные могли)

    # Un-pause помещающиеся + снять stopped, если хоть что-то влезло.
    # RETURNING — какие устройства ПРЯМО СЕЙЧАС перешли paused→active (для
    # pro-rata списания за остаток дня ниже).
    resumed = await conn.fetch(
        "UPDATE devices SET is_paused = FALSE, paused_at = NULL "
        "WHERE id = ANY($1::text[]) AND COALESCE(is_paused, FALSE) = TRUE "
        "RETURNING id",
        fit_ids,
    )
    resumed_ids = [str(r["id"]) for r in resumed]
    _was_stopped = bool(urow["stopped"])
    if _was_stopped:
        await conn.execute(
            "UPDATE users SET subscription_stopped = FALSE, "
            "subscription_stopped_at = NULL WHERE user_id = $1",
            int(user_id),
        )

    # Pro-rata за остаток дня для устройств, которые СЕЙЧАС стали активными.
    # При ГЛОБАЛЬНОМ стопе (subscription_stopped) активными становятся ВСЕ
    # поместившиеся в бюджет (fit) — раньше тут была поблажка (не списывали);
    # при partial-паузе — только вышедшие из is_paused (resumed_ids). Решение —
    # чистая billing.devices_to_charge_on_resume (тест=бой). Устройства с
    # auto_renew=FALSE сюда не попадают (отфильтрованы в выборке devs выше).
    # Инвариант: pro-rata ≤ полная дневная ≤ total (fit гарантирует) — не в минус.
    from stores.billing import devices_to_charge_on_resume
    charge_ids = devices_to_charge_on_resume(_was_stopped, fit_ids, resumed_ids)
    if config.PRORATE_ENABLED and charge_ids:
        from datetime import datetime as _dt
        from stores import prorate as _prorate
        _dev_by_id = {str(d["id"]): d for d in devs}
        _now = _dt.now()
        _hours = _prorate.full_hours_until_midnight(_now)
        # Детализация по каждому возобновлённому устройству (ID/имя/тариф/часы/сумма).
        _items = []
        for i in charge_ids:
            d = _dev_by_id.get(i)
            if not d:
                continue
            amt = _prorate.prorate_amount(
                float(d["price"]), _now, config.PRORATE_ROUND_STEP,
            )
            _items.append({
                "device_id": i, "device_short": d["device_short"],
                "device_name": d["name"], "plan_id": d["plan_id"],
                "plan_name": d["plan_name"], "price_per_day": float(d["price"]),
                "hours": _hours, "amount": -amt,
            })
        total_prorate = round(sum(-it["amount"] for it in _items), 2)
        if total_prorate > 0:
            cnt = len(_items)
            title = ("Возобновление подписки" if cnt == 1
                     else "Возобновление подписок")
            await charge_activation(
                conn, int(user_id), total_prorate, title,
                f"{cnt} подп. — остаток дня ({_hours} ч) после пополнения",
                items=_items,
            )

    # nofit устройства, которые ещё не помечены is_paused — помечаем сейчас
    # (DB — источник правды; /sub читает is_paused и отдаёт stub). bulkDisable в
    # панели — в фоне вместе с enable (ниже).
    newly_paused_ids: list[str] = []
    if nofit_ids:
        newly_paused = await conn.fetch(
            "UPDATE devices SET is_paused = TRUE, paused_at = NOW() "
            "WHERE id = ANY($1::text[]) AND COALESCE(is_paused, FALSE) = FALSE "
            "RETURNING id",
            nofit_ids,
        )
        newly_paused_ids = [str(r["id"]) for r in newly_paused]

    # xray-часть (enable помещающихся + bulkDisable впервые приостановленных) — В ФОН
    # (arq `provision_resume`), чтобы синхронный HTTP-фан-аут на ноды НЕ держал
    # платёжный вебхук/пополнение (критично на 100к пользователей). БД уже
    # консистентна; ноды досинхронизируются джобой, инлайн-фолбэк при недоступном Redis.
    # Клиенты в панели при паузе не удалялись (bulkDisable) — UUID/keys сохранены,
    # enable вернёт того же клиента.
    await device_service.enqueue_resume_xray(
        conn, int(user_id),
        enable_device_ids=[str(i) for i in fit_ids],
        disable_device_ids=newly_paused_ids,
    )
    return True


async def attach_tg_via_token(
    conn,
    sender_tg_id: int,
    sender_username: str | None,
    token: str,
) -> dict:
    """Привязка TG к email-аккаунту по one-time token (+ merge при конфликте).

    Возможные status:
      expired       — токен не найден или просрочен
      already_used  — к email-аккаунту уже привязан TG (не этот sender)
      self          — sender уже == email-юзер (та же запись)
      support_needed — оба аккаунта имеют баланс, merge запрещён
      ok            — привязка/merge прошёл успешно

    При ok также возвращает:
      user_id      — итоговый ЛК
      email        — email юзера (для приветствия)
      merged       — True если был merge (один из двух удалён)
      drop_user_id — user_id удалённого аккаунта или None
    """
    from core import audit_log


    async with conn.transaction():
        email_user = await conn.fetchrow(
            """SELECT user_id, email, tg_id,
                      balance_main, balance_bonus,
                      bonus_given, email_bonus_given, phone_bonus_given,
                      password_hash, email_verified_at,
                      tg_link_token_expires_at
               FROM users
               WHERE tg_link_token = $1
               FOR UPDATE""",
            token,
        )
        if not email_user:
            return {"status": "expired"}
        from datetime import datetime as _dt
        if email_user["tg_link_token_expires_at"] \
                and _dt.utcnow() > email_user["tg_link_token_expires_at"]:
            await conn.execute(
                "UPDATE users SET tg_link_token = NULL, "
                "tg_link_token_expires_at = NULL WHERE user_id = $1",
                email_user["user_id"],
            )
            return {"status": "expired"}
        if email_user["tg_id"] and email_user["tg_id"] != sender_tg_id:
            return {"status": "already_used"}
        if email_user["tg_id"] == sender_tg_id:
            await conn.execute(
                "UPDATE users SET tg_link_token = NULL, "
                "tg_link_token_expires_at = NULL WHERE user_id = $1",
                email_user["user_id"],
            )
            return {"status": "self",
                    "user_id": email_user["user_id"],
                    "email": email_user["email"]}

        sender = await conn.fetchrow(
            """SELECT user_id, balance_main, balance_bonus, email,
                      bonus_given, email_bonus_given, phone_bonus_given,
                      password_hash, email_verified_at
               FROM users WHERE tg_id = $1 FOR UPDATE""",
            sender_tg_id,
        )

        # REG-035: если у sender (TG-юзер) уже есть свой email, и token
        # ведёт к ДРУГОМУ email-аккаунту — отказ. Иначе merge перетёр бы
        # email_A на email_B, потерял password_hash / email_verified_at
        # этого аккаунта или конфликтнулся с merge-логикой.
        if (sender is not None and sender["email"]
                and email_user["email"]
                and sender["email"].lower() != email_user["email"].lower()):
            return {"status": "tg_has_other_email",
                    "sender_email": sender["email"],
                    "email": email_user["email"]}

        if sender is None:
            await conn.execute(
                """UPDATE users SET tg_id = $1,
                                    username = COALESCE(username, $2),
                                    tg_link_token = NULL,
                                    tg_link_token_expires_at = NULL,
                                    is_deleted = FALSE,
                                    is_inactive = FALSE,
                                    broadcast_failures = 0,
                                    inactive_since = NULL
                   WHERE user_id = $3""",
                sender_tg_id, sender_username, email_user["user_id"],
            )
            # REG-027: новый tg_id попадает в identity_history.
            # REG-042: НЕ наследуем received_bonus от email_user.bonus_given
            # — иначе чистый TG не сможет получить свой welcome-бонус при
            # «апгрейде» email-only до email+TG. Inheritance в remember_identity
            # сработает только если в history был TRUE именно по этому tg_id.
            await remember_identity(
                conn, int(email_user["user_id"]), "tg", int(sender_tg_id),
            )
            # REG-041: log в transactions для ЛК.
            await conn.execute(
                """INSERT INTO transactions (user_id, type, title, description)
                   VALUES ($1, 'action', $2, $3)""",
                int(email_user["user_id"]),
                "Telegram привязан",
                f"К аккаунту привязан Telegram tg_id={sender_tg_id}.",
            )
            return {"status": "ok",
                    "user_id": email_user["user_id"],
                    "email": email_user["email"],
                    "merged": False,
                    "drop_user_id": None}

        if sender["user_id"] == email_user["user_id"]:
            await conn.execute(
                "UPDATE users SET tg_link_token = NULL, "
                "tg_link_token_expires_at = NULL WHERE user_id = $1",
                email_user["user_id"],
            )
            return {"status": "self",
                    "user_id": email_user["user_id"],
                    "email": email_user["email"]}

        from decimal import Decimal as _D
        zero = _D("0")
        email_bal = (email_user["balance_main"] or zero) \
                  + (email_user["balance_bonus"] or zero)
        bot_bal = (sender["balance_main"] or zero) \
                + (sender["balance_bonus"] or zero)

        if email_bal > 0 and bot_bal > 0:
            return {"status": "support_needed"}

        # REG-015 antifraud: bonus flags переносятся на keep по OR-логике.
        # Сценарий А (юзер привязывает email с историей бонусов к новому TG):
        #   email.bonus_given=TRUE, sender.bonus_given=FALSE → keep.bonus_given=TRUE
        #   (повторный subscribe-бонус не выдастся через TG).
        # Сценарий Б (бонус уже получен на новом TG, потом привязка email):
        #   email.bonus_given=FALSE, sender.bonus_given=TRUE → keep.bonus_given=TRUE
        #   (бонус не отбираем — OR сохраняет любой TRUE).
        # email_bonus_given / phone_bonus_given — аналогично, защита от
        # повторного 5₽ email-бонуса и phone-бонуса.
        merged_bonus = bool(email_user["bonus_given"]) or bool(sender["bonus_given"])
        merged_email_bonus = (bool(email_user["email_bonus_given"])
                              or bool(sender["email_bonus_given"]))
        merged_phone_bonus = (bool(email_user["phone_bonus_given"])
                              or bool(sender["phone_bonus_given"]))

        # BUG-9 (REG-017): UNIQUE constraints на email и tg_id срабатывают
        # немедленно (Postgres не deferred). UPDATE keep SET email=drop.email
        # пока drop ещё в БД с тем же email → ошибка. Решение — сначала
        # NULL'им конфликтующее поле у drop, затем UPDATE keep, затем чистим
        # связанные таблицы и DELETE drop. Всё в той же transaction()
        # — атомарно, если упадёт на любом шаге, состояние откатится.
        # REG-022: password_hash тоже переносится drop → keep (если у keep
        # пустой). Иначе при merge bot_bal>0 keep=TG-юзер без пароля,
        # а email-юзер (drop) теряет свой password_hash → невозможно
        # войти через сайт. COALESCE — keep'овский имеет приоритет
        # если оба заданы.
        merged_password = sender["password_hash"] or email_user["password_hash"]
        # REG-024 email_verified_at: при merge keep=TG юзер получает email
        # без подтверждения — на сайте login падает с «Email не подтверждён».
        # Переносим email_verified_at вместе с email (COALESCE если keep уже
        # подтверждал свой email раньше).
        merged_email_verified_at = (
            sender["email_verified_at"] or email_user["email_verified_at"]
        )
        if bot_bal > 0:
            keep_id = sender["user_id"]
            drop_id = email_user["user_id"]
            kept_email = email_user["email"]
            merged_password = sender["password_hash"] or email_user["password_hash"]
            # Освобождаем UNIQUE(email) у drop, иначе UPDATE keep упадёт.
            await conn.execute(
                "UPDATE users SET email = NULL WHERE user_id = $1",
                drop_id,
            )
            await conn.execute(
                """UPDATE users SET email = $1,
                                    bonus_given = $3,
                                    email_bonus_given = $4,
                                    phone_bonus_given = $5,
                                    password_hash = COALESCE(password_hash, $6),
                                    email_verified_at = COALESCE(email_verified_at, $7),
                                    tg_link_token = NULL,
                                    tg_link_token_expires_at = NULL
                   WHERE user_id = $2""",
                kept_email, keep_id,
                merged_bonus, merged_email_bonus, merged_phone_bonus,
                merged_password, merged_email_verified_at,
            )
        else:
            keep_id = email_user["user_id"]
            drop_id = sender["user_id"]
            merged_password = email_user["password_hash"] or sender["password_hash"]
            # Освобождаем UNIQUE(tg_id) у drop, иначе UPDATE keep упадёт.
            await conn.execute(
                "UPDATE users SET tg_id = NULL WHERE user_id = $1",
                drop_id,
            )
            await conn.execute(
                """UPDATE users SET tg_id = $1,
                                    username = COALESCE(username, $2),
                                    bonus_given = $4,
                                    email_bonus_given = $5,
                                    phone_bonus_given = $6,
                                    password_hash = COALESCE(password_hash, $7),
                                    email_verified_at = COALESCE(email_verified_at, $8),
                                    tg_link_token = NULL,
                                    tg_link_token_expires_at = NULL,
                                    is_deleted = FALSE,
                                    is_inactive = FALSE,
                                    broadcast_failures = 0,
                                    inactive_since = NULL
                   WHERE user_id = $3""",
                sender_tg_id, sender_username, keep_id,
                merged_bonus, merged_email_bonus, merged_phone_bonus,
                merged_password, merged_email_verified_at,
            )
        # REG-024 identity_history: переносим записи drop→keep + добавляем
        # текущие связки (email/tg) если ещё не были записаны.
        await conn.execute(
            "UPDATE identity_history SET user_id = $1 WHERE user_id = $2",
            keep_id, drop_id,
        )
        await remember_identity(conn, keep_id, "tg", sender_tg_id)
        if email_user["email"]:
            await remember_identity(conn, keep_id, "email", email_user["email"])

        # REG-039: фиксируем флаг «у drop были ресурсы» ДО удаления/переноса.
        # Если есть хоть одно устройство/транзакция/платёж — реально было что
        # «объединять», и в UX покажем «Аккаунты объединены». Иначе drop был
        # пустой /start-болванкой → простое «привязан» без лишнего текста.
        _drop_had_resources = bool(await conn.fetchval(
            """SELECT 1 WHERE EXISTS (SELECT 1 FROM devices WHERE user_id = $1)
                          OR EXISTS (SELECT 1 FROM transactions WHERE user_id = $1)
                          OR EXISTS (SELECT 1 FROM payments WHERE user_id = $1)""",
            drop_id,
        ))

        try:
            await stop_subscription_xray_remove(conn, [drop_id])
        except Exception as e:
            import logging
            logging.getLogger("users_store").warning(
                "xray-remove on merge failed (drop=%s): %s", drop_id, e,
            )

        # REG-017 ACID merge — переносим историю drop → keep, удаляем drop'овские
        # ресурсы. Всё внутри уже-открытой conn.transaction() (выше). Порядок:
        #   1. UPDATE transactions / payments → keep  (история переезжает к
        #      основному аккаунту, чтобы юзер видел весь свой past).
        #   2. DELETE devices, device_traffic_snapshots, device_ip_log, notification_log
        #      от drop (эти данные привязаны к старому VPN-аккаунту, не нужны).
        #   3. INSERT tariff_access drop → keep ON CONFLICT DO NOTHING
        #      (если у keep уже есть доступ к плану — не дублируем).
        #   4. DELETE FROM users WHERE user_id = drop — CASCADE подчистит остальное.
        # Если любой шаг упадёт, transaction откатится — атомарность гарантирована.
        await conn.execute(
            "UPDATE transactions SET user_id = $1 WHERE user_id = $2",
            keep_id, drop_id,
        )
        await conn.execute(
            "UPDATE payments SET user_id = $1 WHERE user_id = $2",
            keep_id, drop_id,
        )
        await conn.execute("DELETE FROM devices WHERE user_id = $1", drop_id)
        # notification_log имеет UNIQUE(user_id, kind, ref_key) — UPDATE мог бы
        # упасть на конфликте с keep'овскими записями; история уведомлений
        # drop'а не критична → DELETE.
        await conn.execute(
            "DELETE FROM notification_log WHERE user_id = $1", drop_id,
        )
        # tariff_access: переносим уникальные (план, юзер); если уже есть у keep — пропуск.
        try:
            await conn.execute(
                """INSERT INTO tariff_access (user_id, plan_id)
                   SELECT $1, plan_id FROM tariff_access WHERE user_id = $2
                   ON CONFLICT DO NOTHING""",
                keep_id, drop_id,
            )
            await conn.execute(
                "DELETE FROM tariff_access WHERE user_id = $1", drop_id,
            )
        except Exception as e:
            import logging
            logging.getLogger("users_store").warning(
                "tariff_access merge failed (drop=%s → keep=%s): %s",
                drop_id, keep_id, e,
            )
        await conn.execute("DELETE FROM users WHERE user_id = $1", drop_id)

        await audit_log.log_action(
            conn, f"user:{sender_tg_id}", "user.merge.attach",
            target=f"user_id={keep_id}",
            details={"keep": keep_id, "drop": drop_id,
                     "email_bal": float(email_bal), "bot_bal": float(bot_bal)},
        )

        # REG-041: log в transactions для ЛК.
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', $2, $3)""",
            int(keep_id),
            "Telegram привязан" + (" + объединение" if _drop_had_resources else ""),
            f"К аккаунту привязан Telegram tg_id={sender_tg_id}."
            + (f" Объединён с аккаунтом #{drop_id} (баланс/подписки перенесены)."
               if _drop_had_resources else ""),
        )

        keep_email = await conn.fetchval(
            "SELECT email FROM users WHERE user_id = $1", keep_id,
        )
        # REG-039: «Аккаунты объединены» в UX означает что у drop'а было что
        # перенести (баланс/устройства/история). Если drop был полностью
        # пустой (типичный сценарий: /start создал пустую users-запись, юзер
        # сразу делает /attach — drop = sender пустой) — это просто привязка,
        # а не объединение. Возвращаем merged=False для корректного текста
        # в _send_attach_result. Балансы проверены выше; здесь — devices/
        # transactions/payments через EXISTS (короткий запрос).
        # ВАЖНО: запрос ПОСЛЕ переноса transactions/payments → keep, поэтому
        # делаем по статусу drop_had_balance + devices (devices мы DELETE'нули,
        # но запрос идёт ПОСЛЕ delete — поэтому используем фактический флаг).
        # В чистом виде используем заранее посчитанные балансы.
        drop_had_balance = (bot_bal > 0) if drop_id == sender["user_id"] else (email_bal > 0)
        return {"status": "ok",
                "user_id": keep_id,
                "email": keep_email,
                "merged": bool(drop_had_balance or _drop_had_resources),
                "drop_user_id": drop_id}


async def stop_subscription_xray_disable(conn, user_ids: list[int]) -> int:
    """П.11: авто-suspend клиентов панели при остановке подписки. Раньше
    (Sprint 4) мы enqueue'ли remove — клиент удалялся вместе с UUID/keys, и
    на resume приходилось re-provision'ить с полной регенерацией секретов
    (юзер получал новую подписку, старая переставала работать). Теперь
    делаем bulkDisable — клиент остаётся в БД панели с enable=false, только
    не маршрутит трафик. На resume — bulkEnable вернёт того же клиента с
    прежним UUID/keys, юзеру не нужно ничего перекачивать.

    Возвращает число обработанных (email × server) пар. retry-mesh покроет
    per-server ошибки через op_type='disable' fallback.

    Также инвалидирует sub_cache — следующий /sub сразу отдаст stub."""
    if not user_ids:
        return 0
    # is_paused=FALSE фильтр: уже приостановленные устройства (partial
    # billing) и так disable в панели. Не включаем их ни в bulkDisable, ни
    # в audit — иначе rollback полного стопа ошибочно «воскресил» бы
    # устройство, которое было легитимно приостановлено ещё раньше.
    rows = await conn.fetch(
        """SELECT u.user_short, d.device_short, d.id AS device_id
           FROM devices d
           JOIN users u ON u.user_id = d.user_id
           WHERE d.user_id = ANY($1::bigint[])
             AND u.user_short IS NOT NULL
             AND d.device_short IS NOT NULL
             AND COALESCE(d.is_paused, FALSE) = FALSE""",
        user_ids,
    )
    if not rows:
        return 0
    from stores import server_store

    from stores import sub_cache

    from panel import xray_api

    from panel import xray_retry

    servers = await server_store.get_active_servers()
    if not servers:
        return 0
    emails = [email_for_device(r["user_short"], r["device_short"]) for r in rows]
    # Audit-запись ДО bulk_toggle — единственный источник правды для
    # rollback_billing.py. Формат: одна строка на юзера,
    # details.emails = массив отключаемых email, details.servers = список
    # active server_id на момент операции. Пишем ДО HTTP-вызова, чтобы
    # даже при частичном фейле панели откат смог enable ровно то, что
    # мы пытались отключить (retry-mesh дотянет остальное, но rollback
    # должен видеть intent). Одна audit-запись per user_id → селективный
    # rollback возможен даже по одному uid.
    server_ids = [int(s["id"]) for s in servers]
    # INSERT ... SELECT — одним запросом на стороне БД, без Python-roundtrip
    # для JSONB (asyncpg без codec-регистрации dict в jsonb не умеет).
    # array_agg с ORDER BY d.id — стабильный порядок email в details.emails.
    await conn.execute(
        """INSERT INTO audit_log (who, action, target, details)
           SELECT 'billing', 'billing_xray_disable', d.user_id::text,
                  jsonb_build_object(
                    'emails',  array_agg(u.user_short || '_' || d.device_short ORDER BY d.id),
                    'servers', $2::int[]
                  )
             FROM devices d
             JOIN users u ON u.user_id = d.user_id
            WHERE d.user_id = ANY($1::bigint[])
              AND u.user_short IS NOT NULL
              AND d.device_short IS NOT NULL
              AND COALESCE(d.is_paused, FALSE) = FALSE
            GROUP BY d.user_id""",
        user_ids, server_ids,
    )
    # Bulk primary path — параллельно по серверам одним запросом на N email.
    _accepted, failed_ids = await xray_api.bulk_toggle_on_all_servers(
        emails, enable=False,
    )
    # Fallback: на каком-то сервере bulk не прошёл → per-email retry.
    for sid in failed_ids:
        for e in emails:
            await xray_retry.enqueue_op(
                conn, "disable", sid, e,
                error="stop: bulkDisable failed, retry per-email",
            )
    # Инвалидируем sub_cache для всех device_id — следующий /sub отдаст stub.
    for r in rows:
        try:
            await sub_cache.invalidate_device(str(r["device_id"]))
        except Exception:
            pass
    return len(rows) * len(servers)


# Backwards-compat alias: старое имя может встречаться в billing.py и других
# call-sites, шаг миграции без breaking-change для внешних вызовов.
stop_subscription_xray_remove = stop_subscription_xray_disable


async def pause_devices_xray_disable(conn, device_ids: list[str]) -> int:
    """Partial billing: приостановка КОНКРЕТНЫХ устройств (не всего ЛК).
    Отличие от stop_subscription_xray_disable: там key — user_id (все
    устройства юзера), тут — device_id (только «лишние» новейшие, которым
    не хватило баланса). Устройство помечено is_paused=TRUE в billing.py
    ДО вызова этого helper'а; здесь только bulkDisable в панели +
    audit-запись + инвалидация sub_cache.

    Audit: action='billing_xray_pause', target=user_id, details.emails
    (приостановленные), details.servers, details.device_ids. rollback
    читает и billing_xray_disable, и billing_xray_pause (см.
    rollback_billing.py) — оба означают «этот запуск отключил клиента».

    Возвращает число (email × server) пар."""
    if not device_ids:
        return 0
    rows = await conn.fetch(
        """SELECT u.user_short, d.device_short, d.id AS device_id, d.user_id
           FROM devices d
           JOIN users u ON u.user_id = d.user_id
           WHERE d.id = ANY($1::text[])
             AND u.user_short IS NOT NULL
             AND d.device_short IS NOT NULL""",
        device_ids,
    )
    if not rows:
        return 0
    from stores import server_store

    from stores import sub_cache

    from panel import xray_api

    from panel import xray_retry

    servers = await server_store.get_active_servers()
    if not servers:
        return 0
    server_ids = [int(s["id"]) for s in servers]
    emails = [email_for_device(r["user_short"], r["device_short"]) for r in rows]
    # Audit ДО HTTP — как в stop_...: одна запись на юзера, INSERT ... SELECT
    # на стороне БД (без Python-JSONB-codec). Дополнительно device_ids —
    # чтобы при разборе было видно какие именно устройства приостановлены.
    await conn.execute(
        """INSERT INTO audit_log (who, action, target, details)
           SELECT 'billing', 'billing_xray_pause', d.user_id::text,
                  jsonb_build_object(
                    'emails',     array_agg(u.user_short || '_' || d.device_short ORDER BY d.id),
                    'servers',    $2::int[],
                    'device_ids', array_agg(d.id ORDER BY d.id)
                  )
             FROM devices d
             JOIN users u ON u.user_id = d.user_id
            WHERE d.id = ANY($1::text[])
              AND u.user_short IS NOT NULL
              AND d.device_short IS NOT NULL
            GROUP BY d.user_id""",
        device_ids, server_ids,
    )
    _accepted, failed_ids = await xray_api.bulk_toggle_on_all_servers(
        emails, enable=False,
    )
    for sid in failed_ids:
        for e in emails:
            await xray_retry.enqueue_op(
                conn, "disable", sid, e,
                error="pause: bulkDisable failed, retry per-email",
            )
    for r in rows:
        try:
            await sub_cache.invalidate_device(str(r["device_id"]))
        except Exception:
            pass
    return len(rows) * len(servers)


def split_charge(to_charge: float, main: float, bonus: float) -> tuple[float, float]:
    """Разложение списания: сначала ОСНОВНОЙ баланс, потом бонусный (эпик A.1).
    Возвращает (из_main, из_bonus) — фактически покрытое (если средств не хватает,
    сумма < to_charge). Чистая (тест=бой); подневный биллинг (billing.py) повторяет
    ту же формулу в SQL (LEAST(bm, cost) / GREATEST(cost-bm, 0))."""
    to_charge = round(float(to_charge), 2)
    from_main = min(float(main), to_charge)
    remaining = round(to_charge - from_main, 2)
    from_bonus = min(float(bonus), remaining) if remaining > 0 else 0.0
    return from_main, from_bonus


async def charge_balance(conn, user_id: int, amount: float) -> tuple[float, float]:
    """Списать `amount` рублей, расходуя сначала основной баланс, потом бонусный.
    Возвращает (списано_с_main, списано_с_bonus). Если средств не хватает —
    обнуляет оба и возвращает фактически списанные суммы (без записи в transactions —
    это делает вызывающий код, чтобы корректно записать причину)."""
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT balance_main::float8 AS m, balance_bonus::float8 AS b "
            "FROM users WHERE user_id = $1 FOR UPDATE",
            int(user_id),
        )
        if not row:
            return 0.0, 0.0
        main, bonus = float(row["m"]), float(row["b"])
        from_main, from_bonus = split_charge(amount, main, bonus)
        new_main = round(main - from_main, 2)
        new_bonus = round(bonus - from_bonus, 2)
        await conn.execute(
            "UPDATE users SET balance_main = $1, balance_bonus = $2 WHERE user_id = $3",
            Decimal(str(new_main)), Decimal(str(new_bonus)), int(user_id),
        )
    return from_main, from_bonus


async def get_user_card(conn, user_id) -> dict | None:
    """Краткая карточка пользователя для модалки изменения баланса."""
    r = await conn.fetchrow(
        """SELECT u.user_id, u.username, u.phone,
                  u.balance_main::float8 AS balance_main,
                  u.balance_bonus::float8 AS balance_bonus,
                  (u.balance_main + u.balance_bonus)::float8 AS balance,
                  (SELECT COUNT(*) FROM devices WHERE user_id = u.user_id) AS device_count
           FROM users u WHERE u.user_id = $1""",
        int(user_id),
    )
    return dict(r) if r else None


async def export_users(conn, *, search: str = "", status: str = "all",
                       sort: str = "topup_total", order: str = "desc",
                       limit: int = 100000) -> list[dict]:
    """Все пользователи под фильтрами (без пагинации) — для CSV."""
    sort_sql = _resolve_sort(sort, order)
    base, params = _build_filtered(search, status)
    rows = await conn.fetch(
        f"{base} ORDER BY {sort_sql} LIMIT ${len(params) + 1}",
        *params, int(limit),
    )
    return [dict(r) for r in rows]


async def delete_device(conn, user_id, device_id) -> dict | None:
    """Удаляет устройство из БД. VPN-панели чистятся в admin_panel перед вызовом.
    Возвращает строку устройства, если оно найдено и удалено."""
    row = await conn.fetchrow(
        "SELECT id, short_id, device_short, name, os FROM devices "
        "WHERE id = $1 AND user_id = $2",
        str(device_id), int(user_id),
    )
    if not row:
        return None
    _dshort = row["device_short"] or row["short_id"]
    async with conn.transaction():
        await conn.execute(
            "DELETE FROM devices WHERE id = $1 AND user_id = $2",
            str(device_id), int(user_id),
        )
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', $2, $3)""",
            int(user_id), f"Устройство удалено (админ) {_dshort}",
            f"ID {_dshort} {row['name'] or ''} ({row['os'] or ''})".strip(),
        )
    return dict(row)


async def soft_delete_user(conn, user_id) -> list[str]:
    """Помечает пользователя удалённым (is_deleted=TRUE) и удаляет его устройства из БД.
    bonus_given / phone_bonus_given сохраняются — при возврате клиент бонус не получит.
    REG-013: password_hash тоже обнуляем — иначе после reactivation через бота юзер
    остаётся с email + старым паролем (который скорее всего забыл), а заново
    зарегистрироваться на тот же email не получится. ЛК после reactivation
    покажет форму «Установить пароль» (без поля «старый»), см. api_auth_change_password.
    Возвращает список device_id, которые нужно убрать с VPN-панелей (вызвать снаружи)."""
    device_ids = [
        r["id"] for r in await conn.fetch(
            "SELECT id FROM devices WHERE user_id = $1", int(user_id),
        )
    ]
    async with conn.transaction():
        await conn.execute("DELETE FROM devices WHERE user_id = $1", int(user_id))
        # Анонимизируем PII, bonus_given/phone_bonus_given оставляем как есть
        await conn.execute(
            """UPDATE users
                  SET is_deleted = TRUE,
                      phone = NULL,
                      magic_token = NULL,
                      password_hash = NULL,
                      balance_main = 0,
                      balance_bonus = 0,
                      is_inactive = FALSE,
                      inactive_since = NULL
                WHERE user_id = $1""",
            int(user_id),
        )
        await conn.execute(
            """INSERT INTO transactions (user_id, type, title, description)
               VALUES ($1, 'action', 'Аккаунт удалён (админ)',
                       'soft-delete: TG ID сохранён, бонусы повторно не выдаются')""",
            int(user_id),
        )
    return device_ids


async def hard_delete_user(conn, user_id) -> list[str]:
    """Полное удаление: после вызова /start от того же TG — юзер регистрируется
    как новый, с нуля. Используется для тестов / GDPR-запросов.

    Удаляются: devices, transactions, payments, device_ip_log, traffic_snapshots,
    referral-связи (UPDATE other.invited_by → NULL). users — DELETE целиком.
    Возвращает device_id для удаления с VPN-панелей (вызвать снаружи).

    Каждый DELETE в savepoint — если таблица отсутствует (старые деплои)
    или другая ошибка — изолируется, не валит внешнюю транзакцию.
    """
    uid = int(user_id)
    device_ids = [
        r["id"] for r in await conn.fetch(
            "SELECT id FROM devices WHERE user_id = $1", uid,
        )
    ]
    async with conn.transaction():
        # Разорвать ref-связи: его рефералы теряют инвайтера (но сами остаются).
        async with conn.transaction():
            await conn.execute(
                "UPDATE users SET invited_by = NULL WHERE invited_by = $1", uid,
            )
        # Подчищаем dependent-таблицы. Большинство ON DELETE CASCADE, но дублируем
        # явно — на случай если миграция не выставила CASCADE на старых деплоях.
        # Каждая в своём savepoint чтобы missing-table не валила транзакцию.
        for table in ("device_traffic_snapshots", "device_ip_log",
                      "transactions", "payments", "devices"):
            try:
                async with conn.transaction():
                    await conn.execute(
                        f"DELETE FROM {table} WHERE user_id = $1", uid,
                    )
            except Exception:
                # Таблица не существует — skip, продолжаем дальше
                pass
        await conn.execute("DELETE FROM users WHERE user_id = $1", uid)
    return device_ids


async def mark_inactive(conn, user_id: int) -> None:
    """Помечает пользователя как недоступного для рассылки (бот заблокирован/аккаунт удалён)."""
    await conn.execute(
        """UPDATE users
              SET is_inactive = TRUE,
                  inactive_since = COALESCE(inactive_since, NOW()),
                  broadcast_failures = broadcast_failures + 1
            WHERE user_id = $1""",
        int(user_id),
    )


async def bump_broadcast_failure(conn, user_id: int, threshold: int = 3) -> bool:
    """Инкрементит счётчик неудач рассылки. Возвращает True, если после инкремента
    пользователь стал неактивным (порог достигнут)."""
    new_count = await conn.fetchval(
        """UPDATE users
              SET broadcast_failures = broadcast_failures + 1
            WHERE user_id = $1
        RETURNING broadcast_failures""",
        int(user_id),
    )
    if new_count is not None and new_count >= threshold:
        await conn.execute(
            """UPDATE users SET is_inactive = TRUE,
                                inactive_since = COALESCE(inactive_since, NOW())
                WHERE user_id = $1 AND is_inactive = FALSE""",
            int(user_id),
        )
        return True
    return False


async def reset_inactive(conn, user_id: int) -> None:
    """Сбрасывает флаг неактивности (если пользователь вернулся и пишет боту)."""
    await conn.execute(
        """UPDATE users SET is_inactive = FALSE,
                            inactive_since = NULL,
                            broadcast_failures = 0
            WHERE user_id = $1""",
        int(user_id),
    )


# ─── Аналитика: исключение test/family аккаунтов из статистики (эпик A.2) ───
# Тест/семейные аккаунты (excluded_from_analytics=TRUE) не должны искажать
# unit-экономику дашборда. Два хелпера-фрагмента (чистые, тест=бой): один для
# запросов с JOIN users (по алиасу), другой — без (подзапрос по user_id).
def analytics_exclude_sql(alias: str = "u") -> str:
    """WHERE-условие «аккаунт НЕ исключён из статистики» для запроса с таблицей
    users под псевдонимом `alias` ('' — без псевдонима). COALESCE — на случай
    NULL у легаси-строк."""
    col = f"{alias}.excluded_from_analytics" if alias else "excluded_from_analytics"
    return f"COALESCE({col}, FALSE) = FALSE"


def analytics_exclude_subquery(col: str = "user_id") -> str:
    """Для запросов БЕЗ JOIN users (payments/transactions/snapshots): по столбцу `col`
    (напр. 'user_id' или 'p.user_id') отсекаем исключённых через НЕ-коррелированный
    подзапрос. NOT IN тут безопасен: подзапрос отдаёт `user_id` (PK, без NULL), а `col`
    в этих таблицах не NULL.

    ⚠️ Коррелированный `NOT EXISTS (... _ax.user_id = user_id ...)` тут НЕЛЬЗЯ с голым
    `user_id`: внутри подзапроса `FROM users _ax` голый `user_id` связывается с `_ax`, а
    НЕ с внешней таблицей → условие вырождается в `_ax.user_id = _ax.user_id` (всегда
    TRUE) → `NOT EXISTS(любой excluded)` = FALSE → режет ВСЕ строки при любом помеченном
    аккаунте (боевой баг сен-2026: доход/активные/трафик обнулялись)."""
    return (f"{col} NOT IN "
            "(SELECT user_id FROM users WHERE excluded_from_analytics = TRUE)")


async def get_user_detail(conn, user_id) -> dict | None:
    """Полная карточка: данные + устройства + история транзакций.

    Все `TO_CHAR(*)_at` идут через двойную конверсию
    `AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow'`: колонки объявлены как
    TIMESTAMP (naive), в БД хранится UTC. Без конверсии админ видел бы 21:00
    вместо 00:00 МСК (сдвиг −3 часа). Первое AT TIME ZONE привязывает naive к
    UTC, второе конвертирует в московское naive."""
    user = await conn.fetchrow(
        """SELECT user_id, username, phone, email, google_email, login, tg_id, user_short,
                  balance_main::float8 AS balance_main,
                  balance_bonus::float8 AS balance_bonus,
                  (balance_main + balance_bonus)::float8 AS balance,
                  magic_token,
                  is_inactive, broadcast_failures,
                  COALESCE(is_partner, FALSE) AS is_partner,
                  COALESCE(is_chargeback_banned, FALSE) AS is_chargeback_banned,
                  COALESCE(is_frozen, FALSE) AS is_frozen,
                  COALESCE(excluded_from_analytics, FALSE) AS excluded_from_analytics,
                  TO_CHAR(
                      chargeback_banned_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YYYY HH24:MI'
                  ) AS chargeback_banned_at,
                  TO_CHAR(
                      frozen_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YYYY HH24:MI'
                  ) AS frozen_at,
                  TO_CHAR(
                      inactive_since AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YYYY HH24:MI'
                  ) AS inactive_since,
                  TO_CHAR(
                      created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YYYY'
                  ) AS created
           FROM users WHERE user_id = $1 AND is_deleted = FALSE""",
        int(user_id),
    )
    if not user:
        return None

    devices = await conn.fetch(
        """SELECT id, short_id, device_short, name, os,
                  plan_id, assigned_server_ids,
                  COALESCE(is_paused, FALSE) AS is_paused,
                  COALESCE(auto_renew, TRUE) AS auto_renew,
                  TO_CHAR(
                      created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YY'
                  ) AS created,
                  TO_CHAR(
                      last_rebalanced_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YY HH24:MI'
                  ) AS last_rebalanced,
                  -- Панельное «Был в сети» (traffic_collector пишет из
                  -- /panel/api/clients/lastOnline). NULL = ещё не заполнено /
                  -- ни разу не онлайн.
                  TO_CHAR(
                      last_online_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YY HH24:MI'
                  ) AS last_online
             FROM devices
            WHERE user_id = $1
            ORDER BY created_at DESC""",
        int(user_id),
    )

    # LIMIT 100 в первичной загрузке модалки; догрузка — через
    # /admin/api/user/{uid}/history?offset= (infinite scroll в JS).
    # REGEXP_REPLACE обрезает 4-символьный short_id устройства в конце title'а
    # («Добавлено устройство B3DA», «Устройство удалено (админ) 2FBF») — ID
    # уже дублируется в description мелким текстом, в карточке админа они
    # шли двумя одинаковыми строками. Не трогает «Списание за день»,
    # «Аккаунт восстановлен» и т.п. — там нет висячего 4-символьного ID.
    history = await conn.fetch(
        """SELECT REGEXP_REPLACE(title, ' [A-Z0-9]{4}$', '') AS title,
                  type, description AS descr, amount,
                  TO_CHAR(
                      created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YY HH24:MI'
                  ) AS ts
           FROM transactions WHERE user_id = $1
           ORDER BY created_at DESC LIMIT 100""",
        int(user_id),
    )
    history_total = int(await conn.fetchval(
        "SELECT COUNT(*) FROM transactions WHERE user_id = $1",
        int(user_id),
    ) or 0)

    base_url = config.CABINET_BASE_URL
    # Ссылка подписки — РЕАЛЬНАЯ (та же, что получает клиент): новый путь/хост при
    # SUB_HOST_CDN_ENABLED (edge-домен round-robin либо мастер), иначе легаси /sub.
    # Через боевой билдер device_service._sub_url (НЕ хардкодим /sub — иначе админка
    # показывала бы старый домен/путь, хотя клиент уже на новом). Лазим локально:
    # device_service импортирует users_store (цикл на уровне модуля).
    import logging as _logging

    from stores import device_service as _dsvc
    dev_list = []
    for d in devices:
        dd = dict(d)
        try:
            dd["sub_url"] = await _dsvc._sub_url(dd["id"], conn)
        except Exception as e:  # fail-soft: не роняем карточку юзера из-за резолва ссылки
            _logging.getLogger("users_store").warning(
                "admin sub_url resolve dev=%s: %s", dd["id"], e)
            dd["sub_url"] = f"{base_url}/sub/{dd['id']}"
        dev_list.append(dd)

    u = dict(user)
    u["cabinet_url"] = f"{base_url}/cabinet/{u['magic_token']}" if u.get("magic_token") else None
    u.pop("magic_token", None)
    transparency = await get_user_transparency(conn, int(user_id),
                                               is_partner=bool(u.get("is_partner")))
    return {"user": u, "devices": dev_list,
            "history": [dict(h) for h in history],
            "history_total": history_total,
            "transparency": transparency}


async def get_user_transparency(conn, user_id: int, *,
                                is_partner: bool = False) -> dict:
    """Полная прозрачность для АДМИН-панели (не для юзера!): реф-привязка,
    список рефералов, партнёрский баланс и промокоды. Имена/email — РЕАЛЬНЫЕ
    (админ видит всё; маскировка `get_referral_display_name`/`mask_identity`
    только для клиентского UI). Отдельная от get_user_detail функция — тест =
    боевой путь (структура ответа проверяется в tests).

    Возвращает:
      inviter — {user_id, user_short, name, email} | None (чей юзер реферал);
      referrals — [{user_id, user_short, name, email, created, topped_up}] (кого пригласил);
      partner — {is_partner, pending_rub, available_usdt, earned_usdt, referrals,
                 codes: [{code, kind, bonus_amount, current_uses, max_uses, active}]} | None.
    """
    from stores import partner_store

    inv = await conn.fetchrow(
        """SELECT iv.user_id, iv.user_short, iv.full_name, iv.email
             FROM users u
             JOIN users iv ON iv.user_id = u.invited_by
            WHERE u.user_id = $1""",
        int(user_id),
    )
    inviter = None
    if inv:
        inviter = {
            "user_id": int(inv["user_id"]),
            "user_short": inv["user_short"],
            "name": (inv["full_name"] or "").lstrip("@").strip() or None,
            "email": inv["email"] or None,
        }

    ref_rows = await conn.fetch(
        """SELECT r.user_id, r.user_short, r.full_name, r.email,
                  TO_CHAR(r.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                          'DD.MM.YY') AS created,
                  EXISTS(SELECT 1 FROM payments p
                          WHERE p.user_id = r.user_id AND p.status = 'confirmed') AS topped_up
             FROM users r
            WHERE r.invited_by = $1 AND r.is_deleted = FALSE
            ORDER BY r.created_at DESC LIMIT 500""",
        int(user_id),
    )
    referrals = [{
        "user_id": int(r["user_id"]),
        "user_short": r["user_short"],
        "name": (r["full_name"] or "").lstrip("@").strip() or None,
        "email": r["email"] or None,
        "created": r["created"],
        "topped_up": bool(r["topped_up"]),
    } for r in ref_rows]

    partner = None
    if is_partner:
        summary = await partner_store.partner_summary(conn, int(user_id))
        debt_rub = float(await conn.fetchval(
            "SELECT COALESCE(partner_debt_rub, 0)::float8 FROM users WHERE user_id = $1",
            int(user_id)) or 0.0)
        code_rows = await conn.fetch(
            """SELECT code, kind, bonus_amount::float8 AS bonus_amount,
                      current_uses, max_uses,
                      (expires_at IS NULL OR expires_at > NOW()) AS active
                 FROM promo_codes
                WHERE owner_user_id = $1
                ORDER BY created_at DESC""",
            int(user_id),
        )
        partner = {
            "is_partner": True,
            "pending_rub": summary.get("pending_rub", 0.0),
            "available_usdt": summary.get("available_usdt", 0.0),
            "earned_usdt": summary.get("earned_usdt", 0.0),
            "referrals": summary.get("referrals", 0),
            "debt_rub": round(debt_rub, 2),
            "codes": [{
                "code": c["code"],
                "kind": c["kind"],
                "bonus_amount": c["bonus_amount"],
                "current_uses": int(c["current_uses"] or 0),
                "max_uses": c["max_uses"],
                "active": bool(c["active"]),
            } for c in code_rows],
        }

    return {"inviter": inviter, "referrals": referrals, "partner": partner}


async def get_user_history_page(conn, user_id, *, offset: int = 0,
                                limit: int = 100) -> list[dict]:
    """Пагинированная догрузка истории транзакций юзера (для админ-модалки).

    Такая же обрезка ID из title и та же двойная TZ-конверсия, что в
    `get_user_detail`. Клиент дёргает при infinite scroll в `detail-body`.
    Соответствие индексу: `idx_transactions_user_created (user_id,
    created_at DESC)` — SEQ SCAN не будет даже за годы истории.
    """
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    rows = await conn.fetch(
        """SELECT REGEXP_REPLACE(title, ' [A-Z0-9]{4}$', '') AS title,
                  type, description AS descr, amount,
                  TO_CHAR(
                      created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                      'DD.MM.YY HH24:MI'
                  ) AS ts
             FROM transactions WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT $2 OFFSET $3""",
        int(user_id), limit + 1, offset,
    )
    items = [dict(r) for r in rows[:limit]]
    has_more = len(rows) > limit
    return {"items": items, "has_more": has_more}
