"""П.12 v2: Anti-share — kick вместо бана, IP-alibi + grace period.

**v1 → v2 переработка:**
  • Раньше: любой email на ≥2 серверах → bulkDisable на всех → юзер
    приходит в саппорт, админ разбирается. Слишком агрессивно: смена сети
    (Wi-Fi ↔ 4G ↔ мобильный интернет) → xray сохраняет старую сессию как
    ghost на 30-60 сек → срабатывает false-positive.
  • v2 три этапа защиты:
      1. **IP-alibi:** если один и тот же email висит на нескольких серверах
         но source IP идентичный (тот же роутер / устройство) — это НЕ
         шеринг, скипаем. IP берётся из /panel/api/clients/onlines
         (некоторые версии 3x-ui это отдают, некоторые нет — degrade gracefully).
      2. **Grace period:** запоминаем нарушение в модульном dict'е, ждём
         REQUIRED_CONFIRMATIONS подряд-тиков крона (default 2 = ~6 мин
         при 3-минутном шаге). Ghost-сессии пропадают за 1-2 тика, только
         реальный шеринг остаётся стабильным.
      3. **Kick, not ban:** bulkDisable → asyncio.sleep(5) → bulkEnable.
         Все текущие подключения по этому email рвутся, приложения переподключаются;
         два реальных клиента будут выбивать друг друга,
         честный юзер после переподключения просто продолжит работать.

Запуск: arq cron `enforce_anti_share` каждые 3 минуты.
"""

import asyncio
import logging
import time
from collections import defaultdict

from core import db

from stores import server_store

from panel import xray_api


log = logging.getLogger("anti_share")


# ────────────── Параметры ──────────────
# Сколько подряд-тиков нарушение должно быть подтверждено чтобы дёрнуть kick.
# 2 при 3-минутном cron = ~6 мин наблюдения. Меньше — ловим ghost-сессии,
# больше — реальные шерильщики будут дольше работать. Настраивается через env.
_REQUIRED_CONFIRMATIONS_DEFAULT = 2
# Как долго держать pending-запись если нарушение исчезло (juсt in case
# оно вернётся). После этого TTL забываем и следующая встреча стартует
# счётчик с 0.
_PENDING_TTL_SEC = 30 * 60  # 30 минут
# Пауза между bulkDisable и bulkEnable в kick'е — сколько xray хранит
# TCP-сессии клиента после disable. 5 сек — reasonable: клиенты сами
# переподключатся ≤10 сек. Слишком долго — сервис заметно «моргнёт».
_KICK_PAUSE_SEC = 5


def _get_required_confirmations() -> int:
    """Читаем из env, чтобы админ мог тюнить без пересборки. Default = 2."""
    try:
        from core import config

        val = int(getattr(config, "ANTI_SHARE_REQUIRED_CONFIRMATIONS",
                          _REQUIRED_CONFIRMATIONS_DEFAULT))
        return max(1, val)
    except Exception:
        return _REQUIRED_CONFIRMATIONS_DEFAULT


# ────────────── Grace period state ──────────────
# email → {"first_seen": monotonic-ts, "confirmations": N, "last_ips": {sid: ip}}
# module-level: живёт всю жизнь arq-worker процесса. Достаточно для типичного
# use-case когда кроны идут регулярно; рестарт worker'а сбрасывает счётчик,
# нарушителю дадут ещё один grace-period цикл (~6 мин отсрочка), не критично.
_PENDING: dict[str, dict] = {}


def _prune_pending(now: float) -> None:
    """Убираем протухшие записи (нарушение исчезло + TTL)."""
    expired = [e for e, st in _PENDING.items()
               if (now - st.get("last_seen_at", 0)) > _PENDING_TTL_SEC]
    for e in expired:
        _PENDING.pop(e, None)


# ────────────── Ядро логики ──────────────
async def _collect_onlines_per_server() -> dict[int, list[dict]]:
    """Параллельно собираем `[{email, ip}]` со всех активных серверов.
    Возвращает {server_id: [{email, ip}, ...]}."""
    servers = await server_store.get_active_servers()
    if len(servers) < 2:
        return {}
    results = await asyncio.gather(
        *(xray_api.get_onlines(s) for s in servers),
        return_exceptions=True,
    )
    out: dict[int, list[dict]] = {}
    for srv, res in zip(servers, results, strict=False):
        sid = int(srv["id"])
        if isinstance(res, Exception):
            log.warning("onlines %s: %s", srv.get("name"), res)
            continue
        out[sid] = res or []
    return out


