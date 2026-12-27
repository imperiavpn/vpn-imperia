"""Клиент платёжной системы Platega (https://app.platega.io).

Авторизация: заголовки X-MerchantId + X-Secret.
Создание платежа: POST /v2/transaction/process (плательщик сам выбирает метод).
Статус: GET /transaction/{id}.
Callback приходит с теми же заголовками — этим и валидируем.

Если в .env не настроены PLATEGA_MERCHANT_ID и PLATEGA_API_KEY — все вызовы
бросают PaymentError. Это позволяет развернуть код заранее и подключить
интеграцию когда будут ключи.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from typing import Any

import httpx

from core import config

from core import db

from core import metrics

from core import redis_store

from core import utils

from stores import users_store


log = logging.getLogger(__name__)

# Наши внутренние статусы (зеркалят Platega + добавляют возврат)
STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"
STATUS_CANCELED = "canceled"
STATUS_CHARGEBACKED = "chargebacked"
STATUS_DISPUTED = "disputed"   # Platega: по платежу открыт спор (с ноя-2026)
STATUS_REFUND_PENDING = "refund_pending"
STATUS_REFUNDED = "refunded"

# Platega → наши
_PROVIDER_STATUS_MAP = {
    "PENDING": STATUS_PENDING,
    "CONFIRMED": STATUS_CONFIRMED,
    "CANCELED": STATUS_CANCELED,
    "CHARGEBACKED": STATUS_CHARGEBACKED,
    # Спор по платежу: деньги на стороне Platega замораживаются. Разрешение →
    # обратно CONFIRMED (в нашу пользу) либо CHARGEBACKED (деньги вернули клиенту).
    "DISPUTED": STATUS_DISPUTED,
}


def credits_balance(current_status: str, our_status: str) -> bool:
    """Инвариант идемпотентности (требование Platega): баланс начисляем РОВНО
    при первом переходе pending→confirmed. Любой повторный CONFIRMED по уже
    не-pending платежу (в т.ч. возврат из Disputed в Confirmed) НЕ начисляет
    второй раз. Disputed и прочие статусы баланс не трогают. Чистая, тест=бой."""
    return current_status == STATUS_PENDING and our_status == STATUS_CONFIRMED


def site_only_for_user(flag: bool, has_paid: bool) -> bool:
    """Оплата только на сайте для ЭТОГО юзера (комплаенс PAY_SITE_ONLY_ENABLED).
    Мастер-флаг включает вынос, НО платившим (≥1 успешный платёж) оставляем оплату
    в боте и Mini App — первое пополнение новичок делает на сайте, дальше везде.
    Чистая, тест=бой."""
    return bool(flag) and not bool(has_paid)


async def user_has_paid(conn, user_id: int) -> bool:
    """Юзер хоть раз успешно пополнял через Platega (≥1 confirmed-платёж)?
    Ручные/бонусные начисления НЕ считаются «платил» — только реальные платежи.
    Индекс `idx_payments_user` → дёшево (EXISTS по user_id)."""
    return bool(await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM payments "
        "WHERE user_id = $1 AND status = 'confirmed')",
        int(user_id),
    ))


def dispute_effect(our_status: str, was_disputed: bool,
                   other_open_disputes: int) -> str:
    """Что делать с заморозкой аккаунта по вебхуку Platega. Чистая, тест=бой.
      • DISPUTED → 'freeze' (открыт спор по платежу — замораживаем аккаунт).
      • CONFIRMED по платежу, который БЫЛ в споре (was_disputed), и у юзера НЕТ
        других открытых споров → 'unfreeze' (спор решён в нашу пользу).
      • иначе → 'none': Chargebacked оставляет заморозку на решение админа;
        обычный Confirmed (не из спора) ничего не трогает; Confirmed при других
        ещё открытых спорах — держим заморожённым."""
    if our_status == STATUS_DISPUTED:
        return "freeze"
    if (our_status == STATUS_CONFIRMED and was_disputed
            and other_open_disputes <= 0):
        return "unfreeze"
    return "none"


class PaymentError(Exception):
    """Понятная ошибка для UI. kind/side/hint/detail — для журнала и алерта владельцу
    (заданы только у сбоев связи/ответа Platega; у валидации — пусто)."""

    def __init__(self, msg: str = "", *, kind: str = "", side: str = "",
                 hint: str = "", detail: str = ""):
        super().__init__(msg)
        self.kind, self.side, self.hint, self.detail = kind, side, hint, detail


def _check_configured() -> None:
    if not config.PLATEGA_MERCHANT_ID or not config.PLATEGA_API_KEY:
        raise PaymentError(
            "Платёжная система ещё не подключена — обратитесь в поддержку.",
            kind="not_configured", side="ours",
            hint="не заданы PLATEGA_MERCHANT_ID / PLATEGA_API_KEY (credstore юнита)",
            detail="ключи Platega не заданы",
        )


def is_configured() -> bool:
    return bool(config.PLATEGA_MERCHANT_ID and config.PLATEGA_API_KEY)


# Сетевая ошибка до Platega → (вид, чья сторона, подсказка). Юзер видит одно и то же
# «временно недоступен», а владельцу в журнале нужно сразу понять, кто виноват:
# DNS/TLS/прокси — НАША сторона (настройки мастера); таймаут/отказ/обрыв — Platega или
# сеть до неё (сверить curl с мастера и из другой сети).
_SIDE_OURS = "ours"
_SIDE_THEIRS = "theirs_or_route"

# Человекочитаемое имя провайдера для логов/журнала/подсказок. ЧИСТАЯ (тест=бой).
# Нужна, потому что текст сбоя раньше ВСЕГДА говорил «Platega» — и сбой LAVA в
# «Журнале ошибок» админки читался как сбой Platega (боевая путаница дек-2026).
_PROVIDER_LABELS = {"platega": "Platega", "lava": "LAVA"}


def method_provider(method: dict | None) -> str:
    """ЧИСТАЯ (тест=бой): выбранный способ оплаты → код провайдера (деф. platega)."""
    return (str((method or {}).get("provider") or "platega").strip().lower() or "platega")


def provider_label(provider: str | None) -> str:
    """ЧИСТАЯ (тест=бой): код провайдера → имя для человека (деф. Platega)."""
    return _PROVIDER_LABELS.get((provider or "").strip().lower(), "Platega")


def classify_network_error(exc: BaseException, provider: str = "platega") -> tuple[str, str, str]:
    """ЧИСТАЯ (тест=бой): httpx-исключение → (kind, side, hint)."""
    text = f"{exc!r} {exc}".lower()
    who = provider_label(provider)
    if isinstance(exc, httpx.ProxyError):
        return ("proxy", _SIDE_OURS,
                "ошибка прокси на мастере — наша сторона (переменные HTTPS_PROXY/ALL_PROXY процесса)")
    if isinstance(exc, httpx.ConnectTimeout):
        return ("connect_timeout", _SIDE_THEIRS,
                f"{who} не приняла подключение вовремя — сбой у {who} или сети до неё")
    if isinstance(exc, httpx.TimeoutException):
        return ("timeout", _SIDE_THEIRS,
                f"подключились, но {who} не ответила вовремя — скорее перегрузка у {who}")
    if any(m in text for m in ("name or service not known", "temporary failure in name resolution",
                               "nodename nor servname", "no address associated", "getaddrinfo")):
        return ("dns", _SIDE_OURS,
                f"DNS мастера не резолвит адрес {who} — наша сторона (resolv.conf / DNS-сервер)")
    if any(m in text for m in ("ssl", "certificate", "tls")):
        return ("tls", _SIDE_OURS,
                "ошибка TLS — проверьте время на мастере (timedatectl) и CA-сертификаты")
    if "network is unreachable" in text:
        return ("no_route", _SIDE_OURS,
                f"у мастера нет маршрута до {who} — наша сеть (маршрут / IPv6)")
    if "connection refused" in text:
        return ("refused", _SIDE_THEIRS,
                f"сервер {who} отказал в соединении — скорее на их стороне")
    if isinstance(exc, httpx.RemoteProtocolError | httpx.ReadError):
        return ("dropped", _SIDE_THEIRS,
                f"соединение оборвалось посреди ответа — {who} или сеть до неё")
    return ("network", _SIDE_THEIRS,
            "сетевая ошибка — сверьте curl с мастера и из другой сети")


# ────────────── обход блокировки Platega (ТСПУ) ──────────────
# Боевой кейс ноя-2026: ТСПУ начал резать IP Platega (и app.platega.io, и резервный
# app.eu.platega.io) — с мастера в Москве TCP не устанавливается вовсе, из США те же
# адреса отвечают. Значит выход один: ходить к платёжке ЧЕРЕЗ зарубежную ноду (тот же
# 3proxy, что у бота; ноду даёт `stores/proxy_pool`). Прямой путь пробуем всегда первым —
# прокси включается только после реального сетевого сбоя и сам отключается, когда
# прямой путь ожил.
_K_PAY_PROXY = "payproxy:platega"     # метка «ходить через прокси» (TTL = sticky-минуты)


def should_retry_via_proxy(exc: BaseException) -> bool:
    """ЧИСТАЯ (тест=бой): можно ли БЕЗОПАСНО повторить создание платежа через прокси.
    Да — только когда соединение не состоялось (connect/proxy/DNS/нет маршрута): запрос
    до Platega не дошёл, дубля не будет. НЕТ при таймауте ЧТЕНИЯ и обрыве после отправки:
    платёж там мог уже создаться, повтор сделал бы ВТОРОЙ."""
    if isinstance(exc, httpx.ProxyError):
        return True
    if isinstance(exc, httpx.ConnectTimeout):
        return True
    if isinstance(exc, httpx.ReadTimeout | httpx.WriteTimeout | httpx.RemoteProtocolError):
        return False
    return isinstance(exc, httpx.ConnectError)


def _proxy_sticky_sec() -> int:
    try:
        return max(60, int(config.PAYMENT_PROXY_STICKY_MIN or 30) * 60)
    except (TypeError, ValueError):
        return 30 * 60


async def _proxy_mode_on() -> bool:
    """Стоит ли метка «ходить к Platega через прокси» (ставится после сетевого сбоя)."""
    if not getattr(config, "PAYMENT_PROXY_FALLBACK_ENABLED", True):
        return False
    try:
        return bool(await redis_store.get(_K_PAY_PROXY))
    except Exception:                                   # noqa: BLE001 — Redis лёг: идём прямо
        return False


async def _set_proxy_mode(on: bool) -> None:
    try:
        if on:
            await redis_store.setex(_K_PAY_PROXY, "1", _proxy_sticky_sec())
        else:
            await redis_store.delete(_K_PAY_PROXY)
    except Exception as e:                              # noqa: BLE001
        log.warning("payments: не смог %s метку прокси (%r)", "поставить" if on else "снять", e)


async def _post_create(url: str, body: dict | None, *, proxy: str,
                       headers: dict[str, str] | None = None,
                       raw: str | None = None) -> tuple:
    """POST на создание платежа — напрямую или через `proxy`. Возвращает (resp, exc, took).

    `raw` — СЫРОЕ тело строкой (LAVA подписывает именно ту строку, что уходит в
    запрос: пересобрать JSON после подписи = 401 «неверная подпись»).
    """
    from core import http_client
    t0 = time.monotonic()
    try:
        if proxy:
            client = await http_client.get_via_proxy_client(proxy)
        else:
            client = await http_client.get_external_client()
        if raw is not None:
            r = await client.post(url, headers=headers or {},
                                  content=raw.encode("utf-8"), timeout=20.0)
        else:
            r = await client.post(url, headers=headers or _headers(), json=body, timeout=20.0)
        return r, None, time.monotonic() - t0
    except httpx.HTTPError as e:
        return None, e, time.monotonic() - t0


def classify_http_failure(status_code: int, provider: str = "platega") -> tuple[str, str, str]:
    """ЧИСТАЯ (тест=бой): провайдер ОТВЕТИЛ, но не 200 → (kind, side, hint).

    Подсказка 401 называет КЛЮЧИ ИМЕННО ЭТОГО провайдера: у Platega это заголовки
    X-MerchantId/X-Secret, у LAVA — подпись `Signature` (LAVA_SECRET_KEY в
    credstore) + `LAVA_SHOP_ID` в .env. Раньше оба случая советовали ключи
    Platega, и 401 от LAVA уводил в неверную диагностику.
    """
    code = int(status_code or 0)
    who = provider_label(provider)
    if code == 401:
        keys = ("подпись Signature не принята — проверьте LAVA_SECRET_KEY (credstore) "
                "и LAVA_SHOP_ID (.env), затем restart sihaweb/sihabot/sihaadmin"
                if who == "LAVA"
                else "отклонила ключи X-MerchantId/X-Secret — проверьте ключи в credstore")
        return ("auth", _SIDE_OURS, f"{who}: {keys}")
    if code >= 500:
        return ("http_5xx", _SIDE_THEIRS, f"ошибка на стороне {who} (HTTP {code})")
    return ("http_4xx", "unknown",
            f"{who} отклонила запрос (HTTP {code}) — тело ответа в журнале ошибок")


async def _journal_failure(op: str, url: str, err: "PaymentError",
                           extra: dict | None = None,
                           provider: str = "platega") -> None:
    """Best-effort запись сбоя в «Журнал ошибок» админки (видно без SSH).

    ⚠️ `provider` обязателен по смыслу: и текст, и `source` записи должны называть
    РЕАЛЬНОГО провайдера, иначе сбой LAVA в журнале выглядит сбоем Platega (и
    фильтр по source=platega подмешивает чужие записи).
    """
    try:
        from core import error_log
        label = provider_label(provider)
        who = {_SIDE_OURS: "наша сторона", _SIDE_THEIRS: f"{label} / сеть до неё"}.get(
            err.side, "сторона не ясна")
        await error_log.log_error(
            f"{label}: платёж не создан ({op}): {err.detail or err.kind} — {who}",
            source=(provider or "platega").strip().lower() or "platega", level="warning",
            context={"kind": err.kind, "side": err.side, "hint": err.hint, "url": url,
                     **(extra or {})})
    except Exception:                                   # noqa: BLE001 — журнал не роняет оплату
        pass


async def journal_webhook(provider: str, message: str, *, level: str = "info",
                          headers: dict[str, str] | None = None,
                          raw_body: str = "", extra: dict[str, Any] | None = None) -> None:
    """Входящий вебхук провайдера → «Журнал ошибок» админки (видно без SSH).

    Пишем КАЖДЫЙ колбэк: принятый (`info`) и отклонённый (`warning`). Иначе на
    вопрос «вебхук вообще приходил?» ответить нечем: у принятых след оставался
    только в `payments.meta`, у отклонённых — в логе sihaweb. Теперь запись есть
    всегда, с именами заголовков и телом (до 500 символов) — по ним видно, каким
    заголовком пришла подпись и какие поля в теле (формат вебхука LAVA в доке не
    описан). ⚠️ Нет записи вообще = провайдер до приложения НЕ достучался:
    смотри access-лог nginx.

    Гейт `PAYMENT_WEBHOOK_LOG_ENABLED` (hot, деф. True) — выключить, когда
    отладка закончится, чтобы не вытеснять из журнала реальные ошибки.
    Best-effort: журнал не должен ронять ответ вебхука.
    """
    if not getattr(config, "PAYMENT_WEBHOOK_LOG_ENABLED", True):
        return
    try:
        from core import error_log
        ctx: dict[str, Any] = {"headers": sorted(headers or {}),
                               "body": (raw_body or "")[:500]}
        ctx.update(extra or {})
        await error_log.log_error(
            f"{(provider or '').upper()}: вебхук — {message}",
            source=(provider or "payment"), level=level, context=ctx)
    except Exception:                                   # noqa: BLE001
        pass


def max_topup_for(balance_main: float) -> float:
    """Сколько ещё можно пополнить с учётом лимита MAX_MAIN_BALANCE.
    0 если лимит достигнут. Отрицательные значения тоже даём как 0."""
    if config.MAX_MAIN_BALANCE <= 0:
        return float("inf")
    return max(0.0, round(config.MAX_MAIN_BALANCE - float(balance_main), 2))


def topup_needed(required: float, balance: float) -> int:
    """Сколько нужно пополнить, чтобы хватило: ceil(required − balance), но не
    меньше MIN_TOPUP_AMOUNT (платёжный партнёр не примет платёж меньше минимума).
    Для кнопки «Пополнить N₽» при нехватке баланса (бот + сайт). Тестируемо."""
    import math
    gap = float(required or 0) - float(balance or 0)
    return int(max(config.MIN_TOPUP_AMOUNT, math.ceil(max(0.0, gap))))


# Стандартный пул сумм для кнопок «быстро пополнить». Один источник правды
# для ЛК и бота — чтобы UX был одинаковый. Меняй здесь, если нужно.
TOPUP_PRESET_POOL = (10, 50, 100, 300, 500, 1000)
TOPUP_PRESET_LIMIT = 4  # сколько кнопок максимум показывать


def topup_presets(balance_main: float) -> list[int]:
    """Подбирает до TOPUP_PRESET_LIMIT пресет-сумм из TOPUP_PRESET_POOL,
    оставляя только те, что входят в [MIN_TOPUP_AMOUNT, max_topup_for(...)].
    Если подходящих больше лимита — возвращаем самые крупные (последние)."""
    available = max_topup_for(balance_main)
    usable = [
        v for v in TOPUP_PRESET_POOL
        if v >= config.MIN_TOPUP_AMOUNT and (available == float("inf") or v <= available)
    ]
    return usable[-TOPUP_PRESET_LIMIT:]


def validate_topup(amount: float, balance_main: float) -> tuple[bool, str]:
    """Полная серверная валидация суммы пополнения.
    Возвращает (ok, error_message)."""
    if amount is None:
        return False, "Укажите сумму"
    if amount < config.MIN_TOPUP_AMOUNT:
        return False, f"Минимальная сумма пополнения: {config.MIN_TOPUP_AMOUNT:.0f}₽"
    if amount > 100000:
        return False, "Слишком большая сумма для одного платежа"
    available = max_topup_for(balance_main)
    if available == float("inf"):
        return True, ""
    if available < config.MIN_TOPUP_AMOUNT:
        return False, (
            f"Основной баланс уже близко к лимиту "
            f"({balance_main:.2f}₽ / {config.MAX_MAIN_BALANCE:.0f}₽). "
            "Пополнение временно недоступно — потратьте текущий баланс."
        )
    if amount > available:
        return False, (
            f"Максимум сейчас можно пополнить на {available:.2f}₽ "
            f"(лимит основного баланса {config.MAX_MAIN_BALANCE:.0f}₽, "
            f"у вас {balance_main:.2f}₽)."
        )
    return True, ""


def _headers() -> dict[str, str]:
    return {
        "X-MerchantId": config.PLATEGA_MERCHANT_ID or "",
        "X-Secret": config.PLATEGA_API_KEY or "",
        "Content-Type": "application/json",
    }


# ─────────── Методы оплаты: реестр метод×провайдер ───────────
# Владелец управляет списком в Админка → Платежи → «Способы оплаты» (та же
# правка доступна как файл в Админка → Файлы → payment_methods.json):
# добавить/убрать способ или ПЕРЕВЕСТИ его на другого провайдера = одна строка,
# без деплоя. Отдельной таблицы намеренно НЕТ (правило «не плодить сущности» —
# это КОНФИГ, как routing.json/apps.json: файл + .example в репе).
#   {"methods": [{"id":"sbp","title":"СБП","emoji":"⚡","provider":"platega",
#                 "code":"2","enabled":true}, …]}
# `code` — код способа У ПРОВАЙДЕРА, поэтому СТРОКА: Platega нумерует
# (2=СБП, 11=карта, 13=крипта — docs/integrations/platega-api.md), LAVA
# называет словом (sbp/card/sber_pay/mir_pay/mir_card/lava_pay_in —
# docs/integrations/lava-api.md).
PROVIDERS = ("platega", "lava")

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_METHODS_JSON = os.path.join(_BASE_DIR, "core", "payment_methods.json")

_METHOD_ID_RE = re.compile(r"\A[a-z0-9_-]{1,24}\Z")
_METHOD_CODE_RE = re.compile(r"\A[A-Za-z0-9_-]{1,32}\Z")


# Картинка способа оплаты: абсолютный https-адрес или путь от корня сайта
# (`/api/brand/pay-sbp.png`). Пробелы/кавычки/`javascript:` отсекаем — значение
# уходит в HTML кнопки ЛК. Пусто → рисуем эмодзи, как раньше.
_METHOD_ICON_RE = re.compile(r'''\A(?:https://[^\s'"<>]{3,300}|/[^\s'"<>]{1,300})\Z''')


def method_icon(raw: Any) -> str:
    """ЧИСТАЯ (тест=бой): ссылка на картинку способа оплаты или "" если не годится."""
    val = str(raw or "").strip()
    return val if _METHOD_ICON_RE.fullmatch(val) else ""


def method_button_rows(count: int) -> list[int]:
    """ЧИСТАЯ (тест=бой): сколько кнопок способов ставить в каждый ряд.

    Ряды БАЛАНСИРУЕМ, чтобы последним не оставалась ОДНА растянутая на всю
    ширину кнопка — она ломает вид (боевая правка дек-2026: 4 способа давали
    3+1, и «Криптовалюта» растягивалась во всю модалку). Поэтому: до трёх —
    один ряд, 4 → 2+2, 5 → 3+2, 7 → 3+2+2. Одинокая кнопка остаётся только
    когда способ ровно один.

    Узкий экран доложит перенос сам (CSS), здесь — порядок на широком.
    """
    n = max(0, int(count or 0))
    if n <= 0:
        return []
    if n <= 3:
        return [n]
    if n == 4:
        return [2, 2]
    rows: list[int] = []
    rest = n
    while rest > 4:
        rows.append(3)
        rest -= 3
    if rest == 4:
        rows += [2, 2]
    elif rest:
        rows.append(rest)
    return rows


def parse_methods(raw: Any, *, only_enabled: bool = True) -> list[dict[str, Any]]:
    """Реестр способов оплаты (файл/строка/список) → список. ЧИСТАЯ (тест=бой).

    Порядок сохраняем — он же порядок кнопок. Битьё/опечатка в ОДНОЙ записи не
    должна ронять оплату: такую запись просто пропускаем, остальные работают.
    Пусто/мусор целиком → [] (выбор способа не показываем, платёж создаётся
    как раньше — способ выбирается на форме провайдера).

    `only_enabled=False` отдаёт и выключенные (с полем `enabled`) — это нужно
    редактору в админке, чтобы показать и погашенные способы.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError:
            return []
    if isinstance(raw, dict):
        raw = raw.get("methods")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip().lower()
        provider = str(item.get("provider") or "").strip().lower()
        title = str(item.get("title") or "").strip()
        code = str(item.get("code") or "").strip()
        if not _METHOD_ID_RE.fullmatch(mid) or mid in seen:
            continue
        if provider not in PROVIDERS or not title:
            continue
        if not _METHOD_CODE_RE.fullmatch(code):
            continue
        enabled = bool(item.get("enabled", True))
        if only_enabled and not enabled:
            continue
        seen.add(mid)
        row: dict[str, Any] = {"id": mid, "title": title,
                               "emoji": str(item.get("emoji") or "").strip(),
                               "icon": method_icon(item.get("icon")),
                               "provider": provider, "code": code}
        if not only_enabled:
            row["enabled"] = enabled
        out.append(row)
    return out


