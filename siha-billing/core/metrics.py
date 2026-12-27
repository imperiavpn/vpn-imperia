"""Прикладные метрики SihaVPN для Prometheus / VictoriaMetrics.

Sprint 1.D.1: общий модуль определяет все Counter/Gauge/Histogram, которые
шарятся между всеми сервисами (sihaweb, sihaadmin, sihabot, sihaworker).

Использование из кода:
    from core import metrics

    metrics.users_registered_total.labels(source="email").inc()
    metrics.devices_added_total.labels(plan_id=str(plan_id)).inc()

Экспозиция:
  - sihaweb (multi-worker): /metrics endpoint через FastAPI с
    multiprocess-режимом prometheus_client (см. PROMETHEUS_MULTIPROC_DIR).
  - sihaadmin (single worker): /metrics endpoint в самом FastAPI.
  - sihabot, sihaworker: отдельный HTTP-сервер (prometheus_client.start_http_server)
    на портах METRICS_PORT_BOT / METRICS_PORT_WORKER_BASE+%i.

VictoriaMetrics scrape config (Sprint 1.D.3) знает про эти endpoint'ы.
"""

import asyncio
import logging
import os
import time

from prometheus_client import Counter, Gauge, Histogram

log = logging.getLogger("metrics")

# ──────────── HTTP — авто из prometheus-fastapi-instrumentator ────────────
# http_requests_total{method,handler,status} — Counter
# http_request_duration_seconds{method,handler,status} — Histogram
# (определяются автоматически при instrument'е, здесь не повторяем)


# ──────────── Бизнес: пользователи и регистрации ────────────
users_registered_total = Counter(
    "sihavpn_users_registered_total",
    "Количество регистраций (creation новых юзеров).",
    ["source"],   # tg | email | tg_link
)

login_attempts_total = Counter(
    "sihavpn_login_attempts_total",
    "Попытки входа.",
    ["source", "result"],   # source: email|admin   result: ok|wrong_password|not_verified|rate_limited
)

verify_attempts_total = Counter(
    "sihavpn_verify_attempts_total",
    "Попытки ввода email-кода подтверждения.",
    ["result"],   # ok | wrong | expired | invalidated_bruteforce
)


# ──────────── Бизнес: устройства ────────────
devices_added_total = Counter(
    "sihavpn_devices_added_total",
    "Добавлено устройств.",
    ["plan_id"],
)

devices_deleted_total = Counter(
    "sihavpn_devices_deleted_total",
    "Удалено устройств.",
)

devices_key_rotated_total = Counter(
    "sihavpn_devices_key_rotated_total",
    "Сколько раз сменили ключ устройства (update_uuid).",
)

devices_plan_changed_total = Counter(
    "sihavpn_devices_plan_changed_total",
    "Смены тарифа устройства.",
    ["old_plan_id", "new_plan_id"],
)

# Беклог 8.3: rebalance по Smart Routing (add на новые + remove со старых
# серверов при изменении резолва пула). Actor = 'nightly' | 'admin' | 'api'.
devices_rebalanced_total = Counter(
    "sihavpn_devices_rebalanced_total",
    "Устройства переназначены между серверами (add/remove diff).",
    ["actor"],
)


# ──────────── Бизнес: подписки (snapshot Gauge, обновляются периодически) ────────────
subscriptions_active_users = Gauge(
    "sihavpn_subscriptions_active_users",
    "Количество юзеров с balance > 0 и хотя бы 1 устройством (активная "
    "подписка). Обновляется периодической задачей.",
    multiprocess_mode="livesum",   # для multi-process: сумма live значений
)

devices_total = Gauge(
    "sihavpn_devices_total",
    "Общее число устройств в БД.",
    multiprocess_mode="livesum",
)


# ──────────── Бизнес: финансы ────────────
payments_total = Counter(
    "sihavpn_payments_total",
    "Платежи по провайдерам/статусам.",
    ["provider", "status"],   # provider=platega   status=created|confirmed|canceled|chargebacked
)

