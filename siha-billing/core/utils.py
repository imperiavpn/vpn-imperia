"""Общие утилиты (Sprint 2.B DRY-cleanup).

Маленькие функции которые раньше копировались между web.py, admin_panel.py и т.д.
"""

import contextlib
import ipaddress
import os
import secrets
import stat
import tempfile
import uuid as _uuid
from datetime import UTC as _UTC
from zoneinfo import ZoneInfo as _ZoneInfo

from fastapi import Request


# ── device_id / vless-id (анти-ТСПУ: короткий id в пути подписки) ──
_HEX = set("0123456789abcdef")


# ─────────── Время: в БД UTC, пользователю МСК ───────────
# Колонки объявлены TIMESTAMP (без зоны), а зона СЕССИИ Postgres = UTC
# (`core/db` задаёт её явно) → в БД лежит UTC. ОС мастера живёт по МСК, владелец
# и клиенты тоже — поэтому ВСЁ, что показываем человеку (админка, ЛК, бот,
# письма), конвертируем в МСК. Раньше конверсия была скопирована руками в ~16
# SQL, а ещё в ~12 про неё забыли → одни экраны показывали МСК, другие UTC
# (разница ровно 3 часа, боевая жалоба ноя-2026). Теперь — только отсюда.
DISPLAY_TZ = "Europe/Moscow"


def msk(col: str) -> str:
    """SQL-выражение: naive-UTC колонка → naive-МСК. ЧИСТАЯ (тест=бой).

    ⚠ ТОЛЬКО для колонок БЕЗ зоны (`timestamp`). Для `timestamptz` (а их в схеме
    40 из 101) это даёт промах на 3 часа В ДРУГУЮ сторону: там первый шаг
    `AT TIME ZONE 'UTC'` уже отдаёт naive-UTC, а второй трактует его как МСК.
    Замер на проде (дек-2026): `21:37+00` → `18:37` вместо верного `00:37`.
    Для timestamptz — одношаговое `col AT TIME ZONE 'Europe/Moscow'` в SQL
    (так делает stores/partner_store) либо `msk_dt()` на стороне Python.

    `col` — имя колонки/выражение ИЗ КОДА (не пользовательский ввод): кавычка
    в нём означала бы SQL-инъекцию через наш же исходник, поэтому запрещаем.
    """
    if "'" in col:
        raise ValueError(f"msk(): кавычка в имени колонки {col!r}")
    return f"({col} AT TIME ZONE 'UTC' AT TIME ZONE '{DISPLAY_TZ}')"


def msk_char(col: str, fmt: str = "DD.MM.YYYY HH24:MI") -> str:
    """SQL: колонка (UTC) → строка даты/времени в МСК. ЧИСТАЯ (тест=бой)."""
    if "'" in fmt:
        raise ValueError(f"msk_char(): кавычка в формате {fmt!r}")
    return f"TO_CHAR({msk(col)}, '{fmt}')"