def method_code_int(method: dict[str, Any] | None) -> int | None:
    """Код способа как ЧИСЛО (Platega) или None, если код словесный (LAVA). ЧИСТАЯ."""
    code = str((method or {}).get("code") or "").strip()
    return int(code) if code.isdigit() and int(code) > 0 else None


def method_by_id(methods: list[dict[str, Any]], method_id: str) -> dict[str, Any] | None:
    """Способ по id из уже разобранного реестра. ЧИСТАЯ."""
    mid = (method_id or "").strip().lower()
    return next((m for m in methods if m["id"] == mid), None)


def pay_expire_seconds(expires_in: Any, default_min: int = 15) -> int:
    """ЧИСТАЯ (тест=бой): через сколько секунд снимать кнопку «Оплатить».

    Platega присылает `expiresIn` как "HH:MM:SS" (обычно 00:15:00) — берём его;
    LAVA/пусто/мусор → `default_min` минут. Кламп 60с…6ч: нулевой срок снял бы
    кнопку мгновенно у живого счёта, а слишкомдолгая задача висела бы зря.
    """
    sec = 0
    raw = str(expires_in or "").strip()
    if raw:
        parts = raw.split(":")
        try:
            if len(parts) == 3:
                h, m, s2 = (int(float(x)) for x in parts)
                sec = h * 3600 + m * 60 + s2
            elif len(parts) == 1:
                sec = int(float(raw))
        except (TypeError, ValueError):
            sec = 0
    if sec <= 0:
        sec = max(1, int(default_min or 15)) * 60
    return max(60, min(sec, 6 * 3600))