def find_violations(onlines_per_server: dict[int, list[dict]]
                    ) -> dict[str, dict[int, str]]:
    """Из snapshot'а онлайнов возвращает подозреваемых:
    {email: {server_id: ip}} — только тех что видны на ≥2 серверах И
    их IP различаются между серверами (IP-alibi). Если IPs идентичны
    (тот же клиент за один NAT/роутер, только зашёл в multi-hop / фейловер),
    считаем это НЕ шерингом.

    IP пустой (панель не отдала) — считаем «нет alibi», подозреваем.
    Если для всех server_ids IP пустой — тоже подозреваем: у нас нет
    доказательств что это один и тот же клиент.
    """
    email_to_sid_ip: dict[str, dict[int, str]] = defaultdict(dict)
    for sid, items in onlines_per_server.items():
        for it in items:
            email = it.get("email")
            if not email:
                continue
            # Если один и тот же email как-то дублируется в списке одного
            # сервера с разными IP — сохраняем первую встречу, остальное
            # игнорируем (внутрисерверная логика 3x-ui — не наша забота).
            if sid not in email_to_sid_ip[email]:
                email_to_sid_ip[email][sid] = it.get("ip") or ""

    violations: dict[str, dict[int, str]] = {}
    for email, sid_to_ip in email_to_sid_ip.items():
        if len(sid_to_ip) < 2:
            continue
        # IP-alibi: если все не-пустые IP идентичны → тот же клиент.
        non_empty = [ip for ip in sid_to_ip.values() if ip]
        if non_empty and all(ip == non_empty[0] for ip in non_empty):
            log.debug("skip %s — IP-alibi: все sid → %s", email, non_empty[0])
            continue
        violations[email] = dict(sid_to_ip)
    return violations


async def _kick_client(email: str) -> tuple[int, list[int]]:
    """Kick sequence: bulkDisable на всех серверах → пауза → bulkEnable.
    Возвращает (accepted, failed_server_ids от enable-фазы).
    Kick, а не бан: пусть все текущие сессии рвутся, честный юзер
    переподключится через 10-20 сек и продолжит работать."""
    emails = [email]
    log.warning("anti-share kick: email=%s → bulkDisable", email)
    await xray_api.bulk_toggle_on_all_servers(emails, enable=False)
    await asyncio.sleep(_KICK_PAUSE_SEC)
    log.info("anti-share kick: email=%s → bulkEnable (после %ss)",
             email, _KICK_PAUSE_SEC)
    accepted, failed = await xray_api.bulk_toggle_on_all_servers(
        emails, enable=True,
    )
    return accepted, failed


async def record_violation(conn, email: str, sid_to_ip: dict[int, str],
                            action: str = "kicked") -> None:
    """Логгирует нарушение в error_log — админ увидит в UI."""
    try:
        from core.error_log import log_error
        details = (f"email={email!r} sid→ip={sid_to_ip} action={action}. "
                   "Kick (bulkDisable+pause+bulkEnable) применён на всех серверах.")
        await log_error(
            "Anti-share: клиент одновременно на нескольких серверах",
            source="anti_share",
            level="warning",
            details=details,
        )
    except Exception as e:
        log.warning("не смог записать violation в error_log: %s", e)


async def enforce_once() -> dict:
    """Один прогон anti-share. Логика:
      1. Собираем onlines со всех серверов (parallel HTTP).
      2. Ищем подозреваемых через find_violations (IP-alibi отсекает роумеров).
      3. Обновляем _PENDING: подозреваемые получают +1 к confirmations.
      4. Те кто был в _PENDING но исчез сейчас — не сбрасываем счётчик
         немедленно, а даём TTL (30 мин), чтобы мигающие ghost'ы
         накапливали confirmations медленнее чем стабильные шерильщики.
      5. Emails с confirmations >= REQUIRED_CONFIRMATIONS → kick.

    Возвращает {suspects, kicked, pending, failed_servers}.
    """
    now = time.monotonic()
    _prune_pending(now)

    per_server = await _collect_onlines_per_server()
    if not per_server:
        return {"suspects": 0, "kicked": 0, "pending": len(_PENDING),
                "failed_servers": []}

    current = find_violations(per_server)
    required = _get_required_confirmations()

    kicked_emails: list[str] = []
    failed: set[int] = set()

    # Обновляем pending и решаем кого kick'нуть.
    for email, sid_to_ip in current.items():
        st = _PENDING.get(email)
        if st is None:
            st = {"first_seen_at": now, "confirmations": 0,
                  "last_seen_at": now, "last_sid_to_ip": {}}
            _PENDING[email] = st
        st["confirmations"] = st.get("confirmations", 0) + 1
        st["last_seen_at"] = now
        st["last_sid_to_ip"] = sid_to_ip

        if st["confirmations"] >= required:
            _, fail_ids = await _kick_client(email)
            for f in fail_ids:
                failed.add(int(f))
            kicked_emails.append(email)
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await record_violation(conn, email, sid_to_ip, action="kicked")
            _PENDING.pop(email, None)
        else:
            log.info("anti-share подозрение: email=%s conf=%s/%s sid_ip=%s",
                     email, st["confirmations"], required, sid_to_ip)

    return {
        "suspects":       len(current),
        "kicked":         len(kicked_emails),
        "pending":        len(_PENDING),
        "failed_servers": sorted(failed),
    }