def msk_dt(dt):
    """datetime ИЗ БД → naive-МСК, для показа человеку. ЧИСТАЯ (тест=бой).

    Зачем рядом с `msk()`: та — обёртка для SQL и только для колонок без зоны.
    Колонки `timestamptz` asyncpg отдаёт aware-datetime в UTC (зона сессии
    прибита в `core/db.create_pool`), и `.strftime()` по ним печатает UTC —
    ровно та же жалоба «−3 часа», но на стороне Python, где страж
    `tests/test_msk_time.py` её не видит (он ищет TO_CHAR в SQL).

    Принимает ОБА вида, поэтому ошибиться направлением нельзя: naive трактуем
    как UTC (так пишет пин сессии), aware — переводим по его же зоне.
    None → None.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    return dt.astimezone(_ZoneInfo(DISPLAY_TZ)).replace(tzinfo=None)


def gen_vless_id(short: bool = False) -> str:
    """ID клиента VLESS. В проекте он ЖЕ = `device_id` = компонент URL подписки
    `/<SUB_PATH>/<id>` И vless `id` на всех нодах (бэкенд генерит и прописывает в панели).
    `short=True` → 12 строчных hex (`secrets.token_hex(6)`): короткий id в пути, чтобы ТСПУ
    не блокировал по длинным UUID. xray принимает ЛЮБУЮ строку <30 байт как vless id и
    маппит её в UUIDv5 (нода и клиент несут ОДНУ строку → один UUID → auth совпадает —
    Xray-docs «VLESS: id может быть любой строкой <30 байт»). `short=False` → полный uuid4
    (прежнее поведение). Чистая, тест=бой."""
    return secrets.token_hex(6) if short else str(_uuid.uuid4())


def is_short_vless_id(s) -> bool:
    """True — `s` в коротком формате HEX12 (12 строчных hex). Для выявления «старых длинных»
    device_id (uuid4 = 36 символов с дефисами) при миграции. Чистая, тест=бой."""
    return isinstance(s, str) and len(s) == 12 and all(c in _HEX for c in s)


def atomic_write_text(path, content: str, *, encoding: str = "utf-8") -> None:
    """Атомарная публикация текстового файла: tmp в ТОЙ ЖЕ директории → fsync →
    `os.replace` → fsync каталога.

    Зачем: `open(path, "w")` УСЕКАЕТ файл до нуля немедленно, а содержимое
    появляется позже. В это окно параллельный читатель (другой процесс) видит
    пустой или обрезанный файл. Боевые последствия:
      • `core/routing.json` читается на КАЖДОМ cache-miss `/sub` → пустой файл
        даёт подписку со встроенным дефолтным роутингом, и она залипает в
        Redis-кэше на TTL;
      • `business_settings.json` — обнуление всех бизнес-настроек (бонусы,
        цены, лимиты) на всех процессах.

    `os.replace` атомарен только в пределах одной ФС, поэтому tmp создаётся
    рядом с целью. fsync файла — чтобы данные легли на диск ДО подмены; fsync
    каталога — чтобы сама подмена (rename) выжила при потере питания.
    Читатель всегда видит либо старую, либо новую ПОЛНУЮ версию.
    """
    path = os.fspath(path)
    directory = os.path.dirname(os.path.abspath(path)) or "."
    # Права ЦЕЛЕВОГО файла нужно сохранить вручную: `mkstemp` создаёт файл с
    # режимом 0600, а `os.replace` переносит режим ВМЕСТЕ с новым inode. Без
    # этого первая же атомарная запись молча превращала 0644-конфиг в 0600.
    # Сейчас всё работает от root и это незаметно, но после планового переезда
    # на dedicated-юзера `siha` (см. CLAUDE.md) читатели — sihaweb/sihabot/
    # sihaworker@ — потеряли бы доступ к файлу, записанному админкой.
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        mode = 0o644                   # новый файл — как обычный `open()` под umask 022
    fd, tmp = tempfile.mkstemp(
        dir=directory, prefix=os.path.basename(path) + ".", suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)            # ← режим переносим на новый inode
        os.replace(tmp, path)          # ← атомарная подмена
        tmp = None
        if os.name == "nt":
            return
        dir_fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)           # rename переживёт потерю питания
        finally:
            os.close(dir_fd)
    finally:
        # Ошибка до replace — убираем мусор, целевой файл не тронут.
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


@contextlib.contextmanager
def exclusive_file_lock(lock_path):
    """Межпроцессная эксклюзивная блокировка (`flock`) на отдельном lock-файле.

    `threading.Lock` защищает только внутри процесса, а конфиги правит админка,
    читают же их sihaweb/sihabot/sihaworker@. Отдельный lock-файл (а не сам
    целевой) — потому что `os.replace` создаёт НОВЫЙ inode, и блокировка на
    старом inode ничего бы не защищала.
    """
    lock_path = os.fspath(lock_path)
    with open(lock_path, "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            return
        import fcntl
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _valid_ip(value: str | None) -> str:
    """Нормализованный IP или "" если строка не похожа на адрес. Чистая.

    Зачем валидация: результат `real_ip()` уходит в КЛЮЧ Redis-лимитера
    (`rl:b:login_ip:<ip>`), в `audit_log` и в `device_ip_log`. Без проверки
    клиент, достающий бэкенд напрямую (мимо nginx), мог прислать в
    X-Forwarded-For произвольный мусор любой длины — это одновременно обход
    rate-limit (каждое новое значение = новый bucket) и накачка памяти Redis
    длинными ключами. Заодно отсекаются битые элементы в середине XFF-цепочки.
    """
    s = (value or "").strip()
    if not s:
        return ""
    if s.startswith("[") and "]" in s:       # [2001:db8::1]:443
        s = s[1:s.index("]")]
    elif s.count(":") == 1:                  # 1.2.3.4:5678 (порт у IPv4)
        s = s.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return ""


def pick_real_ip(xff: str | None, x_real_ip: str | None, peer: str | None,
                 trusted_hops: int = 1) -> str:
    """Чистая функция выбора реального IP клиента (тест = бой).

    ПОЧЕМУ НЕ ЛЕВЫЙ ЭЛЕМЕНТ X-Forwarded-For: заголовок, присланный самим
    клиентом, НЕ отбрасывается — наш nginx лишь дописывает $remote_addr В КОНЕЦ
    (`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for`). Значит
    левые элементы — это то, что прислал клиент (полностью подделываемо), а
    правые добавлены доверенной инфраструктурой. Раньше брался именно левый →
    любой мог подменить свой IP и обойти rate-limit логина/регистрации,
    отравить audit-лог и IP-антифрод.

    Приоритет:
      1. `X-Real-IP` — наш nginx ПЕРЕЗАТИРАЕТ его значением $remote_addr, поэтому
         при одном доверенном прокси это и есть клиент (подделать нельзя).
      2. XFF: hop, добавленный доверенной инфраструктурой — на позиции
         `-trusted_hops` от конца (при CDN перед nginx поднять trusted_hops).
      3. Прямой peer (dev/локалка без прокси).

    Пустая строка — если ничего не доступно; caller'ы это учитывают (не берут
    пустое значение как ключ rate-limit).
    """
    hops = max(1, int(trusted_hops or 1))
    parts = [x.strip() for x in (xff or "").split(",") if x.strip()]
    candidates: list[str | None] = []
    # При ОДНОМ доверенном прокси X-Real-IP == $remote_addr == сам клиент.
    # При двух и более (CDN → nginx) X-Real-IP — это уже промежуточный прокси,
    # поэтому реального клиента ищем в XFF по числу хопов.
    if hops <= 1:
        candidates.append(x_real_ip)
    if parts:
        idx = len(parts) - hops
        # Цепочка короче ожидаемой (запрос пришёл мимо части прокси) —
        # безопаснее взять самый левый известный, чем выйти за границу.
        candidates.append(parts[idx] if idx >= 0 else parts[0])
    candidates.append(x_real_ip)
    candidates.append(peer)
    # Первый КОРРЕКТНЫЙ адрес из цепочки приоритетов. Невалидное значение не
    # возвращаем наружу, а проваливаемся к следующему кандидату — в худшем
    # случае к реальному peer'у сокета, который подделать нельзя.
    for candidate in candidates:
        ip = _valid_ip(candidate)
        if ip:
            return ip
    return ""


def real_ip(request: Request) -> str:
    """Реальный IP клиента. Тонкая обёртка над `pick_real_ip` — вся логика в
    чистой функции (боевой путь = тестируемый путь).

    Число доверенных прокси — `config.REAL_IP_TRUSTED_HOPS` (дефолт 1 = nginx).
    """
    from core import config  # лениво: utils не должен тянуть config при импорте

    peer = request.client.host if request.client else ""
    return pick_real_ip(
        request.headers.get("X-Forwarded-For"),
        request.headers.get("X-Real-IP"),
        peer,
        trusted_hops=getattr(config, "REAL_IP_TRUSTED_HOPS", 1),
    )


def pluralize_ru(n: int, forms: tuple[str, str, str]) -> str:
    """forms = (одна, две, пять); n должен быть целым неотрицательным."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return forms[1]
    return forms[2]


