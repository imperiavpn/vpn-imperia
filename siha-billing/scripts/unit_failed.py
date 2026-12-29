"""unit_failed.py — алерт владельцу, когда systemd-юнит УПАЛ, и «снова работает», когда починился.

Зачем: ночные юниты (гео, cleanup, bypass, bonus, autodelete, нуджи) падают
МОЛЧА — узнать можно только залезая в journalctl. Боевой случай дек-2026:
sihageo-update падал каждую ночь полтора месяца (в drop-in была прописана
прокси-нода, которой давно нет), гео-базы протухли на 45 дней, и никто этого
не видел.

Как подключается — ОДИН шаблонный юнит на ВСЕ задачи (не плодим по алерту на
каждую): в самой задаче прописывается

    [Unit]
    OnFailure=sihaalert@%n.service
    OnSuccess=sihaalert@%n.service

systemd сам запустит `sihaalert@<имя-задачи>.service`, а тот зовёт этот скрипт.
Имя юнита приходит первым аргументом, упал он или нет — спрашиваем у systemd
(`Result=`), а не у самого systemd-события.

⚠️ `OnSuccess=` вешаем ТОЛЬКО на разовые задачи (`Type=oneshot` по таймеру).
У долгоживущего сервиса (sihaweb/sihabot/sihaworker@) он сработает на каждой
штатной остановке — там он не нужен.

Молчим, пока нечего сказать: успешный прогон задачи, которая и не падала, НЕ
шлёт ничего и даже не поднимает конфиг с Telegram-клиентом (иначе каждый ночной
прогон стоил бы лишних секунд CPU). Состояние сбоя — файл на диске (одна задача
= один файл), чтобы «восстановлено» пережило перезагрузку.

Проверить доставку (юнита `test.service` нет → systemd скажет
`LoadState=not-found`, и придёт сообщение «проверка доставки»):
    sudo systemctl start sihaalert@test.service

⚠️ Именно по `LoadState`, а не по `Result`: у НЕсуществующего юнита systemd
отдаёт `Result=success` (дефолт свойства), и проверка молча не слала ничего.
"""

from __future__ import annotations

from datetime import UTC
import asyncio
import html
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("unit_failed")

_LOG_LINES = 12          # хвост журнала в сообщении
_MAX_LINE = 160          # обрезаем длинные строки (TG-лимит 4096 на сообщение)

# Состояние «задача сейчас в сбое»: один файл на задачу. Переживает рестарт и
# перезагрузку — иначе после ребута «снова работает» не с чем было бы сравнить.
_STATE_DIR = Path(os.environ.get("UNIT_ALERT_STATE_DIR", "/var/lib/siha/unit-alerts"))


def format_unit_failure(unit: str, result: str, log_tail: list[str]) -> str:
    """HTML-текст алерта. ЧИСТАЯ (тест=бой).

    `unit` — имя упавшего юнита, `result` — systemd Result= (exit-code,
    timeout, signal…), `log_tail` — последние строки его журнала.
    Строки журнала ЭКРАНИРУЮТСЯ: туда попадает вывод чужих программ."""
    name = html.escape((unit or "неизвестный юнит").strip())
    head = f"🚨 <b>Задача упала: {name}</b>"
    if (result or "").strip():
        head += f"\nПричина systemd: <code>{html.escape(result.strip())}</code>"
    lines = [ln.strip() for ln in (log_tail or []) if ln and ln.strip()]
    lines = lines[-_LOG_LINES:]
    if not lines:
        return head + "\n\nЖурнал пуст — смотри <code>journalctl</code>."
    body = "\n".join(html.escape(ln[:_MAX_LINE]) for ln in lines)
    return f"{head}\n\n<pre>{body}</pre>"


def format_unit_recovered(unit: str, since_ts: float, fails: int,
                          now_ts: float) -> str:
    """HTML-текст «задача снова работает». ЧИСТАЯ (тест=бой).

    Время печатаем локальное: ОС мастера живёт по МСК (см. CLAUDE.md «Время»)."""
    from stores.payment_alerts import fmt_duration      # один формат длительности на проект

    name = html.escape((unit or "неизвестный юнит").strip())
    when = datetime.fromtimestamp(since_ts, tz=UTC).strftime("%d.%m %H:%M UTC") if since_ts else "?"
    out = f"✅ <b>Задача снова работает: {name}</b>"
    if since_ts:
        out += f"\nСбой длился {fmt_duration(now_ts - since_ts)} (с {when})"
        out += f", падала раз: {int(fails)}." if int(fails) > 1 else "."
    return out