payments_amount_total = Counter(
    "sihavpn_payments_amount_rub_total",
    "Сумма платежей (только confirmed) в рублях.",
    ["provider"],
)

refunds_total = Counter(
    "sihavpn_refunds_total",
    "Возвраты: запрошено / одобрено / отклонено.",
    ["action"],   # requested | approved | rejected
)

bonuses_granted_total = Counter(
    "sihavpn_bonuses_granted_total",
    "Выдача бонусов.",
    # REG-043 рефералка v2: добавлены referral_cpa_device / referral_cpa_topup
    # / referral_revshare. Старый label 'referral_first' (legacy first_topup)
    # больше не используется, заменён на referral_cpa_topup.
    ["type"],   # subscribe | email_registration | referral_cpa_device
                # | referral_cpa_topup | referral_revshare
)

balance_total_rub = Gauge(
    "sihavpn_balance_total_rub",
    "Сумма всех балансов юзеров (snapshot, обновляется периодически).",
    ["type"],   # main | bonus
    multiprocess_mode="livesum",
)


# ──────────── Бизнес: rate-limit и брутфорс ────────────
rate_limited_total = Counter(
    "sihavpn_rate_limited_total",
    "Сколько раз отбили запросы по rate-limit.",
    ["endpoint"],   # admin_login | login_ip | login_email | register_ip | verify_ip
)


# ──────────── xray API — внешние вызовы к 3x-ui панелям ────────────
xray_request_duration_seconds = Histogram(
    "sihavpn_xray_request_duration_seconds",
    "Длительность вызовов к 3x-ui панелям.",
    ["server", "op"],   # op: add_client | update_uuid | remove_client | get_links | get_inbounds
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)

xray_request_failures_total = Counter(
    "sihavpn_xray_request_failures_total",
    "Неудачные вызовы к 3x-ui панелям.",
    ["server", "op", "reason"],   # reason: timeout | http_error | parse_error | other
)


# ──────────── /sub endpoint — high traffic ────────────
sub_requests_total = Counter(
    "sihavpn_sub_requests_total",
    "Запросы к /sub/{device_id}.",
    ["status"],   # ok | not_found | locked_too_many_ips | inactive
)

sub_cache_total = Counter(
    "sihavpn_sub_cache_total",
    "Sub cache hits/misses. Sprint 3.C добавит Redis-cache.",
    ["result"],   # hit | miss | refresh
)

sub_hwid_total = Counter(
    "sihavpn_sub_hwid_total",
    "События HWID-привязки на /sub.",
    ["result"],   # bound | mismatch | blocked
)


# ──────────── arq worker — фоновые задачи ────────────
arq_jobs_total = Counter(
    "sihavpn_arq_jobs_total",
    "Выполненные arq-задачи.",
    ["job_name", "result"],   # result: ok | failed | retry
)

arq_job_duration_seconds = Histogram(
    "sihavpn_arq_job_duration_seconds",
    "Время выполнения arq-задач.",
    ["job_name"],
    buckets=(0.1, 0.5, 1.0, 5.0, 10.0, 30.0, 60.0, 300.0),
)


# ──────────── Bot — Telegram события ────────────
bot_updates_total = Counter(
    "sihavpn_bot_updates_total",
    "Telegram update'ы, обработанные ботом.",
    ["type"],   # message | callback_query | inline_query | other
)

bot_actions_total = Counter(
    "sihavpn_bot_actions_total",
    "Действия юзеров в боте (нажатия кнопок и команды).",
    ["action"],   # /start | cabinet | balance | devices | bonus | check_sub_bonus | etc
)


# ──────────── Email отправка ────────────
emails_sent_total = Counter(
    "sihavpn_emails_sent_total",
    "Отправлено писем (verification, и т.д.).",
    ["backend", "result"],   # backend: resend|unisender|smtp   result: ok|fail
)