def method_picker_on(user_id: int | None, raw: str | None) -> bool:
    """Показывать ли ЭТОМУ юзеру выбор способа оплаты. ЧИСТАЯ (тест=бой).

    `raw` (PAYMENT_METHOD_PICKER_USERS): пусто → выключено у всех (прежнее
    поведение — способ выбирается на форме провайдера); `all`/`*` → всем;
    иначе список user_id через запятую (обкатка на себе: «301»).
    """
    # Механика раскатки общая для всех таких гейтов — core.utils.rollout_on
    # (не держим вторую копию правила).
    return utils.rollout_on(raw, user_id)


# Кэш разбора файла по (путь, mtime_ns, size): реестр дёргается на каждое
# пополнение и на каждый экран баланса — не перечитываем файл, пока он не
# изменился. Правка через админку меняет mtime → подхват сразу (hot-reload).
_METHODS_CACHE: dict[str, Any] = {"key": None, "data": None}


def _methods_path() -> str:
    """Реальный файл, иначе .example (как routing.json/apps.json): свежий
    инстанс без файла работает на дефолтах из репы, а не падает."""
    return _METHODS_JSON if os.path.exists(_METHODS_JSON) else _METHODS_JSON + ".example"


def load_methods(*, only_enabled: bool = True) -> list[dict[str, Any]]:
    """Реестр из `core/payment_methods.json` (кэш по mtime). Файла нет → .example."""
    path = _methods_path()
    try:
        st = os.stat(path)
        key = f"{path}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return []
    cached = _METHODS_CACHE
    if cached.get("key") != key:
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError) as e:
            log.warning("payment_methods.json не прочитан (%s) — способы оплаты не показываем", e)
            raw = []
        cached["key"], cached["data"] = key, raw
    return parse_methods(cached.get("data"), only_enabled=only_enabled)


