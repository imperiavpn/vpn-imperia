"""Управление HWID-подключениями подписки (ЛК «Подписка и приложение» + бот).

Модель замка HWID (см. `api/web.py:_hwid_gate`):
  • ПОДНЕВНЫЕ — одиночный HWID в `devices.hwid` (+ app_name/device_os/device_model/
    app_version/os_version/hwid_bound_at/hwid_last_seen).
  • МЕСЯЧНЫЕ (обход/СВОБОДА) — до N уникальных HWID в таблице `device_hwids`
    (cap = `devices.user_count`), с теми же метаданными (окт-2026).

Метаданные берутся из спец-заголовков клиента (`_hwid_fingerprint`): x-hwid,
x-client/UA (имя), x-app-version, x-device-model, x-device-os, x-ver-os — без
мусора из UA.

Здесь — ЧИСТЫЕ решения (тест=бой) + тонкие DB-операции:
  • список подключений (экран «Подписка и приложение»);
  • «Удалить» подключение → освободить слот + КУЛДАУН (blocked_until ~1ч, чтобы
    старый клиент не перехватил слот обратно, пока привязывают новый);
  • «Заблокировать» подключение → permanent (этот HWID больше НИКОГДА не привяжет
    это устройство);
  • список активных блокировок (вкладка «Блокировки») + «Разблокировать».
Блок — ПЕР-УСТРОЙСТВО (`device_hwid_blocks`), НЕ глобальный (глобальный —
`hwid_blacklist`, он про чарджбэки). Enforce блока — в `_hwid_gate` до TOFU/N-HWID.
При блокировке снимаем СНАПШОТ метаданных подключения в `device_hwid_blocks` —
вкладка «Блокировки» показывает «app / модель / OS», а не голый hwid (его юзеру
не показываем).
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, UTC

# Метаданные-колонки подключения (одинаковы в devices / device_hwids /
# device_hwid_blocks) — единый список, чтобы не разъезжались.
_META_COLS = ("app_name", "device_os", "device_model", "app_version", "os_version")

# Версия приложения из UA: первая группа вида «X.Y» / «X.Y.Z» (с точкой).
# Фолбэк, когда клиент не прислал x-app-version. Голый «179032…» (без точки) —
# НЕ версия (мусор), не матчится.
_VER_RE = re.compile(r"\d+(?:\.\d+)+")


# ─────────────────────────── ЧИСТЫЕ функции ───────────────────────────
def block_active(permanent: bool, blocked_until, now: datetime) -> bool:
    """Активен ли блок HWID сейчас: permanent → всегда; иначе — пока
    `blocked_until` в будущем (кулдаун). Нет записи (оба None/False) → False.
    Тест=бой — та же функция в `_hwid_gate`, `list_blocks` и в sweep очистки."""
    if permanent:
        return True
    if blocked_until is None:
        return False
    # Сравниваем в одном «масштабе»: если blocked_until aware, now тоже должен быть.
    try:
        return blocked_until > now
    except TypeError:
        # tz-naive vs tz-aware — нормализуем оба к UTC-aware.
        bu = blocked_until if blocked_until.tzinfo else blocked_until.replace(tzinfo=UTC)
        nw = now if now.tzinfo else now.replace(tzinfo=UTC)
        return bu > nw


def cooldown_until(now: datetime, hours: float = 1.0) -> datetime:
    """Момент окончания кулдауна «Удалить» (now + hours)."""
    return now + timedelta(hours=float(hours))


def parse_app_version(user_agent: str | None) -> str | None:
    """Версия приложения из User-Agent — первая группа `X.Y[.Z…]` (с точкой).
    Фолбэк, когда нет заголовка `x-app-version`. Нет версии → None. До 32."""
    if not user_agent:
        return None
    m = _VER_RE.search(user_agent)
    return m.group(0)[:32] if m else None


def cap_for(billing_period: str | None, user_count, plan_slots=None,
            daily_default: int = 1) -> int:
    """Сколько HWID-слотов у подписки. ЧИСТАЯ (тест=бой).

    cap = max(купленные места, минимум тарифа):
      • `user_count` — КУПЛЕННЫЕ места (тир месячной сетки; у подневной всегда 1);
      • `plan_slots` (`plans.device_slots`) — МИНИМУМ, который тариф даёт всем своим
        подпискам, не требуя оплаты тира: «за 200 ₽ — 2 устройства», ПРОМО и
        приветственный бонус на двоих (дек-2026, правило владельца). Правится в
        карточке тарифа; пусто → минимума нет;
      • `daily_default` (hot `DAILY_DEVICE_SLOTS`) — тот же минимум, но сразу для
        ВСЕХ ПОДНЕВНЫХ тарифов (`billing_period='day'`), чтобы не обходить карточки
        по одной. У месячных НЕ применяется: там число мест — платный тир.

    `plan_slots` важнее `daily_default` (частное поверх общего). Пусто/мусор везде →
    `max(1, user_count)`, т.е. прежнее поведение байт-в-байт.
    """
    try:
        uc = max(1, int(user_count or 1))
    except (TypeError, ValueError):
        uc = 1
    if billing_period == "term":
        return uc
    floor = 1
    try:
        ps = int(plan_slots or 0)
    except (TypeError, ValueError):
        ps = 0
    if ps >= 1:
        floor = ps
    elif str(billing_period or "") == "day":
        try:
            floor = max(1, int(daily_default or 1))
        except (TypeError, ValueError):
            floor = 1
    return max(uc, floor)


def cap_for_device(device: dict) -> int:
    """`cap_for` для строки устройства из БД (ждёт `billing_period`, `user_count`,
    `device_slots` = `plans.device_slots`). ЕДИНАЯ точка чтения hot-дефолта
    `DAILY_DEVICE_SLOTS` — боевые места зовут её, чтобы правило не разъехалось."""
    from core import config
    return cap_for(device.get("billing_period"), device.get("user_count"),
                   plan_slots=device.get("device_slots"),
                   daily_default=config.DAILY_DEVICE_SLOTS)


def no_hwid_block(*, block_enabled: bool, has_hwid: bool, bypass: bool) -> bool:
    """Блокировать ли /sub-запрос БЕЗ x-hwid (анти-«взломанный клиент/curl»): да,
    если блок включён И hwid нет И нет байпаса (debug-ключ / секрет-заголовок
    владельца). Чистая (тест=бой): боевой гейт в `web._get_subscription_impl` берёт
    решение отсюда. Без hwid клиент получает фейковый конфиг (см. гейт), БЕЗ намёка
    на то, что нужен именно hwid (иначе его подделают в curl)."""
    return bool(block_enabled) and not bool(has_hwid) and not bool(bypass)


def notify_on_slot(*, count: int, already_active: bool) -> bool:
    """Слать ли уведомление «в подписку добавлено новое устройство» при регистрации
    НОВОГО HWID-слота. Правило: 2-е и далее устройство (`count>=2`) — ВСЕГДА; ПЕРВОЕ
    (`count==1`) — только если подписка УЖЕ была активна до этого запроса
    (`already_active`), т.е. это повторное добавление после «Обновить ключ»/сброса
    слотов. На СВЕЖЕЙ активации первое устройство закрывает «Подписка активирована»
    (дубль не нужен), поэтому там `count==1` при `already_active=False` → не шлём.
    Чистая (тест=бой): боевой гейт в `web` берёт решение отсюда (баг окт-2026 —
    после ротации ключа+сброса слотов первое устройство не слало ничего)."""
    c = int(count)
    return c >= 2 or (c == 1 and bool(already_active))


def slot_ref_key(device_id: str, hwid: str, bound_at=None) -> str:
    """ЧИСТАЯ (тест=бой): ключ дедупа уведомления «в подписку добавлено новое
    устройство» — `<device_id>:<хеш hwid>:<момент привязки>`.

    Две причины именно такого вида (боевые баги дек-2026):
      • **момент привязки** в ключе: прежний `device_id:hwid` держал дедуп
        НАВСЕГДА, поэтому устройство, удалённое из ЛК и подключённое заново,
        молчало («уведомление не пришло», хотя в логе notify=True). Слот при
        удалении исчезает, при новой привязке время другое → ключ другой →
        уведомление приходит снова. Спама это не даёт: событие рождается ТОЛЬКО
        при регистрации нового слота, а обычные /sub того же hwid идут быстрым
        путём без события.
      • **хеш hwid** вместо самого hwid: `notification_log.ref_key` —
        VARCHAR(64), а hwid бывает длинным; переполнение роняло запись в журнал
        дедупа, и уведомление могло уйти повторно. Хеш фиксирует длину ключа.

    `bound_at` — время привязки слота (`device_hwids.first_seen` /
    `devices.hwid_bound_at`); None (не смогли прочитать) → ключ без метки, т.е.
    прежнее поведение «одно уведомление на (подписку × устройство)».
    """
    h = hashlib.blake2s((hwid or "").encode("utf-8"), digest_size=5).hexdigest()
    dev = (device_id or "")[:36]
    try:
        stamp = int(bound_at.timestamp()) if bound_at is not None else 0
    except (AttributeError, TypeError, ValueError, OSError):
        stamp = 0
    return f"{dev}:{h}:{stamp}" if stamp else f"{dev}:{h}"


def connection_summary(cap: int, used: int) -> dict:
    """Сводка слотов: {cap, used, free}. used клампится к [0, cap]."""
    used = max(0, min(int(used), int(cap)))
    return {"cap": int(cap), "used": used, "free": max(0, int(cap) - used)}


def slots_ref_key(stage: int, device_short: str) -> str:
    """ЧИСТАЯ: ключ дедупа напоминания о СВОБОДНЫХ слотах — одно на
    (подписку × часовое окно). Формат не пересекается с напоминаниями о
    неактивированной подписке (`activation.pending_ref_key` → «pending-…»)."""
    return f"slots-{int(stage)}h-{str(device_short or '').strip()}"


def free_slots_phrase(free: int) -> str:
    """ЧИСТАЯ (тест=бой): «1 свободное место» / «2 свободных места» — для текста
    напоминания (подписка на N человек, часть мест пустует)."""
    n = max(0, int(free or 0))
    word = ru_plural(n, ("свободное место", "свободных места", "свободных мест"))
    return f"{n} {word}"


def notify_free_slots(cap: int, used: int) -> bool:
    """ЧИСТАЯ (тест=бой): есть ли смысл напоминать о свободных местах.

    Только у подписки на НЕСКОЛЬКИХ (`cap>1`) и только когда ею уже
    пользуются (`used>=1`), но не все места заняты. `used==0` — это другой
    сценарий (подписку вообще не подключили, там работает напоминание об
    активации), дубль не шлём."""
    c, u = int(cap or 0), int(used or 0)
    return c > 1 and 1 <= u < c


def pick_slot_candidate(subs, need: int = 1) -> dict | None:
    """ЧИСТАЯ (тест=бой): куда подключить новое устройство ВМЕСТО отдельной
    подписки. На вход — подписки ТОГО ЖЕ тарифа:
    `{device_id, device_short, cap, used, paused}`.

    Берём ту, где свободных мест хватает на `need` и их БОЛЬШЕ всего (при
    равенстве — первую в списке: список приходит от свежих к старым, т.е.
    предпочитаем недавнюю). Приостановленную не предлагаем — её сперва надо
    оживить, это другой разговор. Нет подходящей → None.

    В отличие от `notify_free_slots` (напоминание) здесь `used==0` ВАЖЕН: это
    ровно тот случай, когда у человека уже есть неподключённая подписка и
    вторая ему не нужна."""
    best = None
    for s in (subs or []):
        if s.get("paused"):
            continue
        try:
            cap = int(s.get("cap") or 0)
            used = max(0, int(s.get("used") or 0))
        except (TypeError, ValueError):
            continue
        free = max(0, cap - used)
        if free < max(1, int(need or 1)):
            continue
        if best is None or free > best["free"]:
            best = {"device_id": s.get("device_id"),
                    "device_short": s.get("device_short"),
                    "cap": cap, "used": min(used, cap), "free": free}
    return best


def device_desc(fp: dict | None) -> str:
    """Человекочитаемое описание устройства из HWID-отпечатка (`_hwid_fingerprint`)
    для уведомлений: «HAPP · iPhone 12 · iOS 17.1 · v1.2.3». Пропускает пустые поля;
    ничего нет → «неизвестное устройство». Чистая (тест = бой)."""
    fp = fp or {}
    parts: list[str] = []
    app = (fp.get("app_name") or "").strip()
    if app:
        parts.append(app)
    model = (fp.get("device_model") or "").strip()
    if model:
        parts.append(model)
    os_bits = " ".join(x for x in (
        (fp.get("device_os") or "").strip(),
        (fp.get("os_version") or "").strip(),
    ) if x)
    if os_bits:
        parts.append(os_bits)
    ver = (fp.get("app_version") or "").strip()
    if ver:
        parts.append(f"v{ver}")
    return " · ".join(parts) or "неизвестное устройство"


def ru_plural(n: int, forms: tuple[str, str, str]) -> str:
    """Русская форма существительного для числа n. forms = (1, 2, 5). Чистая —
    переиспользуется другими сторами (напр. `activation.age_phrase`), своей
    копии не заводим."""
    n = abs(int(n)) % 100
    n1 = n % 10
    if 11 <= n <= 14:
        return forms[2]
    if n1 == 1:
        return forms[0]
    if 2 <= n1 <= 4:
        return forms[1]
    return forms[2]


def humanize_since(dt, now: datetime | None = None) -> str:
    """«Активность»: относительное время — «меньше минуты назад» / «N минут назад» /
    «N часов назад» / «N дней назад»; старше 30 дней — абсолютная дата. tz-safe.
    Чистая (тест=бой) — рендерит бот; ЛК повторяет ту же логику на JS."""
    if dt is None:
        return "—"
    now = now or datetime.now(UTC)
    try:
        secs = (now - dt).total_seconds()
    except TypeError:
        d1 = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        n1 = now if now.tzinfo else now.replace(tzinfo=UTC)
        secs = (n1 - d1).total_seconds()
    secs = max(0, secs)
    if secs < 60:
        return "меньше минуты назад"
    mins = int(secs // 60)
    if mins < 60:
        return f"{mins} {ru_plural(mins, ('минуту', 'минуты', 'минут'))} назад"
    hours = int(secs // 3600)
    if hours < 24:
        return f"{hours} {ru_plural(hours, ('час', 'часа', 'часов'))} назад"
    days = int(secs // 86400)
    if days < 30:
        return f"{days} {ru_plural(days, ('день', 'дня', 'дней'))} назад"
    return dt.strftime("%d.%m.%Y")


# ─────────────────────────── DB-операции ───────────────────────────
async def list_connections(conn, device: dict) -> dict:
    """Подключения подписки для ЛК/бота: {cap, used, free, items:[...]}. item =
    {hwid, hwid_short, app_name, device_os, device_model, app_version, os_version,
     added_at, last_seen}. Подневная — из `devices`; месячная — из `device_hwids`."""
    cap = cap_for_device(device)
    items: list[dict] = []
    if cap <= 1:
        hwid = device.get("hwid")
        if hwid:
            it = {k: device.get(k) for k in _META_COLS}
            it["hwid"] = hwid
            it["added_at"] = device.get("hwid_bound_at")
            it["last_seen"] = device.get("hwid_last_seen")
            items.append(it)
    else:
        rows = await conn.fetch(
            """SELECT hwid, app_name, device_os, device_model, app_version,
                      os_version, first_seen AS added_at, last_seen
                 FROM device_hwids WHERE device_id = $1
                ORDER BY first_seen ASC""",
            device["id"],
        )
        items = [dict(r) for r in rows]
    for it in items:
        h = it.get("hwid") or ""
        it["hwid_short"] = (h[:8] + "…" + h[-4:]) if len(h) > 14 else h
    summ = connection_summary(cap, len(items))
    summ["items"] = items
    return summ


async def used_slots_map(conn, device_ids) -> dict[str, int]:
    """Сколько слотов ЗАНЯТО у каждой подписки: {device_id: used}. ОДИН запрос на
    пачку (экран рисует список подписок — на 100к юзеров пер-устройственный
    запрос недопустим).

    Считаем и N-HWID (`device_hwids`), и легаси-одиночку (`devices.hwid`):
    у подписки на одного слот живёт в самой `devices`, поэтому берём максимум
    из двух источников (не сумму — после миграции легаси-hwid дублируется в
    `device_hwids`).
    """
    ids = [str(x) for x in (device_ids or []) if x]
    if not ids:
        return {}
    rows = await conn.fetch(
        """SELECT d.id::text AS id,
                  GREATEST(COUNT(h.hwid)::int,
                           CASE WHEN d.hwid IS NOT NULL THEN 1 ELSE 0 END) AS used
             FROM devices d
             LEFT JOIN device_hwids h ON h.device_id = d.id
            WHERE d.id = ANY($1::text[])
            GROUP BY d.id, d.hwid""",
        ids,
    )
    return {r["id"]: int(r["used"] or 0) for r in rows}


async def _fetch_slot_meta(conn, device_id: str, hwid: str) -> dict:
    """Метаданные слота (app/os/model/версии) — для снапшота в блок до удаления.
    Ищем СНАЧАЛА в `device_hwids` (N-HWID), затем в `devices` (легаси-одиночка):
    период подписки тут ни при чём — см. `_remove_slot`."""
    cols = ", ".join(_META_COLS)
    row = await conn.fetchrow(
        f"SELECT {cols} FROM device_hwids WHERE device_id = $1 AND hwid = $2",
        device_id, hwid,
    )
    if not row:
        row = await conn.fetchrow(
            f"SELECT {cols} FROM devices WHERE id = $1 AND hwid = $2",
            device_id, hwid,
        )
    return dict(row) if row else {}


async def _remove_slot(conn, device_id: str, hwid: str) -> bool:
    """Освободить слот HWID — чистим ОБА хранилища. Возвращает True, если
    что-то удалили.

    ⚠️ НЕ ветвить по `billing_period` (боевой баг дек-2026: «подключение
    удалено», а устройство осталось в списке и лишь добавилось в блокировки).
    Хранилище слота определяет CAP, а не период: у ПОДНЕВНОЙ подписки с
    cap>1 (`DAILY_DEVICE_SLOTS` / `plans.device_slots`) слоты лежат в
    `device_hwids`, хотя период `day`. Плюс при подъёме cap легаси-владелец
    переносится из `devices.hwid` в `device_hwids` (`_hwid_gate`), т.е. одна
    и та же привязка может быть в обеих таблицах. Удаление из обеих
    идемпотентно и не зависит от того, где слот оказался."""
    res = await conn.execute(
        "DELETE FROM device_hwids WHERE device_id = $1 AND hwid = $2",
        device_id, hwid,
    )
    removed = res != "DELETE 0"   # 'DELETE N'
    res = await conn.execute(
        """UPDATE devices
              SET hwid = NULL, app_name = NULL, device_os = NULL,
                  device_model = NULL, app_version = NULL, os_version = NULL,
                  hwid_bound_at = NULL, hwid_last_seen = NULL
            WHERE id = $1 AND hwid = $2""",
        device_id, hwid,
    )
    if hasattr(conn,"fetchval") and await conn.fetchval("SELECT slot_mode FROM subscriptions WHERE device_id=$1",device_id) is True:
        from stores.slots import revoke_missing
        await revoke_missing(conn,device_id)
    return removed or res != "UPDATE 0"


async def _upsert_block(conn, device_id: str, hwid: str, *,
                        blocked_until, permanent: bool, reason: str,
                        meta: dict | None = None) -> None:
    meta = meta or {}
    await conn.execute(
        """INSERT INTO device_hwid_blocks
               (device_id, hwid, blocked_until, permanent, reason, created_at,
                app_name, device_os, device_model, app_version, os_version)
           VALUES ($1, $2, $3, $4, $5, NOW(), $6, $7, $8, $9, $10)
           ON CONFLICT (device_id, hwid) DO UPDATE
               SET blocked_until = EXCLUDED.blocked_until,
                   permanent     = EXCLUDED.permanent,
                   reason        = EXCLUDED.reason,
                   created_at    = NOW(),
                   app_name      = COALESCE(EXCLUDED.app_name,     device_hwid_blocks.app_name),
                   device_os     = COALESCE(EXCLUDED.device_os,    device_hwid_blocks.device_os),
                   device_model  = COALESCE(EXCLUDED.device_model, device_hwid_blocks.device_model),
                   app_version   = COALESCE(EXCLUDED.app_version,  device_hwid_blocks.app_version),
                   os_version    = COALESCE(EXCLUDED.os_version,   device_hwid_blocks.os_version)
             WHERE device_hwid_blocks.reason IN ('manual','cooldown')
               AND (NOT device_hwid_blocks.permanent OR EXCLUDED.permanent)""",
        device_id, hwid, blocked_until, permanent, reason,
        meta.get("app_name"), meta.get("device_os"), meta.get("device_model"),
        meta.get("app_version"), meta.get("os_version"),
    )


async def delete_connection(conn, device_id: str, hwid: str, *,
                            cooldown_hours: float = 1.0) -> None:
    """«Удалить»: освободить слот + кулдаун (этот HWID не вернётся ~cooldown_hours,
    даётся время привязать другое устройство). Снапшот метаданных — в блок.
    Всё в одной транзакции."""
    async with conn.transaction():
        meta = await _fetch_slot_meta(conn, device_id, hwid)
        await _remove_slot(conn, device_id, hwid)
        await _upsert_block(
            conn, device_id, hwid,
            blocked_until=cooldown_until(datetime.now(UTC), cooldown_hours),
            permanent=False, reason="cooldown", meta=meta,
        )


async def block_connection(conn, device_id: str, hwid: str) -> None:
    """«Заблокировать»: освободить слот + permanent-блок (НИКОГДА больше не
    привяжет это устройство). Снапшот метаданных — в блок."""
    async with conn.transaction():
        meta = await _fetch_slot_meta(conn, device_id, hwid)
        await _remove_slot(conn, device_id, hwid)
        await _upsert_block(
            conn, device_id, hwid,
            blocked_until=None, permanent=True, reason="manual", meta=meta,
        )


async def unblock_connection(conn, device_id: str, hwid: str) -> bool:
    """«Разблокировать» / «Разрешить сейчас»: снять блок (permanent или кулдаун).
    Возвращает True, если запись была."""
    res = await conn.execute(
        "DELETE FROM device_hwid_blocks WHERE device_id = $1 AND hwid = $2 AND reason IN ('manual','cooldown')",
        device_id, hwid,
    )
    return res != "DELETE 0"


async def list_blocks(conn, device_id: str, now: datetime | None = None) -> list[dict]:
    """АКТИВНЫЕ блокировки устройства (вкладка «Блокировки»): permanent + ещё не
    истёкший кулдаун. item = {hwid, hwid_short, app_name, device_os, device_model,
    app_version, os_version, permanent, blocked_until, created_at, kind}. Истёкшие
    кулдауны не показываем (их уберёт следующая запись/чистка)."""
    now = now or datetime.now(UTC)
    rows = await conn.fetch(
        """SELECT hwid, app_name, device_os, device_model, app_version, os_version,
                  blocked_until, permanent, reason, created_at
             FROM device_hwid_blocks WHERE device_id = $1
            ORDER BY created_at DESC""",
        device_id,
    )
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        if not block_active(bool(d["permanent"]), d["blocked_until"], now):
            continue
        d["kind"] = "permanent" if d["permanent"] else "cooldown"
        h = d.get("hwid") or ""
        d["hwid_short"] = (h[:8] + "…" + h[-4:]) if len(h) > 14 else h
        out.append(d)
    return out


async def is_hwid_blocked(conn, device_id: str, hwid: str,
                          now: datetime | None = None) -> bool:
    """Активен ли блок (permanent/кулдаун) для (device_id, hwid). Для `_hwid_gate`."""
    row = await conn.fetchrow(
        "SELECT permanent, blocked_until FROM device_hwid_blocks "
        "WHERE device_id = $1 AND hwid = $2",
        device_id, hwid,
    )
    if not row:
        return False
    return block_active(bool(row["permanent"]), row["blocked_until"],
                        now or datetime.now(UTC))


async def resize_term_slots(conn, sid, did, cap, *, keep=None):
    """Subscription + device are locked by the period transition. Archive overflow."""
    await conn.execute("""
        INSERT INTO device_hwids(device_id,hwid,first_seen,last_seen,app_name,device_os,
                                 device_model,app_version,os_version)
        SELECT id,hwid,coalesce(hwid_bound_at,now()),hwid_last_seen,app_name,device_os,
               device_model,app_version,os_version FROM devices
        WHERE id=$1 AND hwid IS NOT NULL AND hwid<>''
        ON CONFLICT(device_id,hwid) DO NOTHING
    """,did)
    await conn.execute("""
        WITH retired AS (
          DELETE FROM device_hwids WHERE device_id=$1 AND hwid IN (
            SELECT hwid FROM device_hwids WHERE device_id=$1
            ORDER BY (encode(sha256(convert_to(hwid,'UTF8')),'hex')=ANY($4::text[])) DESC,
                     first_seen,hwid OFFSET $2
          ) RETURNING *
        )
        INSERT INTO subscription_slot_history(subscription_id,slot) SELECT $3,to_jsonb(r) FROM retired r
    """,did,cap,sid,keep or [])
    # The single-slot path uses devices.hwid. Keep one authoritative representation.
    await conn.execute("""
        UPDATE devices SET (hwid,hwid_bound_at,hwid_last_seen,app_name,device_os,
                           device_model,app_version,os_version) = (
            SELECT hwid,first_seen,last_seen,app_name,device_os,device_model,app_version,os_version
              FROM device_hwids WHERE device_id=$1 AND $2::integer=1 LIMIT 1
        ) WHERE id=$1
    """,did,cap)
    if cap == 1:
        await conn.execute("DELETE FROM device_hwids WHERE device_id=$1",did)
    from stores.slots import revoke_missing
    await revoke_missing(conn,did)