def format_subscription_left(days: int, approx: bool = False) -> str:
    """Остаток подписки: до 45 дней — в днях; до года — в месяцах с шагом 0.5;
    до 100 лет — в годах; дальше — в веках. Дробные склоняются как родительный
    падеж («1,5 месяца», «1,5 года»). Sprint 14: вынесено из web.py чтобы и
    бот мог показывать в том же формате.
    DAYS_INFINITE (-1) → «неопределено» (ничего не списывается, срок зависит от тарифа/
    бонуса, а не от баланса — «без ограничений» вводило в заблуждение). См. subscription_days_left.
    approx=True (прогноз включал продление месячной — период приближён 31 днём) → префикс
    «≈» и в дневном диапазоне (месяцы/годы уже с «≈»); ∞/0 — без «≈»."""
    if days < 0:
        return "неопределено"
    if days <= 0:
        return "0 дней"
    if days <= 45:
        s = f"{days} {pluralize_ru(days, ('день', 'дня', 'дней'))}"
        return f"≈ {s}" if approx else s
    if days < 365:
        months = round(days / 30 * 2) / 2
        if months == int(months):
            n = int(months)
            return f"≈ {n} {pluralize_ru(n, ('месяц', 'месяца', 'месяцев'))}"
        return f"≈ {str(months).replace('.', ',')} месяца"
    if days < 36500:
        years = round(days / 365 * 2) / 2
        if years == int(years):
            n = int(years)
            return f"≈ {n} {pluralize_ru(n, ('год', 'года', 'лет'))}"
        return f"≈ {str(years).replace('.', ',')} года"
    centuries = round(days / 36500 * 2) / 2
    if centuries == int(centuries):
        n = int(centuries)
        return f"≈ {n} {pluralize_ru(n, ('век', 'века', 'веков'))}"
    return f"≈ {str(centuries).replace('.', ',')} века"


