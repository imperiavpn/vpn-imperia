"""HTTP metrics for VPN Imperia."""
import asyncio
import logging
import os
import time

from prometheus_client import Counter

log = logging.getLogger("metrics")
login_attempts_total = Counter(
    "imperia_login_attempts_total",
    "Попытки входа.",
    ["source", "result"],   # source: email|admin   result: ok|wrong_password|not_verified|rate_limited
)
rate_limited_total = Counter(
    "imperia_rate_limited_total",
    "Сколько раз отбили запросы по rate-limit.",
    ["endpoint"],   # admin_login | login_ip | login_email | register_ip | verify_ip
)

emails_sent_total = Counter(
    "imperia_emails_sent_total",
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