def enabled_methods() -> list[dict[str, Any]]:
    """Включённые способы оплаты (боевой путь зовёт именно её)."""
    return load_methods(only_enabled=True)


# Подсказка для редактора в админке: какие коды способов понимает провайдер.
# Держим рядом с реестром (а не в JS), чтобы при добавлении провайдера
# правился ОДИН файл. Источник — docs/integrations/{platega,lava}-api.md.
PROVIDER_CODES: dict[str, list[tuple[str, str]]] = {
    "platega": [("2", "СБП"), ("11", "Банковская карта"), ("13", "Криптовалюта"),
                ("14", "SberPay"), ("12", "Карта (межд.)"), ("3", "ЕРИП (Беларусь)")],
    "lava":    [("sbp", "СБП"), ("card", "Банковская карта"), ("sber_pay", "SberPay"),
                ("mir_pay", "Mir Pay"), ("mir_card", "Карта «Мир»"),
                ("lava_pay_in", "Lava Pay-in")],
}

_METHODS_FILE_COMMENT = (
    "Способы оплаты: что видит клиент в боте/ЛК и КАКОЙ провайдер их принимает. "
    "Правится в Админка → Платежи → «Способы оплаты» (или здесь, как файл). "
    "id — свой короткий ключ; provider: platega|lava; code — код способа У "
    "ПРОВАЙДЕРА (Platega: 2=СБП, 11=карта, 13=крипта; Lava: sbp, card, sber_pay, "
    "mir_pay, mir_card, lava_pay_in). enabled=false прячет способ, не удаляя "
    "настройку. Порядок в списке = порядок кнопок."
)


def dump_methods(rows: list[dict[str, Any]]) -> str:
    """Реестр → текст файла `payment_methods.json`. ЧИСТАЯ (тест=бой).

    Формат один и тот же, правит ли владелец форму в админке или сам файл в
    Админка → Файлы, — поэтому сериализация живёт здесь, а не в эндпоинте.
    """
    body = {"_comment": _METHODS_FILE_COMMENT,
            "methods": [{"id": r["id"], "title": r["title"], "emoji": r.get("emoji", ""),
                         "icon": method_icon(r.get("icon")),
                         "provider": r["provider"], "code": str(r["code"]),
                         "enabled": bool(r.get("enabled", True))} for r in rows]}
    return json.dumps(body, ensure_ascii=False, indent=2) + "\n"


# ─────────── LAVA Business API (второй провайдер приёма) ───────────
# Документация и ограничения — docs/integrations/lava-api.md. Здесь ЧИСТОЕ ядро
# (подпись/тело/разбор колбэка), сеть — в `_create_lava_invoice`.

# Статусы счёта LAVA (InvoiceStatusEnum) → наши. `refund` = возврат по
# оплаченному счёту, т.е. то же, что CHARGEBACKED у Platega (откат баланса).
_LAVA_STATUS_MAP = {
    "success": STATUS_CONFIRMED,
    "fail": STATUS_CANCELED,
    "expired": STATUS_CANCELED,
    "refund": STATUS_CHARGEBACKED,
    "created": STATUS_PENDING,
}