# «Остаток подписки» = ∞: ничего не списывается (эффективная дневная стоимость 0 —
# только бесплатные/бонусные устройства), баланса хватает на неограниченное время.
# Карточка баланса/главное меню показывают «без ограничений», НЕ «0 дней» красным.
DAYS_INFINITE = -1

# Потолок симуляции forecast_days_left: достигли → набор «практически бессрочен»
# (хорошо профинансирован), UI показывает ∞ («неопределено») вместо «≈ 10 лет».
FORECAST_CAP = 3660


def effective_daily_cost(daily_cost: float, monthly_prices=None) -> float:
    """Эффективная дневная стоимость подписки для карточки баланса (ЛК + бот):
    подневные (`price_per_day`) + МЕСЯЧНЫЕ, приведённые к дню (цена месяца / 30).

    `calculate_daily_cost` считает только подневные (месячные там 0), поэтому юзер с
    месячным-only видел «ежедневная стоимость 0» и «0 дней». Теперь месяц 200₽ → +6.67/день,
    и остаток считается точнее. Бесплатные/бонусные месячные (цена 0 / None) ничего не
    добавляют (пробное устройство не списывает → не удорожает день). Чистая (тест=бой)."""
    total = max(0.0, float(daily_cost or 0))
    for p in (monthly_prices or []):
        try:
            v = float(p)
        except (TypeError, ValueError):
            continue
        if v > 0:
            total += v / 30.0
    return round(total, 2)


