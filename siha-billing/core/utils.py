"""Общие утилиты (Sprint 2.B DRY-cleanup).

Маленькие функции которые раньше копировались между web.py, admin_panel.py и т.д.
"""

import contextlib
import ipaddress
import os
import stat
import tempfile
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
