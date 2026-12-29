"""Sprint 4.A.5: периодическая reconcile DB↔xray.

Retry-mesh (Sprint 4.A) ловит ошибки которые ПРОШЛИ через наш код, но
drift возможен в случаях:
  • xray-панель рестартилась пока sihaweb лежал → пропущенные операции
  • админ что-то поправил руками через 3xui UI → расходится с devices
  • DB-операция упала после xray (или наоборот) — half-state

Reconcile раз в 6 часов сканирует все активные панели и enqueue'ит
исправления через xray_retry. Сам ничего не удаляет/не добавляет —
только пишет в pending_ops, отрабатывает обычный retry_xray_ops cron
(каждые 30с).

Источник правды «где клиент ДОЛЖЕН быть» — `devices.assigned_server_ids`
(его пишут add_device и rebalance по resolve_servers_for_plan: прямые
plan_servers + по одному наименее нагруженному серверу из каждого пула).
НЕ «все active-серверы» — тариф/пул ограничивают доступ, балансировщик
выбирает конкретный сервер из пула. Reconcile сверяет панель именно с
этим множеством per-device, а не «каждый клиент на каждом сервере».

Что делается (для каждого active-сервера S):
  • Email на панели нашего формата ({user_short}_{device_short}), но
    нет в БД вовсе → enqueue REMOVE (удалённый клиент).
  • Email в БД, но S ∉ assigned_server_ids (нет доступа к серверу:
    чужой тариф/пул, или клиент остался после rebalance) → enqueue
    REMOVE. Пустой/NULL assigned (legacy/ещё не rebalanced) — НЕ трогаем.
    ИСКЛЮЧЕНИЕ: S — член connection/lifeline-пула тарифа (доп-контейнер,
    провижится на лету в /sub, by design нет в assigned) → НЕ orphan
    (см. `_should_remove_from_server`).
  • Email в БД, S ∈ assigned_server_ids, но на панели нет → enqueue ADD.
  • Drift UUID (есть и там и там, но разные UUID) → НЕ ловим сейчас.
    Требует scan settings.clients[] на каждой панели. Если нужно —
    отдельный sprint.

Safety:
  • Никогда не делает actual HTTP к xray-панелям (только pending_ops).
    Если что-то не так — pending_ops видно в админ-UI, можно отменить.
  • Не трогает emails не нашего формата (созданные вручную в UI панели).
  • Устройства без assigned_server_ids (NULL/пусто) пропускаются целиком —
    ни add, ни remove (иначе снесли бы клиента, чьё назначение неизвестно);
    считаются в stats["no_assignment"], backfill'ит rebalance-cron.
  • Лимит на batch enqueue — RECONCILE_BATCH_MAX, защита от unbounded
    операций если у нас 10к юзеров и одна панель новая.
"""

import logging
import re

import httpx

from core import config, http_client


from panel import xray_retry

from stores import node_cleanup
from stores.server_store import get_active_servers

log = logging.getLogger("xray_reconcile")

# Лимит на одну reconcile-итерацию. Если diff больше — ограничиваем,
# остальное подхватится следующим прогоном через 6ч (приоритизация: сначала
# по device_id ASC). Защищает от взрывного enqueue если, например,
# новая панель добавлена и на ней пусто — там будет 10к ADD-задач, retry-
# worker лучше переварит их порциями.
RECONCILE_BATCH_MAX = 200

# Per-device формат: 7 hex uppercase + _ + 4 hex uppercase, опционально _iN
# для legacy. Email такого формата = наш клиент. Если на панели email вида
# 'ddta0b3u' — это вручную созданный, не трогаем.
_EMAIL_RE_PER_DEVICE = re.compile(r"^([0-9A-F]{7})_([0-9A-F]{4})(?:_i\d+)?$")


def _col(row, name: str, default=False):
    """Значение колонки с фолбэком: asyncpg Record кидает KeyError на отсутствующий
    ключ (не-смигрированная БД / частичная выборка) — состояние тогда считаем
    «включён», чтобы НЕ выключить рабочего клиента по незнанию."""
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return default