def subscription_days_left(balance: float, eff_daily_cost: float, *,
                           prepaid_days=0, has_active: bool = False) -> int:
    """Остаток подписки (дней) по ЭФФЕКТИВНОЙ дневной стоимости (подневные + месячные/30).
      • eff_daily_cost>0 → floor(balance / eff_daily_cost) + prepaid_days (уже оплаченные
        дни месячных устройств добавляются сверх баланс-ранвея — «считать точнее»);
      • eff_daily_cost==0 и есть активное устройство (has_active) → DAYS_INFINITE (∞:
        ничего не списывается, баланса хватает неограниченно — НЕ «0 дней» красным);
      • иначе → prepaid_days (если есть) либо 0 (нет активной подписки).
    Чистая (тест=бой)."""
    pre = max(0, int(prepaid_days or 0))
    if eff_daily_cost and float(eff_daily_cost) > 0:
        bal = float(balance or 0)
        base = int(bal // float(eff_daily_cost)) if bal >= 0 else 0
        return base + pre
    if has_active:
        return DAYS_INFINITE
    return pre


def effective_days_left(balance: float, daily_cost: float,
                        monthly_days_left=None) -> int:
    """LEGACY-обёртка (старый контракт, оставлена для совместимости/тестов). Новый код —
    `effective_daily_cost` + `subscription_days_left` (учитывают месячные в дневной
    стоимости и показывают ∞ при нулевом списании)."""
    if daily_cost > 0:
        return int(balance // daily_cost) if balance >= daily_cost else 0
    if monthly_days_left is not None and monthly_days_left > 0:
        return int(monthly_days_left)
    return 0


# Длина месяца для симуляции продления. РЕАЛЬНОЕ продление — календарное
# (next_monthly_expiry: 28/30/31 день), но симулировать календарь на годы вперёд
# дорого и привязано к дате. Берём плоскую оценку 31 день (чуть щедрее реального) —
# поэтому прогноз с продлениями ОЦЕНОЧНЫЙ (дрейф ~5 дней/год) и UI метит его «≈».
FORECAST_MONTH_DAYS = 31


def _forecast_sim(balance: float, daily_cost: float, monthly,
                  cap: int) -> tuple[int, bool]:
    """Ядро прогноза остатка набора. Возврат — `(served_days, renewed)`:
      served_days — полностью отслуженных дней до отключения ПОСЛЕДНЕЙ подписки;
      renewed     — была ли хоть раз симулирована ПРОЛОНГАЦИЯ месячной (+31 день).
                    True → прогноз ОЦЕНОЧНЫЙ (период продления приближён), UI метит «≈».
    Предоплаченный период (`due`) точен (из `expires_at`), дневной ранвей точен
    (floor) — оценочность вносят ТОЛЬКО продления."""
    bal = float(balance or 0)
    dc = max(0.0, float(daily_cost or 0))
    daily_alive = dc > 0
    subs: list[list[float]] = []  # [[due_days, price], ...]
    for item in (monthly or []):
        try:
            due, price = item
            due = max(0, int(due))
            price = float(price)
        except (TypeError, ValueError):
            continue
        if price > 0:
            subs.append([due, price])
    if not daily_alive and not subs:
        return 0, False
    eps = 1e-9
    served = 0
    renewed = False
    while served < cap:
        day = served + 1
        ok = False
        # 1) дневные — списание за наступающий день
        if daily_alive:
            if bal + eps >= dc:
                bal -= dc
                ok = True
            else:
                daily_alive = False
        # 2) месячные — предоплата покрывает день бесплатно, иначе продление
        for s in subs:
            due = s[0]
            if due < 0:
                continue                      # уже отключена
            if due >= day:
                ok = True                     # в пределах предоплаты
            elif bal + eps >= s[1]:
                bal -= s[1]
                s[0] = due + FORECAST_MONTH_DAYS   # продлили (оценка ~месяц = 31 день)
                renewed = True
                ok = True
            else:
                s[0] = -1                     # предоплата кончилась, продлить нечем
        if not ok:
            break
        served = day
    return served, renewed


def forecast_days_left(balance: float, daily_cost: float, monthly, *,
                       cap: int = FORECAST_CAP) -> int:
    """Остаток подписочного НАБОРА (дней) = через сколько дней отключится ПОСЛЕДНЯЯ
    активная платная подписка (полный ранвей, НЕ «первое отключение»). Единая функция
    для дневных-only, месячных-only и СМЕШАННОГО набора. Чистая (тест=бой).

      balance    — текущий баланс (₽).
      daily_cost — суммарная подневная ставка всех активных платных ДНЕВНЫХ подписок
                   (списывается целиком в 00:00 за наступающий день). 0 → дневных нет.
      monthly    — итерируемое пар `(days_until_charge, price)` на КАЖДУЮ активную платную
                   МЕСЯЧНУЮ: days_until_charge — дней предоплаченного периода (до
                   следующего продления), price — цена продления (₽, >0; ≤0 пропускаем).
      cap        — жёсткий потолок симуляции (дней); достигли → возвращаем cap (UI: «∞»).

    Модель (день = наступающие сутки):
      • ДНЕВНЫЕ живут общим бюджетом: пока на старте дня баланса хватает на `daily_cost` —
        списываем, день отслужен; не хватило → отключаются ВСЕ дневные (упрощение — один
        бюджет; реальный partial-billing паузит новейшие, но для цифры-прогноза ок).
      • МЕСЯЧНАЯ бесплатно обслуживает дни в пределах предоплаты (`due`) — НЕЗАВИСИМО от
        баланса; когда предоплата кончилась, на продление нужен `price`: хватило → +31
        день (оценка месяца, реальное продление календарное 28–31 → прогноз с продлениями
        ОЦЕНОЧНЫЙ), не хватило → отключается.
    Возврат — число полностью отслуженных дней (max по всем подпискам). Инвариант:
    результат ≥ максимального `days_until_charge` (предоплаченная подписка доживает свой
    срок при любом балансе → остаток не падает в 0 из-за нехватки на следующее списание).
    Оценочность прогноза (было ли продление) — `forecast_days_left_ex`.

    Нагрузка: цикл выходит, КАК ТОЛЬКО умерла последняя подписка (обычный юзер — десятки
    итераций); `cap` ограничивает худший случай (хорошо профинансированный набор). Зовётся
    on-demand (ЛК/бот), не в cron — O(cap) дёшево."""
    return _forecast_sim(balance, daily_cost, monthly, cap)[0]


def forecast_days_left_ex(balance: float, daily_cost: float, monthly, *,
                          cap: int = FORECAST_CAP) -> tuple[int, bool]:
    """Как `forecast_days_left`, но кортеж `(days, approx)`: approx=True, если прогноз
    включал ПРОДЛЕНИЕ месячной (оценка периода 31 день → UI показывает «≈ N»). Дневной-
    only и месячное в пределах предоплаты — точные (approx=False). Чистая (тест=бой)."""
    return _forecast_sim(balance, daily_cost, monthly, cap)


def subscription_card_numbers(forecast: dict, balance: float, *,
                              has_active: bool = False) -> tuple[float, int, bool]:
    """Числа карточки баланса (ЛК + бот) из `bypass.forecast_rows`: кортеж
    `(eff_daily_cost, days_left, approx)`. Единый склеивающий слой — правила ∞ в одном
    месте вместо трёх копий по call-site'ам.

      • eff_daily_cost — дисплей «Ежедневная стоимость»: подневные (вкл. паузу, паритет
        со старым расчётом) + месячные/30 (`effective_daily_cost`).
      • days_left:
          – нет платных подписок, но есть активное (бесплатное/бонусное) устройство → ∞;
          – прогноз упёрся в потолок (FORECAST_CAP) → ∞ («практически бессрочно», UI не
            врёт точностью «≈ 10 лет»);
          – иначе — `forecast_days_left` (дней до отключения ПОСЛЕДНЕЙ платной подписки).
      • approx — прогноз оценочный (было продление месячной, период приближён 31 днём) →
        `format_subscription_left` покажет «≈ N». ∞/0 — не оценочные.
    Чистая (тест=бой)."""
    eff = effective_daily_cost(forecast.get("daily_all", 0.0),
                               forecast.get("monthly_prices"))
    if not forecast.get("has_paid"):
        return eff, (DAYS_INFINITE if has_active else 0), False
    raw, approx = forecast_days_left_ex(float(balance or 0),
                                        forecast.get("daily_active", 0.0),
                                        forecast.get("monthly_pairs") or [])
    if raw >= FORECAST_CAP:
        return eff, DAYS_INFINITE, False
    return eff, raw, approx


# ─────────── медиа, загруженные из админки ───────────
# Картинки, которые владелец грузит файлом (карточки лендинга, кнопки способов
# оплаты), лежат в frontend/files/<раздел>/ и раздаются как /media/<раздел>/<имя>.
# Раздел — ТОЛЬКО из этого списка: он попадает в путь на диске.
MEDIA_KINDS = ("landing", "pay", "bot")


def media_kind(raw) -> str:
    """ЧИСТАЯ (тест=бой): раздел медиа админки или "landing" по умолчанию.

    Чужое значение не должно уводить запись/чтение за пределы своей папки,
    поэтому разрешён только белый список, без нормализации путей.
    """
    val = str(raw or "").strip().lower()
    return val if val in MEDIA_KINDS else "landing"


# Что можно загрузить в раздел. Картинки лендинга/кнопок оплаты — до 512 КБ
# (больше там незачем). Медиа ЭКРАНОВ БОТА (`bot`) владелец ставит своё — это
# может быть гифка или короткий ролик, поэтому там разрешён `mp4` (его бот шлёт
# `send_animation`) и потолок выше; `svg` для бота не годится — Telegram его не
# показывает.
_MEDIA_IMG_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
                  "image/gif": "gif", "image/svg+xml": "svg"}
_MEDIA_BOT_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
                  "image/gif": "gif", "video/mp4": "mp4"}