# ──────────── Хелперы для multiprocess режима ────────────
def init_multiprocess_dir() -> None:
    """Подготовить директорию для multiprocess metrics (для multi-worker uvicorn).

    Если PROMETHEUS_MULTIPROC_DIR задана в env — создаёт директорию.
    Должно вызываться один раз ДО старта воркеров (в master-процессе uvicorn).

    Важно: НЕ чистим .db файлы здесь, потому что если этот хелпер случайно
    вызывается per-worker, мы стерём данные других воркеров. Очистка stale-
    файлов происходит через systemd ExecStartPre (см. dropin metrics.conf).

    Если переменная не задана — модуль работает в single-process режиме.
    """
    mp_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if not mp_dir:
        return
    os.makedirs(mp_dir, exist_ok=True)


def diagnose_state() -> dict:
    """Снимок состояния prometheus_client: multiprocess активен или нет,
    какой ValueClass используется, какие .db файлы лежат в dir.

    Юзается /metrics-debug-эндпоинтом и в startup-логе sihaweb/sihaadmin
    для быстрой диагностики 'почему счётчик не пишется'.

    NB: prometheus_client.MultiProcessValue — это factory-функция, она
    возвращает inner-класс с __name__ == "MmapedValue". То есть наличие
    атрибута _multiprocess=True (или имя MmapedValue) означает что
    multiprocess АКТИВЕН.
    """
    import prometheus_client.values as pv

    mp_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    vc_name = pv.ValueClass.__name__
    state = {
        "PROMETHEUS_MULTIPROC_DIR": mp_dir,
        "ValueClass": vc_name,
        "multiprocess_active": bool(
            getattr(pv.ValueClass, "_multiprocess", False)
            or vc_name == "MmapedValue"
        ),
        "pid": os.getpid(),
    }
    if mp_dir and os.path.isdir(mp_dir):
        files = sorted(os.listdir(mp_dir))
        state["db_files"] = files
        state["db_files_count"] = len(files)
        # Группируем по типу для быстрой диагностики
        by_type: dict[str, int] = {}
        for f in files:
            prefix = f.split("_", 1)[0]
            by_type[prefix] = by_type.get(prefix, 0) + 1
        state["db_by_type"] = by_type
    return state


def mark_process_dead(pid: int | None = None) -> None:
    """Сообщить prometheus_client, что процесс умер — удаляет его gauge-файлы.

    Counter/histogram-файлы намеренно ОСТАЮТСЯ (иначе счётчики обнулялись бы
    при каждом рестарте воркера), а `gauge_*_<pid>.db` после смерти процесса —
    чистый мусор. Раньше эта функция не вызывалась нигде, поэтому каталог
    `PROMETHEUS_MULTIPROC_DIR` рос монотонно по числу PID'ов, а `/metrics`
    mmap'ит и агрегирует ВСЕ файлы каталога → ответ деградировал с каждым
    деплоем/крашем воркера. Вызывается из lifespan-shutdown. Fail-soft.
    """
    if not os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        return
    try:
        from prometheus_client import multiprocess

        multiprocess.mark_process_dead(pid if pid is not None else os.getpid())
    except Exception as e:  # noqa: BLE001 — уборка метрик не должна ломать shutdown
        log.warning("mark_process_dead fail: %s", e)


def wipe_multiproc_dir() -> int:
    """Удалить ВСЕ .db файлы multiprocess-каталога. Возвращает число удалённых.

    Вызывать ТОЛЬКО когда останавливается всё приложение (systemd ExecStartPre
    мастер-юнита), НЕ из воркера: иначе затрём данные живых соседей. Раньше
    очистка держалась на drop-in'е вне репозитория — теперь она воспроизводима:
        python -m core.metrics --wipe
    """
    mp_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if not mp_dir or not os.path.isdir(mp_dir):
        return 0
    removed = 0
    for name in os.listdir(mp_dir):
        if not name.endswith(".db"):
            continue
        try:
            os.unlink(os.path.join(mp_dir, name))
            removed += 1
        except OSError:
            pass
    return removed