def panel_state_from_inbounds(inbounds: list) -> tuple[dict[str, set[int]], dict[str, bool]]:
    """ЧИСТАЯ (тест=бой): из ответа панели → (email→{inbound_id}, email→enable).

    `enable` берём ТОЛЬКО из `settings.clients[]` (источник правды панели);
    `clientStats` даёт лишь факт присутствия. Клиент на нескольких инбаундах
    считается включённым, если включён ХОТЬ ГДЕ-ТО (иначе чинили бы вечно:
    часть инбаундов может быть легитимно выключена)."""
    from panel import xray_api
    email_to_inbounds: dict[str, set[int]] = {}
    enabled: dict[str, bool] = {}
    for inb in inbounds or []:
        iid = inb.get("id")
        for stat in inb.get("clientStats") or []:
            em = stat.get("email")
            if em:
                email_to_inbounds.setdefault(em, set()).add(iid)
        settings = xray_api._parse_json_field(inb.get("settings"))
        for c in settings.get("clients") or []:
            em = c.get("email")
            if not em:
                continue
            email_to_inbounds.setdefault(em, set()).add(iid)
            enabled[em] = enabled.get(em, False) or bool(c.get("enable", True))
    return email_to_inbounds, enabled


_UNKNOWN_SAMPLE_MAX = 200          # сколько образцов показать владельцу (не весь список)


def unknown_kind(email: str) -> str:
    """ЧИСТАЯ (тест=бой): что за клиент НЕ нашего per-device формата на панели.

    Reconcile такие не трогает (они не из биллинга), но владельцу надо понимать, что
    именно пропущено: служебные мы ставим сами, «(old)» — хвост short_uuid-миграции,
    остальное завёл человек руками в панели."""
    e = (email or "").strip()
    low = e.lower()
    if node_cleanup.canonical_of_old(e):
        return "хвост миграции short_uuid (можно удалить, когда все участники обновились)"
    if re.fullmatch(r"[a-f0-9]{7}_\d+_\d+",low):
        return "HWID подписки (управляется очередью слотов)"
    if low.startswith("bridge-vision"):
        return "служебный мост origin→exit (наш, не трогать)"
    if low.startswith("lifeline"):
        return "служебный lifeline (наш, не трогать)"
    if "test" in low:
        return "тестовый клиент (заведён вручную)"
    if not e:
        return "БЕЗ email (заведён вручную в панели)"
    return "ручной клиент панели (не из биллинга)"


def desired_enabled(*, is_paused: bool, subscription_stopped: bool,
                    is_frozen: bool) -> bool:
    """ЧИСТАЯ (тест=бой): должен ли клиент РАБОТАТЬ на ноде.

    Выключен, если подписка приостановлена биллингом (`devices.is_paused`),
    юзер остановил подписку целиком (`users.subscription_stopped`) или заморожен
    по спору (`users.is_frozen`). ⚠️ «pending» (`activated_at IS NULL`, ленивая
    активация) НЕ выключаем: клиент провижится включённым и ждёт первого /sub —
    денег не хватило → биллинг сам поставит `is_paused`."""
    return not (bool(is_paused) or bool(subscription_stopped) or bool(is_frozen))


def _should_remove_from_server(sid: int, assigned: set[int],
                               conn_pool_members: set[int]) -> bool:
    """Чистая: снимать ли клиента (который ЕСТЬ в БД) с сервера `sid`.

    assigned пуст → назначение неизвестно (legacy / ещё не прошёл rebalance) →
    НЕ трогаем (False). Иначе клиент ЛЕГИТИМЕН на sid, если:
      • sid ∈ assigned — обычный сервер-пул (resolve_servers_for_plan), ЛИБО
      • sid ∈ conn_pool_members — сервер является членом connection/lifeline-пула
        тарифа. Такой пул даёт клиенту ОДИН доп-контейнер (напр. соло-HYSTERIA
        игрового пула) на НАИМЕНЕЕ нагруженном сервере пула, провижится на лету
        в /sub (`api/web._pool_connection_profiles`) и НАМЕРЕННО отсутствует в
        assigned_server_ids (server_store.resolve_servers_for_plan, иначе засорял
        бы обычную выдачу). Без этой ветки reconcile считал доп-контейнер
        orphan'ом и слал REMOVE → клиент терял рабочее доп-подключение на «чужом»
        сервере пула (боевой баг: игровой пул отдал HYSTERIA на Нидерланды, а
        assigned = Латвия+США → reconcile сносил Нидерланды).
    Тест=бой (`tests/test_reconcile.py`)."""
    if not assigned:
        return False
    return sid not in assigned and sid not in conn_pool_members