MEDIA_IMG_MAX = 512 * 1024
MEDIA_BOT_MAX = 8 * 1024 * 1024

# Расширение → тип для раздачи /media/<раздел>/<имя> (один источник с загрузкой).
MEDIA_EXT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                   "webp": "image/webp", "gif": "image/gif",
                   "svg": "image/svg+xml", "mp4": "video/mp4"}


def media_upload_spec(kind) -> tuple[dict, int]:
    """ЧИСТАЯ (тест=бой): (mime→расширение, потолок байт) для раздела медиа."""
    k = media_kind(kind)
    if k == "bot":
        return dict(_MEDIA_BOT_EXT), MEDIA_BOT_MAX
    return dict(_MEDIA_IMG_EXT), MEDIA_IMG_MAX


def media_content_type(name) -> str:
    """ЧИСТАЯ (тест=бой): тип файла медиа по расширению имени; "" — не наш тип."""
    ext = str(name or "").rsplit(".", 1)[-1].lower()
    return MEDIA_EXT_TYPES.get(ext, "")


# ─────────── постепенная раскатка фичи на «своих» ───────────
def rollout_on(raw: str | None, *ids: int | None) -> bool:
    """ЧИСТАЯ (тест=бой): входит ли юзер в список раскатки фичи.

    ОДИН механизм на все «обкатаю сначала на себе» гейты (`PAYMENT_METHOD_
    PICKER_USERS`, `BOT_V2_USERS`, …): пусто → НИКОМУ (фича выключена),
    `all`/`*` → всем, иначе список id через запятую.

    `ids` — все идентификаторы, под которыми юзера можно назвать: обычно
    внутренний `user_id` и `tg_id`. Совпал любой → включено. Так владелец
    вписывает тот номер, который видит (в боте — tg_id, в админке — user_id),
    и не гадает, какой из них ждёт код.
    """
    val = (raw or "").strip().lower()
    if not val:
        return False
    if val in ("all", "*"):
        return True
    allowed = {p.strip() for p in val.split(",") if p.strip()}
    return any(str(int(i)) in allowed for i in ids if i is not None)
