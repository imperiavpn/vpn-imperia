# error_log.py — ЖУРНАЛ ОШИБОК В ФАЙЛ (JSON Lines + ротация)
#
# Почему файл, а не БД:
#   • главные ошибки — это «БД/сервер недоступны»; в БД их записать как раз и не выйдет;
#   • никакой нагрузки на PostgreSQL и лишних соединений;
#   • стандартный формат, легко смотреть через `tail -f logs/errors.jsonl`.
#
# Формат: один JSON-объект на строку. При превышении размера файл ротируется
# (errors.jsonl -> errors.jsonl.1, хранится 1 архив).
#
# log_error() НИКОГДА не выбрасывает исключение — запись лога не может уронить сайт.

import os
import json
import threading
import asyncio
import logging
from core.time_utils import UTC, utc_now, parse_instant
from datetime import datetime, timedelta

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
LOG_FILE = os.path.join(LOG_DIR, "errors.jsonl")
BACKUP_FILE = LOG_FILE + ".1"
MAX_BYTES = 5 * 1024 * 1024  # 5 МБ, потом ротация
_TS_FMT = "%d.%m.%Y %H:%M:%S"
_lock = threading.Lock()


def _write(line):
    with _lock:
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > MAX_BYTES:
            os.replace(LOG_FILE, BACKUP_FILE)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def _sanitize_context(context):
    """context → компактный dict строк для кнопки «Подробнее» (email, device_id,
    server_id, версия панели, что отправили, полный ответ панели и т.п.). Значения
    приводим к строке и режем (≤1000 симв), ключей не больше 20 — чтобы одна битая
    запись не раздула файл журнала. Не dict/пусто → None."""
    if not isinstance(context, dict) or not context:
        return None
    out = {}
    for k, v in list(context.items())[:20]:
        if v is None:
            continue
        out[str(k)[:60]] = str(v)[:1000]
    return out or None


async def log_error(message, *, source=None, server_name=None,
                    level="error", details=None, context=None, conn=None):
    """Записать событие в журнал-файл. conn оставлен для совместимости, не используется.

    context — опциональный dict структурных деталей (email/device/server_id/версия
    панели/полный ответ), показывается в админке под кнопкой «Подробнее»."""
    try:
        record = {
            "ts": utc_now().isoformat(),
            "level": (level or "error"),
            "source": source,
            "server_name": server_name,
            "message": str(message)[:1000],
            "details": (str(details)[:3000] if details is not None else None),
            "context": _sanitize_context(context),
        }
        line = json.dumps(record, ensure_ascii=False)
        await asyncio.to_thread(_write, line)
    except Exception as e:
        print(f"⚠️ [error_log] не смог записать лог: {e}")


def _read_file(path):
    out = []
    try:
        if not os.path.exists(path):
            return out
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    raw = record["ts"]
                    if isinstance(raw, str) and len(raw) == 19 and raw[2] == ".":
                        instant = datetime.strptime(raw, _TS_FMT).replace(tzinfo=UTC)
                    else:
                        instant = parse_instant(raw)
                    record["ts"] = instant.isoformat()
                    out.append(record)
                except (ValueError, KeyError, TypeError, OverflowError):
                    logging.getLogger(__name__).warning("Malformed error log record in %s", os.path.basename(path))
    except Exception as e:
        print(f"⚠️ [error_log] не смог прочитать {path}: {e}")
    return out


async def get_recent_errors(*, level=None, limit=300):
    """Последние записи (новые сверху). level=None/'all' — все уровни."""
    records = await asyncio.to_thread(lambda: _read_file(BACKUP_FILE) + _read_file(LOG_FILE))  # старые -> новые
    records.reverse()  # новые сверху
    if level and level != "all":
        records = [r for r in records if r.get("level") == level]
    return records[:limit]


async def count_errors_since(hours=24):
    """Сколько ошибок уровня 'error' за последние N часов (для бейджа)."""
    threshold = utc_now() - timedelta(hours=hours)
    rows = await asyncio.to_thread(lambda: _read_file(BACKUP_FILE) + _read_file(LOG_FILE))
    return sum(r.get("level") == "error" and parse_instant(r["ts"]) >= threshold for r in rows)


async def clear_errors():
    """Удалить файлы журнала вне цикла событий."""
    await asyncio.to_thread(_clear_errors)


def _clear_errors():
    with _lock:
        for p in (LOG_FILE, BACKUP_FILE):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception as e:
                print(f"⚠️ [error_log] не смог удалить {p}: {e}")