async def reconcile(conn) -> dict:
    """Основной entrypoint. Возвращает счётчики операций.

    Стратегия (per-server, с учётом assigned_server_ids):
      1. Собираем per-device emails из БД: device_id, tariff, assigned (set
         серверов, куда клиент назначен — источник правды).
      2. Для каждой активной панели S:
         a. panel_our = emails на панели нашего формата
         b. expected_here = {email | S ∈ assigned} — кто ДОЛЖЕН быть на S
         c. orphans = на панели, но здесь быть не должно (нет в БД, либо
            S ∉ assigned при непустом assigned) → enqueue REMOVE
         d. missing = expected_here - panel_our → enqueue ADD
      3. Устройства с пустым/NULL assigned пропускаются (no_assignment).
    """
    stats = {"servers_scanned": 0, "removed": 0, "added": 0,
             "orphans_total": 0, "missing_total": 0, "skipped_unknown": 0,
             "fetch_errors": 0, "no_assignment": 0,
             # рассинхрон состояния: клиент включён, а должен быть выключен (и наоборот)
             "to_disable": 0, "to_enable": 0, "unknown_samples": []}

    # 1. Devices в БД: email → {device_id, tariff, assigned}. assigned —
    # devices.assigned_server_ids (куда клиент назначен по тарифу/пулу).
    db_rows = await conn.fetch(
        """SELECT d.id, d.client_uuid, d.panel_email, u.user_short, d.device_short,
                  d.plan_id,
                  COALESCE(p.name, 'Standard') AS tariff,
                  d.assigned_server_ids,
                  (COALESCE(d.is_paused,FALSE) OR EXISTS(SELECT FROM subscription_rights q
                    WHERE q.device_id=d.id AND q.access<>'FULL')) AS is_paused,
                  COALESCE(u.subscription_stopped, FALSE) AS subscription_stopped,
                  COALESCE(u.is_frozen, FALSE)            AS is_frozen
           FROM devices d
           JOIN users u ON u.user_id = d.user_id
           LEFT JOIN plans p ON p.id = d.plan_id
           WHERE u.user_short IS NOT NULL AND d.device_short IS NOT NULL
             AND NOT EXISTS(SELECT FROM subscriptions s WHERE s.device_id=d.id AND s.slot_mode)
             AND COALESCE(u.is_deleted, FALSE) = FALSE"""
    )
    db_emails: dict[str, dict] = {}
    for r in db_rows:
        email = r.get("panel_email") or f"{r['user_short']}_{r['device_short']}"
        assigned = {int(x) for x in (r["assigned_server_ids"] or [])}
        # Эффективный vless-id: мигрированное устройство (short_uuid) несёт короткий
        # client_uuid на нодах, device_id/URL ещё длинный. Re-add "missing" клиента
        # делаем с ЭТИМ id, иначе реконсайл вернул бы длинный и отменил миграцию.
        db_emails[email] = {"device_id": r.get("client_uuid") or r["id"],
                            "tariff": r["tariff"],
                            "plan_id": r["plan_id"], "assigned": assigned,
                            "conn_pool_members": set(),
                            # должен ли клиент РАБОТАТЬ на ноде (см. desired_enabled)
                            "enabled": desired_enabled(
                                is_paused=_col(r, "is_paused"),
                                subscription_stopped=_col(r, "subscription_stopped"),
                                is_frozen=_col(r, "is_frozen"))}

    # Пулы v2: connection/lifeline-пулы дают клиенту ОДИН доп-контейнер на
    # наименее нагруженном сервере пула — он провижится на лету в /sub и
    # НАМЕРЕННО не попадает в assigned_server_ids (server_store.
    # resolve_servers_for_plan). Собираем per-plan членов таких пулов, чтобы
    # reconcile не считал доп-контейнер orphan'ом и не сносил рабочее
    # доп-подключение (см. _should_remove_from_server). Одна выборка на прогон.
    plan_conn_members: dict[int, set[int]] = {}
    for r in await conn.fetch(
        """SELECT pp.plan_id, pc.server_id
             FROM plan_pools pp
             JOIN server_pools sp ON sp.id = pp.pool_id
             JOIN pool_connections pc ON pc.pool_id = sp.id
            WHERE sp.pool_kind IN ('connection', 'lifeline')"""
    ):
        plan_conn_members.setdefault(int(r["plan_id"]), set()).add(int(r["server_id"]))
    if plan_conn_members:
        for meta in db_emails.values():
            pid = meta.get("plan_id")
            if pid is not None:
                meta["conn_pool_members"] = plan_conn_members.get(int(pid), set())

    db_email_set = set(db_emails.keys())
    # Устройства без назначения (legacy / ещё не прошли rebalance) — их мы
    # не add'им и не remove'им (назначение неизвестно, снести опасно).
    stats["no_assignment"] = sum(1 for m in db_emails.values() if not m["assigned"])
    log.info("reconcile: devices в БД: %s (без assigned_server_ids: %s)",
             len(db_email_set), stats["no_assignment"])
    if stats["no_assignment"]:
        log.warning("reconcile: %s устройств без assigned_server_ids — пропускаю "
                    "(backfill'ит rebalance-cron)", stats["no_assignment"])

    # 2. Активные серверы
    servers = await get_active_servers()
    if not servers:
        log.info("reconcile: нет активных серверов")
        return stats

    # 3. На каждый сервер (singleton httpx — Sprint 1.A.8)
    enqueue_quota = RECONCILE_BATCH_MAX
    client = await http_client.get_xray_client()
    for server in servers:
        sid = server["id"]
        try:
            panel_email_to_inbounds, panel_enabled = await _fetch_panel_state(client, server)
        except Exception as e:
            # Не роняем весь reconcile из-за одной недоступной панели, но
            # считаем провалы: если fetch_errors == len(servers), reconcile
            # «прошёл» с servers_scanned=0 — раньше это выглядело как успех.
            stats["fetch_errors"] += 1
            log.warning("reconcile: %s — fetch panel emails fail: %s",
                        server.get("name"), e)
            continue
        stats["servers_scanned"] += 1

        # Только наши emails (по формату). Чужие (созданные руками в UI) —
        # пропускаем.
        panel_our: set[str] = set()
        for email in panel_email_to_inbounds.keys():
            if _EMAIL_RE_PER_DEVICE.match(email):
                panel_our.add(email)
            else:
                stats["skipped_unknown"] += 1
                # Счётчика мало: владелец видит «пропущено 32» и не знает, что это за
                # клиенты (служебные? чужие? забытые вручную?). Собираем ОБРАЗЦЫ с
                # подписью типа — их видно в сводке кнопки Reconcile и в логе.
                if len(stats["unknown_samples"]) < _UNKNOWN_SAMPLE_MAX:
                    stats["unknown_samples"].append(
                        f"{server.get('name') or sid}: {email} — {unknown_kind(email)}")

        # Кто ДОЛЖЕН быть на этом сервере: только устройства, у которых sid
        # входит в assigned_server_ids. Пустой assigned → устройство не
        # попадёт ни в один expected_here (и не будет добавлено).
        expected_here = {e for e, m in db_emails.items() if sid in m["assigned"]}

        # orphan = на панели, но здесь быть не должно:
        #   • email не в БД вовсе → удалённый клиент, убрать;
        #   • email в БД, assigned непустой, sid ∉ assigned → клиент на
        #     сервере без доступа (чужой тариф/пул, хвост после rebalance).
        # Пустой assigned НЕ трогаем (назначение неизвестно — см. no_assignment).
        orphans: set[str] = set()
        for email in panel_our:
            meta = db_emails.get(email)
            if meta is None:
                orphans.add(email)
            elif _should_remove_from_server(
                    sid, meta["assigned"], meta["conn_pool_members"]):
                orphans.add(email)
        # missing = должен быть здесь, но на панели нет
        missing = expected_here - panel_our
        stats["orphans_total"] += len(orphans)
        stats["missing_total"] += len(missing)

        if orphans:
            log.info("reconcile: %s — orphans на панели (нет доступа/удалены): %s",
                     server.get("name"), len(orphans))
        if missing:
            log.info("reconcile: %s — missing с панели (назначены, но нет): %s",
                     server.get("name"), len(missing))

        # 3c. СОСТОЯНИЕ: включён ли клиент на ноде так, как говорит БД.
        # Раньше reconcile сверял ТОЛЬКО присутствие → не долетевший `disable`
        # (нода лежала, retry исчерпал попытки) оставлял приостановленного
        # клиента РАБОТАТЬ навсегда («на ноде 100+ активных, а подписок столько
        # нет»), а не долетевший `enable` — наоборот, у ОПЛАЧЕННОЙ подписки VPN
        # молча не работал. Теперь чиним оба направления.
        if getattr(config, "RECONCILE_ENABLE_SYNC", True):
            for email in sorted(panel_our & expected_here):
                meta = db_emails.get(email)
                if meta is None:
                    continue
                have = panel_enabled.get(email)
                if have is None or bool(have) == bool(meta["enabled"]):
                    continue
                want = bool(meta["enabled"])
                if want:
                    stats["to_enable"] += 1
                else:
                    stats["to_disable"] += 1
                if enqueue_quota <= 0:
                    continue
                base_email = email.rsplit("_i", 1)[0] if re.search(r"_i\d+$", email) else email
                row_id = await xray_retry.enqueue_op(
                    conn, "enable" if want else "disable", sid, base_email,
                    error=("reconcile: подписка активна, а клиент выключен на ноде"
                           if want else
                           "reconcile: подписка приостановлена, а клиент включён на ноде"),
                )
                if row_id:
                    enqueue_quota -= 1

        # 3a. Orphans → REMOVE
        for email in sorted(orphans):
            if enqueue_quota <= 0:
                break
            # Убираем _iN суффикс (legacy) — для v3.2 нужен base email.
            base_email = email.rsplit("_i", 1)[0] if re.search(r"_i\d+$", email) else email
            # Причина в last_error — админу видно в pending-ops, почему сносим.
            reason = ("reconcile: orphan (нет в БД)"
                      if db_emails.get(email) is None
                      else "reconcile: нет доступа к серверу (тариф/пул)")
            row_id = await xray_retry.enqueue_op(
                conn, "remove", sid, base_email,
                error=reason,
            )
            if row_id:
                stats["removed"] += 1
                enqueue_quota -= 1

        # 3b. Missing → ADD
        for email in sorted(missing):
            if enqueue_quota <= 0:
                break
            meta = db_emails.get(email)
            if not meta:
                continue
            row_id = await xray_retry.enqueue_op(
                conn, "add", sid, email,
                client_uuid=meta["device_id"],
                tariff=meta["tariff"],
                error="reconcile: missing on panel",
            )
            if row_id:
                stats["added"] += 1
                enqueue_quota -= 1

        if enqueue_quota <= 0:
            log.warning("reconcile: батч-лимит %s достигнут, остальное в следующий прогон",
                        RECONCILE_BATCH_MAX)
            break

    if stats["unknown_samples"]:
        log.info("reconcile: клиенты НЕ нашего формата (пропущены, %s шт.):",
                 stats["skipped_unknown"])
        for line in stats["unknown_samples"]:
            log.info("    %s", line)
    _short = {k: v for k, v in stats.items() if k != "unknown_samples"}
    log.info("reconcile: done — %s", _short)
    return stats


async def _fetch_panel_state(client: httpx.AsyncClient,
                             server: dict) -> tuple[dict[str, set[int]], dict[str, bool]]:
    """Состояние панели ОДНИМ запросом: (email→inbound_ids, email→enable).
    Разбор — чистая `panel_state_from_inbounds` (тест=бой)."""
    from panel import xray_api
    base_url = xray_api._base_url(server)
    auth = await xray_api.get_auth_kwargs(client, server)
    if not auth:
        log.warning("reconcile: нет авторизации на %s", server.get("name"))
        return {}, {}
    inbounds = await xray_api._fetch_inbounds(client, base_url, auth, server.get("name"))
    return panel_state_from_inbounds(inbounds)