def format_unit_probe(unit: str) -> str:
    """HTML-текст «проверка доставки». ЧИСТАЯ (тест=бой).

    Шлётся, когда алерт запустили на НЕсуществующем юните — так бывает только
    руками (systemd сам по несуществующей задаче ничего не запускает)."""
    name = html.escape((unit or "test.service").strip())
    return ("🧪 <b>Проверка доставки алертов</b>\n"
            f"Юнита <code>{name}</code> в системе нет — значит алерт запустили "
            "руками. Доставка работает.")


def is_probe(load_state: str) -> bool:
    """ЧИСТАЯ: systemd не знает такого юнита → это ручная проверка доставки.

    Нужна потому, что `Result=` у НЕсуществующего юнита systemd отдаёт как
    `success` (дефолт свойства), и проверка доставки молча не слала ничего."""
    return (load_state or "").strip().lower() in ("not-found", "bad-setting", "error")


def next_state(prev: dict | None, now_ts: float) -> dict:
    """ЧИСТАЯ: состояние после ОЧЕРЕДНОГО падения.

    `since` — когда сбой НАЧАЛСЯ (не трогаем при повторах), `fails` — сколько
    раз подряд упала с тех пор."""
    since = 0.0
    fails = 0
    if isinstance(prev, dict):
        try:
            since = float(prev.get("since") or 0)
        except (TypeError, ValueError):
            since = 0.0
        try:
            fails = int(prev.get("fails") or 0)
        except (TypeError, ValueError):
            fails = 0
    if since <= 0:
        since = float(now_ts)
    return {"since": since, "fails": max(0, fails) + 1}


def _state_file(unit: str) -> Path:
    """Имя файла состояния: в имени юнита бывают @ и %, чистим до безопасного."""
    safe = re.sub(r"[^A-Za-z0-9_.@-]", "_", (unit or "unknown").strip())[:120]
    return _STATE_DIR / (safe or "unknown")


def read_state(unit: str) -> dict | None:
    try:
        raw = _state_file(unit).read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_state(unit: str, state: dict) -> None:
    try:
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        _state_file(unit).write_text(json.dumps(state), encoding="utf-8")
    except OSError as e:                         # noqa: BLE001 — алерт важнее учёта
        log.warning("не записал состояние %s: %s", unit, e)


def clear_state(unit: str) -> None:
    try:
        _state_file(unit).unlink()
    except OSError:
        pass


def _props(unit: str) -> dict[str, str]:
    """`systemctl show` без --value: порядок свойств systemd выбирает сам,
    поэтому парсим KEY=value, а не полагаемся на порядок строк."""
    out = _run(["systemctl", "show", "-p", "Result", "-p", "LoadState", unit])
    props: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    return props


def _run(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return (r.stdout or "").strip()
    except Exception as e:                       # noqa: BLE001 — алерт важнее
        log.warning("не выполнил %s: %s", cmd[0], e)
        return ""


async def main() -> int:
    unit = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
    if not unit:
        print("usage: python -m scripts.unit_failed <unit-name>", file=sys.stderr)
        return 2

    props = _props(unit)
    result = props.get("Result", "")
    probe = is_probe(props.get("LoadState", ""))
    succeeded = not probe and result.strip().lower() == "success"
    prev = read_state(unit)
    now = time.time()

    if succeeded and not prev:
        # Обычный успешный прогон задачи, которая и не падала — сказать нечего.
        # Выходим ДО импорта config/notifications: иначе каждый ночной прогон
        # поднимал бы Redis + Telegram-клиент впустую.
        return 0

    if probe:
        pass                              # проверка доставки — состояние не трогаем
    elif succeeded:
        clear_state(unit)
    else:
        write_state(unit, next_state(prev, now))

    from core import config
    from stores import notifications

    if not getattr(config, "UNIT_FAIL_ALERT_ENABLED", True):
        log.info("UNIT_FAIL_ALERT_ENABLED=false — алерт по %s не шлю", unit)
        return 0

    if probe:
        text = format_unit_probe(unit)
        what = "проверка доставки"
    elif succeeded:
        text = format_unit_recovered(unit, float(prev.get("since") or 0),
                                     int(prev.get("fails") or 1), now)
        what = "восстановление"
    else:
        tail = _run(["journalctl", "-u", unit, "-n", str(_LOG_LINES),
                     "--no-pager", "-o", "cat"]).splitlines()
        text = format_unit_failure(unit, result, tail)
        what = "алерт"

    topic = int(getattr(config, "ALERTS_TOPIC_CRIT", 0) or 0)
    ok = await notifications.notify_admin_alert(text, thread_id=topic)
    log.info("%s по %s: %s", what, unit, "отправлен" if ok else "НЕ отправлен")
    return 0            # никогда не каскадим: алерт не должен падать сам


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as e:                       # noqa: BLE001
        log.error("unit_failed: %s: %s", type(e).__name__, e)
        sys.exit(0)