# Подпись вебхука приходит заголовком `Signature` (подтверждено докой Lava:
# «сравните заголовок Signature вебхука с HMAC-SHA256 от его тела на
# дополнительном ключе»). Остальные варианты оставлены подстраховкой — лишние
# заголовки проверить дёшево, а ошибиться с приёмом денег дорого.
_LAVA_SIGN_HEADERS = ("signature", "x-signature", "x-api-signature",
                      "x-hook-signature", "authorization")


def lava_sign(body_text: str, key: str | None) -> str:
    """HMAC-SHA256(тело, ключ) → hex. ЧИСТАЯ (тест=бой).

    Подписывается ИМЕННО та строка, что уходит в запрос (или пришла в вебхуке).
    """
    return hmac.new((key or "").encode("utf-8"), (body_text or "").encode("utf-8"),
                    hashlib.sha256).hexdigest()


def lava_order_id(user_id: int) -> str:
    """Наш `orderId` счёта — уникален в рамках проекта (требование LAVA)."""
    return f"siha-{int(user_id)}-{secrets.token_hex(6)}"


def lava_invoice_payload(*, user_id: int, amount: float, shop_id: str,
                         order_id: str, service: str | None,
                         hook_url: str, success_url: str, fail_url: str,
                         comment: str | None = None, expire_min: int = 0) -> dict[str, Any]:
    """Тело `POST /business/invoice/create`. ЧИСТАЯ (тест=бой).

    `service` (PayServiceEnum: sbp/card/…) → `includeService`: страница счёта
    открывает сразу выбранный у НАС способ (аналог `paymentMethod` у Platega).
    `customFields` несёт плательщика (`user:<id>`) — по нему распознаём платёж,
    если нашей записи вдруг нет (как `payload` у Platega).
    """
    body: dict[str, Any] = {
        "sum": round(float(amount), 2),
        "orderId": order_id,
        "shopId": shop_id,
        "hookUrl": hook_url,
        "successUrl": success_url,
        "failUrl": fail_url,
        "customFields": f"user:{int(user_id)}",
        "comment": comment or f"Пополнение VPN Imperia UserId:{int(user_id)}",
    }
    if expire_min > 0:
        # Срок жизни счёта. Дефолт LAVA — 5 часов, а наш авто-реконсайл
        # опрашивает pending в окне PAYMENT_RECONCILE_WINDOW_MIN (40 мин):
        # счёт, истекающий позже, остался бы pending до ручной синхронизации.
        body["expire"] = int(expire_min)
    if service:
        body["includeService"] = [service]
    return body


def lava_body_text(payload: dict[str, Any]) -> str:
    """Тело запроса к LAVA строкой — подписываем и шлём ИМЕННО её. ЧИСТАЯ (тест=бой).

    Сериализация дефолтным `json.dumps` (разделители `, `/`: `, юникод в
    \\uXXXX) — ровно как в примерах документации Lava (их PHP `json_encode` и
    Python `json.dumps` экранируют юникод одинаково). Это важно: у нас в
    `comment` кириллица, и если бы Lava проверяла подпись не по сырым байтам, а
    по пересобранному JSON, ASCII-экранирование — единственный безопасный
    вариант. Не «оптимизировать» separators/ensure_ascii: подпись считается по
    этой же строке, и расхождение в один пробел = 401.
    """
    return json.dumps(payload)


def map_lava_status(status: str | None) -> str:
    """Статус счёта LAVA → наш `payments.status`. ЧИСТАЯ."""
    return _LAVA_STATUS_MAP.get((status or "").strip().lower(), STATUS_PENDING)


def lava_status_payload(*, shop_id: str, invoice_id: str = "",
                        order_id: str = "") -> dict[str, Any]:
    """Тело `POST /business/invoice/status`. ЧИСТАЯ (тест=бой).

    Дока: `shopId` + `invoiceId` (id счёта у LAVA) ЛИБО `orderId` (наш).
    Приоритет у invoiceId; если его нет — спрашиваем по нашему orderId.
    """
    body: dict[str, Any] = {"shopId": shop_id}
    if invoice_id:
        body["invoiceId"] = invoice_id
    elif order_id:
        body["orderId"] = order_id
    return body


def lava_status_data(resp: Any) -> dict[str, Any]:
    """Ответ LAVA → полезная нагрузка. ЧИСТАЯ.

    Успех всегда в обёртке `{data, status, status_check}`; принимаем и голый
    объект (на случай, если формат у них поменяется).
    """
    if not isinstance(resp, dict):
        return {}
    data = resp.get("data")
    return data if isinstance(data, dict) else resp


def map_any_status(provider: str, provider_status: str | None) -> str:
    """Статус У ПРОВАЙДЕРА → наш, по провайдеру платежа. ЧИСТАЯ (тест=бой).

    Без неё опрос статуса трактовал ЛЮБОЙ ответ по таблице Platega, и
    `expired`/`fail` у LAVA молча читались как `pending` (боевой случай
    ноя-2026: истёкшие счета LAVA висели у нас pending).
    """
    if (provider or "").strip().lower() == "lava":
        return map_lava_status(provider_status)
    return map_provider_status(provider_status or "")