def metrics_access_allowed(client_ip: str) -> bool:
    """Разрешён ли доступ к /metrics с этого IP. Чистая функция (тест = бой).

    Пустой allowlist (`METRICS_ALLOW_IPS`) = проверка ВЫКЛЮЧЕНА. Это осознанный
    дефолт: включи его принудительно — и существующий scrape отвалится сразу
    после деплоя. Прод-рекомендация — перечислить IP scraper'а и закрыть
    /metrics на nginx (см. deploy/nginx_audit.conf.example).
    """
    from core import config

    allow = getattr(config, "METRICS_ALLOW_IPS", None) or []
    if not allow:
        return True
    return (client_ip or "") in set(allow)


# Кэш последнего ответа /metrics: (monotonic_ts, body, content_type).
_METRICS_CACHE: tuple[float, bytes, str] | None = None
# Создаётся лениво: на этапе импорта event loop'а ещё нет.
_METRICS_LOCK: "asyncio.Lock | None" = None


async def metrics_response_body_cached() -> tuple[bytes, str]:
    """Неблокирующая и кэшированная сборка ответа /metrics.

    Две проблемы прежнего пути:
      • в multiprocess-режиме агрегация mmap'ит ВСЕ .db файлы каталога, а
        вызывалась СИНХРОННО из корутины → блокировка однопоточного event loop
        на десятки-сотни мс, растущая с числом файлов. В `sihaweb` это
        блокировало `/sub` и кабинет, а scrape начинал таймаутиться — мониторинг
        слепнул именно под нагрузкой;
      • эндпоинт без аутентификации → дешёвый GET превращался в дорогую
        блокирующую агрегацию (amplification-DoS).

    Теперь агрегация уходит в отдельный поток, а результат кэшируется на
    `METRICS_CACHE_TTL_SEC` (scrape раз в 15-30с всё равно получает свежие
    данные). 0 = не кэшировать (прежнее поведение).
    """
    global _METRICS_CACHE, _METRICS_LOCK

    from core import config

    ttl = float(getattr(config, "METRICS_CACHE_TTL_SEC", 0) or 0)
    if ttl > 0 and _METRICS_CACHE is not None:
        if (time.monotonic() - _METRICS_CACHE[0]) < ttl:
            return _METRICS_CACHE[1], _METRICS_CACHE[2]
    # Лок против thundering herd: без него пачка одновременных scrape'ов (или
    # спам по эндпоинту) запускала бы N параллельных дорогих агрегаций.
    if _METRICS_LOCK is None:
        _METRICS_LOCK = asyncio.Lock()
    async with _METRICS_LOCK:
        # Повторная проверка под локом: пока ждали, сосед мог обновить кэш.
        if ttl > 0 and _METRICS_CACHE is not None:
            if (time.monotonic() - _METRICS_CACHE[0]) < ttl:
                return _METRICS_CACHE[1], _METRICS_CACHE[2]
        body, content_type = await asyncio.to_thread(metrics_response_body)
        _METRICS_CACHE = (time.monotonic(), body, content_type)
        return body, content_type


def metrics_response_body() -> tuple[bytes, str]:
    """Возвращает (body, content_type) для эндпоинта /metrics.

    Поддерживает multiprocess режим: если PROMETHEUS_MULTIPROC_DIR задана,
    собирает агрегированные метрики из всех worker-процессов.
    """
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        CollectorRegistry,
        generate_latest,
    )

    mp_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if mp_dir:
        from prometheus_client import multiprocess

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry), CONTENT_TYPE_LATEST

    # Single-process: дефолтный registry
    from prometheus_client import REGISTRY
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


if __name__ == "__main__":       # pragma: no cover — служебная CLI
    # `python -m core.metrics --wipe` — очистка multiprocess-каталога для
    # systemd ExecStartPre мастер-юнита (см. wipe_multiproc_dir).
    import sys

    if "--wipe" in sys.argv:
        print(f"prometheus multiproc dir: удалено файлов: {wipe_multiproc_dir()}")
    else:
        print(diagnose_state())
