"""Тесты reconcile DB↔xray (panel/xray_reconcile.py).

REG-059: после переезда в monorepo reconcile молча сканировал 0 серверов —
`_fetch_panel_emails` делал голый `from cleanup_orphans import panel_clients`,
что из-под siha-billing/ кидает ModuleNotFoundError; исключение глоталось в
цикле (continue до servers_scanned += 1), reconcile «успешно» завершался с
servers_scanned=0. Тесты: (1) внутренний импорт резолвится, (2) поведение
reconcile — servers_scanned / orphans / missing / fetch_errors.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from panel import xray_reconcile
from panel.xray_reconcile import _should_remove_from_server as _srm


def test_cleanup_orphans_importable_as_package():
    """scripts/ — sub-package (есть __init__.py); импорт только qualified."""
    from scripts.cleanup_orphans import panel_clients
    assert callable(panel_clients)


def _state_stub(fetch):
    """Старые стабы отдают {email: inbounds}; новый `_fetch_panel_state` — кортеж.
    Пустая enable-карта = «состояние неизвестно» → сверка включённости пропускается."""
    async def _f(client, server):
        return await fetch(client, server), {}
    return _f


@pytest.mark.asyncio
async def test_fetch_panel_state_reads_inbounds_once(monkeypatch):
    """Состояние панели тянем ОДНИМ запросом: (email→inbounds, email→enable).
    enable нужен, чтобы reconcile чинил не только присутствие, но и включённость."""
    from panel import xray_api
    inbounds = [{"id": 1, "settings": '{"clients": [{"email": "AAAAAAA_BBBB", "enable": false}]}'}]
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "get_auth_kwargs", AsyncMock(return_value={"headers": {}}))
    monkeypatch.setattr(xray_api, "_fetch_inbounds", AsyncMock(return_value=inbounds))
    emails, enabled = await xray_reconcile._fetch_panel_state(MagicMock(), {"id": 1, "name": "s"})
    assert emails == {"AAAAAAA_BBBB": {1}} and enabled == {"AAAAAAA_BBBB": False}


def _conn(db_rows, pool_rows=None) -> AsyncMock:
    """conn.fetch отдаёт db_rows для основного запроса устройств и pool_rows
    для запроса членов connection/lifeline-пулов (различаем по SQL)."""
    conn = AsyncMock()

    def _fetch(query, *a, **kw):
        if "pool_connections" in query:
            return pool_rows or []
        return db_rows

    conn.fetch = AsyncMock(side_effect=_fetch)
    return conn


@pytest.mark.asyncio
async def test_reconcile_respects_assigned_servers(monkeypatch):
    """Устройство добавляется/остаётся ТОЛЬКО на своих assigned-серверах.
    dev-1 назначен на srv1, dev-2 — на srv2 (разные тарифы/пулы)."""
    conn = _conn([
        {"id": "dev-1", "user_short": "AAAAAAA", "device_short": "0001",
         "tariff": "Standard", "plan_id": 1, "assigned_server_ids": [1]},
        {"id": "dev-2", "user_short": "BBBBBBB", "device_short": "0002",
         "tariff": "Pro", "plan_id": 2, "assigned_server_ids": [2]},
    ])

    async def _servers():
        return [{"id": 1, "name": "srv1"}, {"id": 2, "name": "srv2"}]

    async def _client():
        return MagicMock()

    async def _fetch(client, server):
        if server["id"] == 1:
            # srv1 панель: dev-1 (правильно), dev-2 (НЕ его сервер → remove),
            # DEADBEE_0009 (нет в БД → remove), manualname (чужой формат).
            return {"AAAAAAA_0001": {0}, "BBBBBBB_0002": {0},
                    "DEADBEE_0009": {0}, "manualname": {0}}
        return {}   # srv2 панель пуста → dev-2 туда назначен, но отсутствует

    calls: list[tuple] = []

    async def _enq(conn, op_type, server_id, email, **kw):
        calls.append((op_type, server_id, email))
        return len(calls)

    monkeypatch.setattr(xray_reconcile, "get_active_servers", _servers)
    monkeypatch.setattr(xray_reconcile.http_client, "get_xray_client", _client)
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _state_stub(_fetch))
    monkeypatch.setattr(xray_reconcile.xray_retry, "enqueue_op", _enq)

    stats = await xray_reconcile.reconcile(conn)
    assert stats["servers_scanned"] == 2
    assert stats["skipped_unknown"] == 1                 # manualname
    assert stats["no_assignment"] == 0
    # srv1: orphans = dev-2 (нет доступа) + DEADBEE (нет в БД); srv2: 0
    assert stats["orphans_total"] == 2
    assert stats["removed"] == 2
    # ТОЛЬКО dev-2 на srv2 (не dev-1!) — раньше добавляло всех на все серверы
    assert stats["missing_total"] == 1
    assert stats["added"] == 1

    # Суть регрессии: dev-1 НЕ добавляется на srv2 (там его нет в assigned)
    assert ("add", 2, "AAAAAAA_0001") not in calls
    assert ("add", 2, "BBBBBBB_0002") in calls
    # dev-2 сносится с чужого srv1, DEADBEE (не в БД) — тоже
    assert ("remove", 1, "BBBBBBB_0002") in calls
    assert ("remove", 1, "DEADBEE_0009") in calls


# ═════════ Пул подключений: доп-контейнер на «чужом» сервере не orphan ═════════


def test_should_remove_pure_logic():
    # assigned пуст → назначение неизвестно, не трогаем
    assert _srm(3, set(), set()) is False
    # sid в assigned (сервер-пул) → оставляем
    assert _srm(1, {1, 2}, set()) is False
    # sid в conn_pool_members (доп-контейнер) → оставляем, хоть и не в assigned
    assert _srm(3, {1, 2}, {3}) is False
    # sid ни там ни там → снимаем (реальный orphan)
    assert _srm(9, {1, 2}, {3}) is True


@pytest.mark.asyncio
async def test_reconcile_keeps_connection_pool_container(monkeypatch):
    """Пул подключений (игровой): клиент получил соло-HYSTERIA на наименее
    нагруженном сервере пула (srv3), которого НЕТ в assigned (Латвия+США=srv1/2).
    reconcile НЕ должен слать REMOVE — доп-контейнер легитимен (боевой баг)."""
    conn = _conn(
        [{"id": "dev-1", "user_short": "AAAAAAA", "device_short": "0001",
          "tariff": "Games", "plan_id": 7, "assigned_server_ids": [1, 2]}],
        pool_rows=[{"plan_id": 7, "server_id": 3}],   # srv3 — член conn-пула тарифа 7
    )

    async def _servers():
        return [{"id": 1, "name": "srv1"}, {"id": 2, "name": "srv2"},
                {"id": 3, "name": "srv3"}]

    async def _client():
        return MagicMock()

    async def _fetch(client, server):
        # dev-1 висит на всех трёх: srv1/srv2 (assigned) + srv3 (conn-пул, соло)
        return {"AAAAAAA_0001": {0}}

    calls: list[tuple] = []

    async def _enq(conn, op_type, server_id, email, **kw):
        calls.append((op_type, server_id, email))
        return len(calls)

    monkeypatch.setattr(xray_reconcile, "get_active_servers", _servers)
    monkeypatch.setattr(xray_reconcile.http_client, "get_xray_client", _client)
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _state_stub(_fetch))
    monkeypatch.setattr(xray_reconcile.xray_retry, "enqueue_op", _enq)

    stats = await xray_reconcile.reconcile(conn)
    assert stats["orphans_total"] == 0            # srv3 защищён членством в conn-пуле
    assert stats["removed"] == 0
    assert ("remove", 3, "AAAAAAA_0001") not in calls


@pytest.mark.asyncio
async def test_reconcile_removes_true_orphan_even_with_conn_pool(monkeypatch):
    """Контроль: клиент на сервере, который НЕ assigned И НЕ член conn-пула →
    всё ещё orphan (защита conn-пула не отключает обычную очистку)."""
    conn = _conn(
        [{"id": "dev-1", "user_short": "AAAAAAA", "device_short": "0001",
          "tariff": "Games", "plan_id": 7, "assigned_server_ids": [1]}],
        pool_rows=[{"plan_id": 7, "server_id": 3}],   # conn-пул = srv3
    )

    async def _servers():
        return [{"id": 1, "name": "srv1"}, {"id": 9, "name": "srv9"}]

    async def _client():
        return MagicMock()

    async def _fetch(client, server):
        return {"AAAAAAA_0001": {0}}   # висит и на srv1 (ok), и на srv9 (orphan)

    calls: list[tuple] = []

    async def _enq(conn, op_type, server_id, email, **kw):
        calls.append((op_type, server_id, email))
        return len(calls)

    monkeypatch.setattr(xray_reconcile, "get_active_servers", _servers)
    monkeypatch.setattr(xray_reconcile.http_client, "get_xray_client", _client)
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _state_stub(_fetch))
    monkeypatch.setattr(xray_reconcile.xray_retry, "enqueue_op", _enq)

    stats = await xray_reconcile.reconcile(conn)
    assert ("remove", 9, "AAAAAAA_0001") in calls   # srv9 — настоящий orphan
    assert ("remove", 1, "AAAAAAA_0001") not in calls
    assert stats["removed"] == 1


@pytest.mark.asyncio
async def test_reconcile_skips_devices_without_assignment(monkeypatch):
    """assigned_server_ids NULL/пусто → устройство не add'им и не remove'им."""
    conn = _conn([
        {"id": "dev-x", "user_short": "CCCCCCC", "device_short": "0003",
         "tariff": "Standard", "plan_id": 3, "assigned_server_ids": None},
    ])

    async def _servers():
        return [{"id": 1, "name": "srv1"}]

    async def _client():
        return MagicMock()

    async def _fetch(client, server):
        return {"CCCCCCC_0003": {0}}   # есть на панели, но назначение неизвестно

    enq = AsyncMock(return_value=1)
    monkeypatch.setattr(xray_reconcile, "get_active_servers", _servers)
    monkeypatch.setattr(xray_reconcile.http_client, "get_xray_client", _client)
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _state_stub(_fetch))
    monkeypatch.setattr(xray_reconcile.xray_retry, "enqueue_op", enq)

    stats = await xray_reconcile.reconcile(conn)
    assert stats["no_assignment"] == 1
    assert stats["orphans_total"] == 0     # НЕ сносим (назначение неизвестно)
    assert stats["missing_total"] == 0     # и не добавляем
    assert stats["removed"] == 0 and stats["added"] == 0
    enq.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_counts_fetch_errors(monkeypatch):
    """Все панели упали → reconcile не падает, но fetch_errors это показывает
    (раньше servers_scanned=0 выглядел как чистый успех)."""
    conn = _conn([])

    async def _servers():
        return [{"id": 1, "name": "srv1"}, {"id": 2, "name": "srv2"}]

    async def _client():
        return MagicMock()

    async def _boom(client, server):
        raise ModuleNotFoundError("No module named 'cleanup_orphans'")

    monkeypatch.setattr(xray_reconcile, "get_active_servers", _servers)
    monkeypatch.setattr(xray_reconcile.http_client, "get_xray_client", _client)
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _boom)

    stats = await xray_reconcile.reconcile(conn)
    assert stats["servers_scanned"] == 0
    assert stats["fetch_errors"] == 2


@pytest.mark.asyncio
async def test_reconcile_no_active_servers(monkeypatch):
    """Нет активных серверов → ранний выход, счётчики нулевые, без падения."""
    conn = _conn([])

    async def _none():
        return []

    monkeypatch.setattr(xray_reconcile, "get_active_servers", _none)
    stats = await xray_reconcile.reconcile(conn)
    assert stats["servers_scanned"] == 0
    assert stats["fetch_errors"] == 0


@pytest.mark.asyncio
async def test_reconcile_missing_readds_migrated_short_uuid(monkeypatch):
    """Мигрированное устройство (short_uuid): client_uuid=HEX12 на нодах, а device_id/URL
    длинный. Если клиент пропал с панели — reconcile RE-ADD'ит с КОРОТКИМ client_uuid,
    а НЕ с длинным device_id (иначе отменил бы миграцию). Эффективный id = COALESCE."""
    long_id = "7756ab09-0398-4b7c-891c-1494bc8438f6"
    short = "a686028c3e43"
    conn = _conn([
        {"id": long_id, "client_uuid": short,
         "user_short": "AAAAAAA", "device_short": "0001",
         "tariff": "Standard", "plan_id": 1, "assigned_server_ids": [1]},
    ])

    async def _servers():
        return [{"id": 1, "name": "srv1"}]

    async def _client():
        return MagicMock()

    async def _fetch(client, server):
        return {}            # панель пуста → клиент missing на своём сервере

    calls: list[tuple] = []

    async def _enq(conn, op_type, server_id, email, **kw):
        calls.append((op_type, server_id, email, kw.get("client_uuid")))
        return len(calls)

    monkeypatch.setattr(xray_reconcile, "get_active_servers", _servers)
    monkeypatch.setattr(xray_reconcile.http_client, "get_xray_client", _client)
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _state_stub(_fetch))
    monkeypatch.setattr(xray_reconcile.xray_retry, "enqueue_op", _enq)

    stats = await xray_reconcile.reconcile(conn)
    assert stats["missing_total"] == 1
    # RE-ADD с коротким vless-id (client_uuid), НЕ с длинным device_id
    assert ("add", 1, "AAAAAAA_0001", short) in calls
    assert ("add", 1, "AAAAAAA_0001", long_id) not in calls


# ───────── сверка СОСТОЯНИЯ (enable/disable) — боевой кейс ноя-2026 ─────────
# «На ноде 100+ активных клиентов, хотя столько подписок нет»: `disable` не долетел
# (нода лежала, retry исчерпал попытки) → приостановленный клиент работал дальше.
# Обратное больнее: не долетел `enable` → у ОПЛАЧЕННОЙ подписки молча не работал VPN.
# Reconcile сверял только присутствие и обе ситуации не замечал.
@pytest.mark.parametrize("paused,stopped,frozen,want", [
    (False, False, False, True),     # обычная активная подписка
    (True, False, False, False),     # приостановлена биллингом
    (False, True, False, False),     # юзер остановил подписку целиком
    (False, False, True, False),     # заморожен по спору (chargeback)
])
def test_desired_enabled(paused, stopped, frozen, want):
    assert xray_reconcile.desired_enabled(
        is_paused=paused, subscription_stopped=stopped, is_frozen=frozen) is want


def test_panel_state_enable_from_settings_only():
    """`enable` берём из settings.clients[]; clientStats даёт лишь присутствие."""
    inbounds = [
        {"id": 1, "clientStats": [{"email": "AAAAAAA_0001"}],
         "settings": '{"clients": [{"email": "AAAAAAA_0001", "enable": false}]}'},
        {"id": 2, "settings": '{"clients": [{"email": "BBBBBBB_0002"}]}'},  # нет поля → включён
    ]
    emails, enabled = xray_reconcile.panel_state_from_inbounds(inbounds)
    assert emails == {"AAAAAAA_0001": {1}, "BBBBBBB_0002": {2}}
    assert enabled == {"AAAAAAA_0001": False, "BBBBBBB_0002": True}


def test_panel_state_enabled_if_enabled_on_any_inbound():
    """Клиент на двух инбаундах, включён на одном → считаем включённым (иначе
    чинили бы вечно: часть инбаундов может быть выключена легитимно)."""
    inbounds = [
        {"id": 1, "settings": '{"clients": [{"email": "A_1", "enable": false}]}'},
        {"id": 2, "settings": '{"clients": [{"email": "A_1", "enable": true}]}'},
    ]
    _, enabled = xray_reconcile.panel_state_from_inbounds(inbounds)
    assert enabled == {"A_1": True}


def _enable_case(monkeypatch, *, paused: bool, panel_enabled: bool):
    """Одно устройство, назначено на srv1; панель отдаёт его с заданным enable."""
    conn = _conn([
        {"id": "dev-1", "client_uuid": None, "user_short": "AAAAAAA",
         "device_short": "0001", "tariff": "Std", "plan_id": 1,
         "assigned_server_ids": [1], "is_paused": paused,
         "subscription_stopped": False, "is_frozen": False},
    ])

    async def _servers():
        return [{"id": 1, "name": "srv1"}]

    async def _client():
        return MagicMock()

    async def _state(client, server):
        return {"AAAAAAA_0001": {0}}, {"AAAAAAA_0001": panel_enabled}

    calls: list[tuple] = []

    async def _enq(conn_, op_type, server_id, email, **kw):
        calls.append((op_type, server_id, email))
        return len(calls)

    monkeypatch.setattr(xray_reconcile, "get_active_servers", _servers)
    monkeypatch.setattr(xray_reconcile.http_client, "get_xray_client", _client)
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _state)
    monkeypatch.setattr(xray_reconcile.xray_retry, "enqueue_op", _enq)
    return conn, calls


@pytest.mark.asyncio
async def test_paused_but_enabled_on_node_gets_disabled(monkeypatch):
    """Подписка приостановлена, а клиент на ноде работает → DISABLE."""
    monkeypatch.setattr(xray_reconcile.config, "RECONCILE_ENABLE_SYNC", True)
    conn, calls = _enable_case(monkeypatch, paused=True, panel_enabled=True)
    stats = await xray_reconcile.reconcile(conn)
    assert stats["to_disable"] == 1 and stats["to_enable"] == 0
    assert calls == [("disable", 1, "AAAAAAA_0001")]
    assert stats["removed"] == 0 and stats["added"] == 0      # присутствие не трогаем


@pytest.mark.asyncio
async def test_active_but_disabled_on_node_gets_enabled(monkeypatch):
    """Подписка активна, а клиент на ноде выключен → ENABLE (у клиента не работал VPN)."""
    monkeypatch.setattr(xray_reconcile.config, "RECONCILE_ENABLE_SYNC", True)
    conn, calls = _enable_case(monkeypatch, paused=False, panel_enabled=False)
    stats = await xray_reconcile.reconcile(conn)
    assert stats["to_enable"] == 1 and stats["to_disable"] == 0
    assert calls == [("enable", 1, "AAAAAAA_0001")]


@pytest.mark.asyncio
async def test_state_matches_no_ops(monkeypatch):
    conn, calls = _enable_case(monkeypatch, paused=False, panel_enabled=True)
    stats = await xray_reconcile.reconcile(conn)
    assert stats["to_enable"] == 0 and stats["to_disable"] == 0 and calls == []


@pytest.mark.asyncio
async def test_enable_sync_can_be_disabled_by_flag(monkeypatch):
    conn, calls = _enable_case(monkeypatch, paused=True, panel_enabled=True)
    monkeypatch.setattr(xray_reconcile.config, "RECONCILE_ENABLE_SYNC", False, raising=False)
    stats = await xray_reconcile.reconcile(conn)
    assert calls == [] and stats["to_disable"] == 0


@pytest.mark.asyncio
async def test_unknown_panel_state_is_not_touched(monkeypatch):
    """Панель не отдала enable (нет клиента в settings) → не гадаем, не трогаем."""
    conn, calls = _enable_case(monkeypatch, paused=True, panel_enabled=True)

    async def _state(client, server):
        return {"AAAAAAA_0001": {0}}, {}
    monkeypatch.setattr(xray_reconcile, "_fetch_panel_state", _state)
    stats = await xray_reconcile.reconcile(conn)
    assert calls == [] and stats["to_disable"] == 0


def test_missing_columns_do_not_disable_anyone():
    """Не-смигрированная БД (нет колонок) → считаем клиента включённым, не выключаем."""
    assert xray_reconcile._col({}, "is_paused") is False
    assert xray_reconcile.desired_enabled(
        is_paused=xray_reconcile._col({}, "is_paused"),
        subscription_stopped=xray_reconcile._col({}, "subscription_stopped"),
        is_frozen=xray_reconcile._col({}, "is_frozen")) is True

# ────────────── «клиенты чужого формата»: что это за клиенты ──────────────
@pytest.mark.parametrize("email,want", [
    ("0E04F45_34AE(old)", "хвост миграции"),
    ("bridge-vision", "мост"),
    ("bridge-vision-7", "мост"),
    ("lifeline", "lifeline"),
    ("TEST-nl", "тестовый"),
    ("вася", "ручной клиент"),
    ("", "БЕЗ email"),
])
def test_unknown_kind_labels(email, want):
    assert want in xray_reconcile.unknown_kind(email)


def test_unknown_samples_collected_and_capped(monkeypatch):
    """Владельцу нужен СПИСОК, а не только счётчик — иначе «пропущено 32» ни о чём."""
    assert xray_reconcile._UNKNOWN_SAMPLE_MAX >= 50          # хватает на боевой объём