def parse_lava_webhook(body: Any) -> dict[str, Any] | None:
    """Колбэк LAVA → {invoice_id, order_id, status, amount, user_id}. ЧИСТАЯ (тест=бой).

    Формата тела в присланной доке НЕТ, поэтому читаем толерантно: и snake_case,
    и camelCase, и обёртку `{"data": {...}}`. Нет статуса или обоих id — None
    (такой колбэк не трогает деньги, а попадает в журнал ошибок с ключами тела).
    """
    if not isinstance(body, dict):
        return None
    src = body.get("data") if isinstance(body.get("data"), dict) else body
    def _g(*names: str) -> Any:
        for n in names:
            if src.get(n) not in (None, ""):
                return src.get(n)
        return None
    status = str(_g("status", "invoice_status", "invoiceStatus") or "").strip().lower()
    invoice_id = str(_g("invoice_id", "invoiceId", "id") or "").strip()
    order_id = str(_g("order_id", "orderId") or "").strip()
    if not status or not (invoice_id or order_id):
        return None
    try:
        amount = float(_g("amount", "sum") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    return {"invoice_id": invoice_id, "order_id": order_id, "status": status,
            "amount": amount,
            "user_id": user_id_from_payload(str(_g("custom_fields", "customFields") or ""))}


LAVA_WEBHOOK_PATH = "/api/payment/webhook/lava"


def webhook_base_url() -> str:
    """Базовый адрес, на который провайдер шлёт вебхуки. ЧИСТАЯ (тест=бой).

    По умолчанию — домен ЛК (`CABINET_BASE_URL`), но он может указывать на
    зарубежные edge-ноды (A-записи реестра edge-доменов), а провайдер —
    ходить только на российские адреса или вовсе не достучаться. Поэтому
    адрес вебхука ОТДЕЛЯЕМ: `PAYMENT_WEBHOOK_BASE_URL` (hot) указывает прямо
    на мастер; пусто → прежнее поведение (домен ЛК).
    """
    base = (getattr(config, "PAYMENT_WEBHOOK_BASE_URL", "") or "").strip()
    return (base or (config.CABINET_BASE_URL or "")).rstrip("/")


def lava_hook_url() -> str:
    """URL нашего вебхука для `hookUrl` счёта. Шлём его в КАЖДОМ счёте, чтобы не
    зависеть от поля «URL Webhook» в ЛК LAVA (оно — запасной путь)."""
    return f"{webhook_base_url()}{LAVA_WEBHOOK_PATH}"


def _check_lava_configured() -> None:
    if not config.LAVA_SHOP_ID or not config.LAVA_SECRET_KEY:
        raise PaymentError(
            "Платёжная система ещё не подключена — обратитесь в поддержку.",
            kind="not_configured", side=_SIDE_OURS,
            hint="не заданы LAVA_SHOP_ID / LAVA_SECRET_KEY (credstore юнитов sihaweb, sihabot, sihaadmin, sihaworker@, sihabackfill@)",
            detail="ключи LAVA не заданы",
        )


def lava_is_configured() -> bool:
    return bool(config.LAVA_SHOP_ID and config.LAVA_SECRET_KEY)


def verify_lava_signature(headers: dict[str, str], raw_body: str,
                          keys: tuple[str | None, ...]) -> bool:
    """Подпись вебхука LAVA. ЧИСТАЯ (тест=бой).

    Считаем HMAC-SHA256 по СЫРОМУ телу на «дополнительном» ключе проекта и
    сравниваем с подписью из заголовка (имя заголовка в доке не описано —
    пробуем известные). Сравнение constant-time. Ни один ключ не задан → False:
    без проверки подписи деньги НЕ начисляем.
    """
    valid = [lava_sign(raw_body, k) for k in keys if k]
    if not valid:
        return False
    low = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    for name in _LAVA_SIGN_HEADERS:
        got = low.get(name, "").strip()
        if not got:
            continue
        if got.lower().startswith("bearer "):
            got = got[7:].strip()
        for exp in valid:
            if hmac.compare_digest(got.lower(), exp):
                return True
    return False


_PAYLOAD_USER_RE = re.compile(r"\s*user:(\d{1,18})\s*\Z")


def user_id_from_payload(payload: str | None) -> int | None:
    """`payload` платежа Platega → наш `user_id`. ЧИСТАЯ (тест=бой).

    Мы кладём в платёж `payload="user:<id>"` (`_create_payment_call`). Это
    ЕДИНСТВЕННЫЙ способ узнать плательщика, если нашей записи в `payments` нет
    (ответ create_payment до нас не дошёл) — по нему вебхук восстанавливает
    потерянный платёж. Чужой/пустой/битый payload → None (ничего не создаём).
    """
    m = _PAYLOAD_USER_RE.fullmatch(payload or "")
    return int(m.group(1)) if m else None


def map_provider_status(provider_status: str) -> str:
    return _PROVIDER_STATUS_MAP.get((provider_status or "").upper(), STATUS_PENDING)


async def create_payment(*, user_id: int, amount: float,
                         description: str | None = None,
                         payload: str | None = None,
                         user_name: str | None = None,
                         method: dict[str, Any] | None = None) -> dict[str, Any]:
    """Создаёт платёж без заданного метода (юзер сам выбирает на стороне Platega).

    Возвращает: {transactionId, status, url, expiresIn, rate}.
    Бросает PaymentError при сетевой/HTTP-ошибке или невалидном ответе.

    Любой сбой = клиенты не могут пополнить → журнал ошибок админки + АЛЕРТ владельцу
    (`payment_alerts`, фоном, с троттлом); первая успешная оплата после сбоя — «восстановлено».

    metadata.userId — идентификатор плательщика в НАШЕЙ системе (наш user_id,
    не MerchantId). Platega требует его для антифрода части магазинов;
    безвреден и когда не требуется. userName — доп. поле (username если есть,
    иначе fallback). См. docs/integrations/platega-api.md.
    """
    from stores import payment_alerts
    try:
        data = await _create_payment_call(user_id=user_id, amount=amount,
                                          description=description, payload=payload,
                                          user_name=user_name, method=method)
    except PaymentError as e:
        if e.kind:      # сбой связи/ответа провайдера (не валидация)
            payment_alerts.fire(payment_alerts.alert_create_failed(
                kind=e.kind, side=e.side, hint=e.hint, detail=e.detail,
                user_id=user_id, amount=amount, provider=method_provider(method)))
        raise
    payment_alerts.fire(payment_alerts.alert_create_ok())
    return data


async def _create_payment_call(*, user_id: int, amount: float, description: str | None,
                               payload: str | None, user_name: str | None,
                               method: dict[str, Any] | None = None) -> dict[str, Any]:
    # Провайдер берётся ИЗ СПОСОБА (реестр core/payment_methods.json). Способ не
    # задан → Platega без метода (прежний /v2, форма выбора на их стороне).
    provider = method_provider(method)
    if provider not in PROVIDERS:
        raise PaymentError(
            f"Провайдер «{provider}» ещё не подключён.",
            kind="provider_off", side=_SIDE_OURS,
            hint="в payment_methods.json указан провайдер без реализации",
            detail=f"provider={provider}")
    prov_label = provider_label(provider)
    order_id = ""
    headers: dict[str, str] | None = None
    raw: str | None = None
    body: dict[str, Any] | None = None
    if provider == "lava":
        # LAVA: счёт создаётся POST /business/invoice/create, выбранный способ —
        # includeService, подпись Signature считается по СЫРОМУ телу запроса.
        url = f"{config.LAVA_BASE_URL}/business/invoice/create"
        try:
            _check_lava_configured()
        except PaymentError as e:
            await _journal_failure("create_payment", url, e, provider=provider)
            raise
        order_id = lava_order_id(user_id)
        body = lava_invoice_payload(
            user_id=user_id, amount=amount, shop_id=config.LAVA_SHOP_ID or "",
            order_id=order_id, service=str((method or {}).get("code") or "") or None,
            hook_url=lava_hook_url(), success_url=config.PLATEGA_RETURN_URL,
            fail_url=config.PLATEGA_FAILED_URL, comment=description,
            expire_min=config.LAVA_INVOICE_EXPIRE_MIN)
        raw = lava_body_text(body)
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "Signature": lava_sign(raw, config.LAVA_SECRET_KEY)}
    else:
        # Метод задан → эндпоинт БЕЗ /v2 + `paymentMethod`: провайдер открывает сразу
        # нужный способ (клиент выбрал его у нас), а не форму выбора. Метод не задан →
        # прежний /v2 без метода. См. docs/integrations/platega-api.md.
        url = (f"{config.PLATEGA_BASE_URL}/transaction/process" if method
               else f"{config.PLATEGA_BASE_URL}/v2/transaction/process")
        try:
            _check_configured()
        except PaymentError as e:
            await _journal_failure("create_payment", url, e, provider=provider)
            raise
        body = {
            "paymentDetails": {
                "amount": round(float(amount), 2),
                "currency": "RUB",
            },
            "description": description or f"Пополнение VPN Imperia UserId:{user_id}",
            "return": config.PLATEGA_RETURN_URL,
            "failedUrl": config.PLATEGA_FAILED_URL,
            "payload": payload or f"user:{user_id}",
            "metadata": {
                "userId": str(user_id),
                "userName": user_name or f"user:{user_id}",
            },
        }
        if method:
            code = method_code_int(method)
            if code is None:
                # Platega нумерует способы; словесный код (формат LAVA) ей не отдать.
                raise PaymentError(
                    "Способ оплаты настроен неверно.", kind="bad_method", side=_SIDE_OURS,
                    hint="код способа у Platega должен быть числом (2=СБП, 11=карта, 13=крипта)",
                    detail=f"method={method.get('id')} code={method.get('code')!r}")
            body["paymentMethod"] = code
    # Прямой путь первым; прокси — только если прошлый сбой поставил метку.
    from core import http_client
    proxy = (await http_client.resolve_proxy()) if await _proxy_mode_on() else ""
    r, exc, took = await _post_create(url, body, proxy=proxy, headers=headers, raw=raw)
    if exc is not None and proxy:
        # прокси-нода сама не тянет → помечаем её, пул возьмёт другую; метку НЕ снимаем
        # (прямой путь всё равно закрыт), следующий запрос пойдёт через другую ноду.
        from stores import proxy_pool
        if proxy_pool.is_proxy_failure(exc):
            await proxy_pool.mark_bad(proxy, f"{prov_label}: {type(exc).__name__}")
    elif exc is not None and not proxy and should_retry_via_proxy(exc):
        # ПЕРВЫЙ сетевой сбой по прямому пути → сразу пробуем через прокси-ноду и
        # запоминаем это на PAYMENT_PROXY_STICKY_MIN (клиент получает ссылку сразу).
        alt = await http_client.resolve_proxy()
        if alt:
            log.warning("%s: прямой путь не отвечает (%s) — пробую через прокси %s",
                        prov_label, type(exc).__name__, alt.split('@')[-1])
            r2, exc2, took2 = await _post_create(url, body, proxy=alt,
                                                 headers=headers, raw=raw)
            if exc2 is None:
                await _set_proxy_mode(True)
                r, exc, took, proxy = r2, None, took2, alt
            else:
                from stores import proxy_pool
                if proxy_pool.is_proxy_failure(exc2):
                    await proxy_pool.mark_bad(alt, f"{prov_label}: {type(exc2).__name__}")
    if exc is not None:
        e = exc
        # тип + repr: у таймаутов httpx str(e) пустой → по старому логу было не понять причину
        log.warning("%s create_payment network error: %s %r через %.1f с (%s%s)",
                    prov_label, type(e).__name__, e, took, url,
                    " через прокси" if proxy else "")
        kind, side, hint = classify_network_error(e, provider)
        err = PaymentError("Платёжный сервис временно недоступен.", kind=kind, side=side,
                           hint=hint, detail=f"{type(e).__name__} через {took:.1f} с"
                                             + (" (через прокси)" if proxy else ""))
        await _journal_failure("create_payment", url, err,
                               {"error": repr(e)[:300], "elapsed_s": round(took, 1),
                                "via_proxy": bool(proxy)}, provider=provider)
        raise err from e
    if not proxy:
        await _set_proxy_mode(False)        # прямой путь жив → метку снимаем
    if r.status_code != 200:
        kind, side, hint = classify_http_failure(r.status_code, provider)
        if r.status_code == 401:
            log.error("%s 401: проверьте ключи (%s)", prov_label,
                      "LAVA_SECRET_KEY/LAVA_SHOP_ID" if provider == "lava"
                      else "X-MerchantId / X-Secret")
            msg = "Платёжная система отклонила запрос (auth)."
        else:
            log.error("%s create_payment %s: %s", prov_label, r.status_code, r.text[:300])
            msg = f"Ошибка платёжного сервиса (HTTP {r.status_code})."
        err = PaymentError(msg, kind=kind, side=side, hint=hint, detail=f"HTTP {r.status_code}")
        await _journal_failure("create_payment", url, err, {"body": (r.text or "")[:300]},
                               provider=provider)
        raise err
    try:
        data = r.json()
    except ValueError as e:
        err = PaymentError("Платёжный сервис вернул некорректный ответ.", kind="bad_response",
                           side=_SIDE_THEIRS, hint=f"{prov_label} вернула не-JSON ответ",
                           detail="некорректный ответ (не JSON)")
        await _journal_failure("create_payment", url, err, {"body": (r.text or "")[:300]},
                               provider=provider)
        raise err from e
    # Ответ с методом (`/transaction/process`) называет ссылку `redirect`, без
    # метода (`/v2/...`) — `url`. Нормализуем, чтобы вызывающий код (бот/ЛК/INSERT
    # в payments) работал одинаково; в логе ошибки — КЛЮЧИ ответа, иначе при смене
    # формата провайдером непонятно, что именно приехало.
    if provider == "lava" and isinstance(data.get("data"), dict):
        data = data["data"]          # LAVA всегда отвечает обёрткой {data, status}
    tx = data.get("transactionId") or data.get("id")
    link = data.get("url") or data.get("redirect") or data.get("paymentUrl")
    if not tx or not link:
        err = PaymentError("Платёжный сервис не вернул ссылку оплаты.", kind="bad_response",
                           side=_SIDE_THEIRS,
                           hint=f"в ответе нет transactionId/url (ключи: {sorted(data)[:12]})",
                           detail="нет ссылки оплаты в ответе")
        await _journal_failure("create_payment", url, err, {"body": json.dumps(data)[:300]},
                               provider=provider)
        raise err
    data["transactionId"], data["url"] = tx, link
    if order_id:
        data["orderId"] = order_id   # наш id счёта (LAVA) — кладём в meta платежа
    return data


async def _lava_invoice_status(invoice_id: str, order_id: str = "") -> dict[str, Any]:
    """Статус счёта LAVA — `POST /business/invoice/status` (подпись как у create)."""
    _check_lava_configured()
    url = f"{config.LAVA_BASE_URL}/business/invoice/status"
    raw = lava_body_text(lava_status_payload(
        shop_id=config.LAVA_SHOP_ID or "", invoice_id=invoice_id, order_id=order_id))
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "Signature": lava_sign(raw, config.LAVA_SECRET_KEY)}
    try:
        from core import http_client
        client = await http_client.get_external_client()
        r = await client.post(url, headers=headers, content=raw.encode("utf-8"), timeout=15.0)
    except httpx.HTTPError as e:
        # без журнала (зовётся и реконсайлером — не спамим), только лог с типом
        log.warning("LAVA invoice/status network error: %s %r (%s)", type(e).__name__, e, url)
        raise PaymentError("Платёжный сервис временно недоступен.") from e
    if r.status_code == 404:
        raise PaymentError("Транзакция не найдена у провайдера.")
    if r.status_code != 200:
        log.warning("LAVA invoice/status %s: %s", r.status_code, r.text[:300])
        raise PaymentError(f"Ошибка платёжного сервиса (HTTP {r.status_code}).")
    try:
        return lava_status_data(r.json())
    except ValueError as e:
        raise PaymentError("Платёжный сервис вернул некорректный ответ.") from e


async def get_transaction(transaction_id: str, *, provider: str = "platega",
                          order_id: str = "") -> dict[str, Any]:
    """Статус платежа У ПРОВАЙДЕРА (ветвится по `payments.provider`).

    ⚠️ Раньше функция ВСЕГДА ходила в Platega, поэтому для платежа LAVA и
    кнопка «Проверить», и авто-реконсайл получали 404 → «Транзакция не найдена»,
    а истёкший счёт оставался у нас pending (боевой случай ноя-2026).
    Статус трактуй через `map_any_status(provider, …)` — таблицы разные.
    """
    if (provider or "").strip().lower() == "lava":
        return await _lava_invoice_status(transaction_id, order_id)
    _check_configured()
    url = f"{config.PLATEGA_BASE_URL}/transaction/{transaction_id}"
    try:
        from core import http_client

        client = await http_client.get_external_client()
        r = await client.get(url, headers=_headers(), timeout=15.0)
    except httpx.HTTPError as e:
        # без журнала (зовётся и реконсайлером — не спамим), только лог с типом
        log.warning("Platega get_transaction network error: %s %r (%s)", type(e).__name__, e, url)
        raise PaymentError("Платёжный сервис временно недоступен.") from e
    if r.status_code == 404:
        raise PaymentError("Транзакция не найдена у провайдера.")
    if r.status_code != 200:
        raise PaymentError(f"Ошибка платёжного сервиса (HTTP {r.status_code}).")
    return r.json()


async def apply_payment_status(conn, payment_row, our_status: str, raw_data: dict) -> str:
    """Применяет статус из Platega к нашему payment'у атомарно.
    Возвращает финальный статус или 'noop' если запись уже была не-pending.
    Эту же логику переиспользуют webhook и ручной admin-sync — чтобы
    эффект (начисление баланса, реферальный бонус) был одинаковым.

    Sprint 1.C: блокировки берутся ДО изменения payments.status,
    чтобы исключить двойную credit при параллельном webhook + admin-sync.
    Если есть inviter — берём lock на двух юзеров в порядке возрастания
    user_id (deadlock-safe).

    Platega Disputed (ноя-2026): спор фиксируем ОТДЕЛЬНОЙ колонкой disputed_at,
    НЕ меняя status и НЕ трогая баланс. Обрабатываем ДО guard'а на pending, чтобы
    ловить спор и по pending (решится в Confirmed → штатное первое начисление), и
    по confirmed (status остаётся confirmed → возврат в Confirmed = noop, не
    задваиваем). Идемпотентно. Эту же функцию зовёт и реконсайлер.
    """
    # Спор по платежу — пометка, без изменения статуса/баланса (идемпотентно).
    if our_status == STATUS_DISPUTED:
        await conn.execute(
            """UPDATE payments
                  SET disputed_at = NOW(),
                      meta = COALESCE(meta, '{}'::jsonb) || $2::jsonb
                WHERE id = $1""",
            payment_row["id"], json.dumps(raw_data),
        )
        metrics.payments_total.labels(provider="platega", status="disputed").inc()
        return STATUS_DISPUTED
    # Разрешение спора в пользу мерчанта (возврат в Confirmed) — снимаем «заморозку».
    # Баланс НЕ трогаем (он уже был начислен при первом Confirmed). Идемпотентно,
    # на платеже без спора затрагивает 0 строк.
    if our_status == STATUS_CONFIRMED:
        await conn.execute(
            "UPDATE payments SET disputed_at = NULL "
            "WHERE id = $1 AND disputed_at IS NOT NULL",
            payment_row["id"],
        )
    if payment_row["status"] != "pending":
        return "noop"
    user_id = payment_row["user_id"]
    async with conn.transaction():
        # Lock получаем перед UPDATE payments + balance ops. Если в этот момент
        # параллельный webhook уже взял lock — мы ждём; после его commit
        # перечитываем status payments ниже и ловим noop через check на
        # 'pending'.
        inviter = None
        if our_status == STATUS_CONFIRMED:
            inviter = await conn.fetchval(
                "SELECT invited_by FROM users WHERE user_id = $1", user_id,
            )
        if inviter:
            await db.lock_two_users(conn, user_id, int(inviter))
        else:
            await db.lock_user(conn, user_id)

        # Повторная проверка status под lock'ом — между read в caller'е и
        # acquire lock параллельная транзакция могла его уже обновить.
        cur_status = await conn.fetchval(
            "SELECT status FROM payments WHERE id = $1", payment_row["id"],
        )
        if cur_status != "pending":
            return "noop"

        await conn.execute(
            """UPDATE payments SET status = $1, completed_at = NOW(),
                                   meta = COALESCE(meta, '{}'::jsonb) || $2::jsonb
               WHERE id = $3""",
            our_status, json.dumps(raw_data), payment_row["id"],
        )
        # credits_balance: начисляем только при первом pending→confirmed (здесь
        # cur_status уже проверен == 'pending'). Повторный Confirmed → noop выше.
        if credits_balance(cur_status, our_status):
            await users_store.add_balance(
                conn, user_id, float(payment_row["amount"]),
                "Пополнение баланса",
                f"Platega tx {payment_row['provider_payment_id'][:8]}",
                is_bonus=False,
            )
            # Sprint 1.D.1: метрики платежа.
            metrics.payments_total.labels(provider="platega", status="confirmed").inc()
            metrics.payments_amount_total.labels(provider="platega").inc(
                float(payment_row["amount"])
            )
            # REG-043 / REG-045: общий helper для рефералки на пополнение.
            # Logика идентична между Platega webhook и admin-topup —
            # вынесена в users_store. PROMO=True: helper вернёт пустой
            # результат (CPA за first_device выдаётся в device_service).
            ref_result = await users_store.apply_topup_referral_rewards(
                conn,
                referral_user_id=int(user_id),
                amount=float(payment_row["amount"]),
                payment_ref=str(payment_row["provider_payment_id"]),
            )
            if ref_result["cpa_topup_granted"]:
                metrics.bonuses_granted_total.labels(
                    type="referral_cpa_topup",
                ).inc()
            if ref_result["revshare_amount"] > 0:
                metrics.bonuses_granted_total.labels(
                    type="referral_revshare",
                ).inc()
        elif our_status == STATUS_CANCELED:
            metrics.payments_total.labels(provider="platega", status="canceled").inc()
        elif our_status == STATUS_CHARGEBACKED:
            metrics.payments_total.labels(provider="platega", status="chargebacked").inc()

    # П.2: чек юзеру в TG/email после успешного пополнения. Вне транзакции —
    # сетевой вызов не должен блокировать commit платежа. Дедуплицируется
    # через notification_log (UNIQUE на provider_payment_id), поэтому
    # повторный webhook не отправит второй чек.
    if our_status == STATUS_CONFIRMED:
        try:
            from stores import notifications

            new_balance = await conn.fetchval(
                "SELECT (balance_main + balance_bonus)::float8 FROM users WHERE user_id = $1",
                user_id,
            ) or 0.0
            await notifications.notify_payment_received(
                user_id,
                amount=float(payment_row["amount"]),
                new_balance=float(new_balance),
                payment_ref=str(payment_row["provider_payment_id"]),
            )
        except Exception as e:
            log.warning("notify_payment_received fail (user=%s, tx=%s): %s",
                        user_id, payment_row["provider_payment_id"], e)
        # REG-043 / REG-045: уведомления инвайтеру вне tx. PROMO=True
        # вернёт пустой ref_result (CPA за first_device уже отправилось
        # из device_service.add_device, RevShare отключён).
        if ref_result["inviter_id"]:
            try:
                from stores import notifications

                display_name = ref_result.get("display_name", "")
                if ref_result["cpa_topup_granted"]:
                    await notifications.notify_ref_cpa(
                        ref_result["inviter_id"], int(user_id),
                        kind="first_topup",
                        amount=ref_result["cpa_topup_amount"],
                        display_name=display_name,
                    )
                elif ref_result["activation_notify"]:
                    await notifications.notify_ref_activated(
                        ref_result["inviter_id"], int(user_id),
                        display_name=display_name,
                    )
                if ref_result["revshare_amount"] > 0:
                    await notifications.notify_ref_revshare(
                        ref_result["inviter_id"], int(user_id),
                        amount=ref_result["revshare_amount"],
                        percent=ref_result["revshare_percent"],
                        payment_ref=str(payment_row["provider_payment_id"]),
                        display_name=display_name,
                    )
            except Exception as e:
                log.warning("ref notification fail (inviter=%s, ref=%s, event=topup): %s",
                            ref_result["inviter_id"], user_id, e)
    return our_status


def verify_callback_headers(headers: dict[str, str]) -> bool:
    """Platega шлёт X-MerchantId и X-Secret в заголовках callback — это и есть
    наша «подпись». Сравниваем константно, чтобы не утечь по timing."""
    if not is_configured():
        return False
    incoming_merchant = (headers.get("x-merchantid") or headers.get("X-MerchantId") or "").strip()
    incoming_secret = (headers.get("x-secret") or headers.get("X-Secret") or "").strip()
    # constant-time сравнение
    import hmac as _hmac
    return (
        _hmac.compare_digest(incoming_merchant, config.PLATEGA_MERCHANT_ID or "")
        and _hmac.compare_digest(incoming_secret, config.PLATEGA_API_KEY or "")
    )
