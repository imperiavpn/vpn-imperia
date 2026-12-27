"""Тесты HWID-привязки подписки (/sub). Хелперы вызываем напрямую, БД мокаем
через AsyncMock — реального Postgres не нужно."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from api import web
from stores import hwid_connections


def _req(headers: dict) -> MagicMock:
    r = MagicMock()
    r.headers = headers  # plain dict — .get работает как у Starlette Headers
    return r


def _pool(conn) -> MagicMock:
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=conn)
    ctx.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=ctx)
    return pool


# ═════════════ _hwid_fingerprint ═════════════


def test_fingerprint_extracts_fields():
    fp = web._hwid_fingerprint(_req({
        "user-agent": "v2raytun/android",
        "x-hwid": "340279EEDE959FC6",
        "x-device-os": "Android",
        "x-device-model": "Redmi 23124RA7EO",
    }))
    assert fp["hwid"] == "340279EEDE959FC6"
    assert fp["app_name"] == "v2raytun"   # «первая часть» UA
    assert fp["device_os"] == "Android"
    assert fp["device_model"] == "Redmi 23124RA7EO"


def test_fingerprint_none_when_absent():
    fp = web._hwid_fingerprint(_req({"user-agent": "Happ/4.1.0/Android/123"}))
    assert fp["hwid"] is None
    assert fp["device_os"] is None
    assert fp["device_model"] is None
    assert fp["app_name"] == "Happ"


def test_fingerprint_truncates_long_hwid():
    fp = web._hwid_fingerprint(_req({"user-agent": "app/x", "x-hwid": "Z" * 200}))
    assert len(fp["hwid"]) == 64


# ═════════════ _hwid_gate (одиночный TOFU + N-HWID месячных) ═════════════


@pytest.mark.asyncio
async def test_gate_daily_bound_mismatch_denies():
    # подневный тариф (cap=1): чужой hwid при привязанном → deny=True.
    conn = AsyncMock()
    # fetchrow: 1-й вызов — проверка блока HWID (нет блока → None), 2-й — строка устройства.
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": "STORED_HWID", "n": 1, "bp": "day", "user_id": 7, "activated_at": None, "device_short": "AB12", "plan_name": "Лайт"}])
    fp = {"hwid": "OTHER", "app_name": "a", "device_os": "o", "device_model": "m", "app_version": None, "os_version": None}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is True and bound == "STORED_HWID"
    conn.execute.assert_not_called()   # уже привязано — не перепривязываем


@pytest.mark.asyncio
async def test_gate_daily_binds_tofu_when_unbound_with_hwid():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 1, "bp": "day", "user_id": 7, "activated_at": None, "device_short": "AB12", "plan_name": "Лайт"}])
    fp = {"hwid": "REQ_HWID", "app_name": "v2raytun",
          "device_os": "Android", "device_model": "Redmi", "app_version": "1.0", "os_version": "14"}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and bound == "REQ_HWID"
    # TOFU-привязка идёт через fetchval (UPDATE … RETURNING hwid_bound_at).
    sqls = _sql_calls(conn)
    assert any("UPDATE devices" in q and "hwid IS NULL" in q for q in sqls)   # race-safe
    # первый слот (подневная): count=1 → /sub не шлёт «новое устройство» (это активация).
    assert _slot and _slot["count"] == 1 and _slot["cap"] == 1


@pytest.mark.asyncio
async def test_gate_daily_no_hwid_no_bind():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"single": None, "n": 1, "bp": "day", "user_id": 7, "activated_at": None, "device_short": "AB12", "plan_name": "Лайт"})
    fp = {"hwid": None, "app_name": "happ", "device_os": None, "device_model": None}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and bound is None
    conn.execute.assert_not_called()   # нет hwid — не привязываем


@pytest.mark.asyncio
async def test_gate_fail_soft_on_db_error():
    pool = MagicMock()
    pool.acquire = MagicMock(side_effect=RuntimeError("db down"))
    fp = {"hwid": "X", "app_name": None, "device_os": None, "device_model": None}
    deny, bound, _slot = await web._hwid_gate(pool, "dev-1", fp)
    assert deny is False and bound is None   # не роняем выдачу


@pytest.mark.asyncio
async def test_gate_monthly_known_hwid_allowed():
    # месячный (cap=2): hwid уже среди зарегистрированных → allowed.
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 2, "bp": "month", "user_id": 7, "activated_at": None, "device_short": "CD34", "plan_name": "БС"}])
    conn.fetchval = AsyncMock(return_value=1)   # SELECT 1 FROM device_hwids → known
    fp = {"hwid": "H1", "app_name": "happ", "device_os": "Android", "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and bound == "H1"


def _tx() -> MagicMock:
    """Мок asyncpg-транзакции под `async with conn.transaction():`.

    AsyncMock по умолчанию возвращает КОРУТИНУ, а не async-context-manager,
    поэтому транзакцию задаём явно — иначе gate ловит «coroutine object does
    not support the asynchronous context manager protocol» и молча уходит в
    fail-soft «разрешить».
    """
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    return tx


def _sql_calls(conn) -> list[str]:
    """ВСЕ SQL гейта: пишущие запросы идут и через execute, и через fetchval
    (INSERT/UPDATE ... RETURNING — момент привязки слота для ключа дедупа)."""
    out = [c.args[0] for c in conn.execute.await_args_list if c.args]
    fv = getattr(conn, "fetchval", None)
    if fv is not None and hasattr(fv, "await_args_list"):
        out += [c.args[0] for c in fv.await_args_list if c.args]
    return out


def _insert_calls(conn) -> list[str]:
    return [q for q in _sql_calls(conn) if "INSERT INTO device_hwids" in q]


@pytest.mark.asyncio
async def test_gate_monthly_new_hwid_within_cap_registers():
    # месячный (cap=2), занят 1 слот → новый hwid регистрируется.
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 2, "bp": "month", "user_id": 7, "activated_at": None, "device_short": "CD34", "plan_name": "БС"}])
    conn.fetchval = AsyncMock(return_value=None)            # known? → нет
    conn.fetch = AsyncMock(return_value=[{"hwid": "H1"}])   # занят 1 из 2
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "H2", "app_name": "happ", "device_os": "Android", "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and bound == "H2"
    assert len(_insert_calls(conn)) == 1
    # 2-й слот → /sub шлёт «в подписку добавлено новое устройство (2 из 2)».
    assert _slot and _slot["count"] == 2 and _slot["cap"] == 2
    assert _slot["device_short"] == "CD34" and _slot["user_id"] == 7


@pytest.mark.asyncio
async def test_gate_slot_already_active_first_device_after_reset():
    # Одиночная подписка (cap=1), УЖЕ активна (activated_at задан), hwid не привязан
    # (сброс после «Обновить ключ») → регистрируем слот + already_active=True →
    # /sub шлёт «добавлено устройство» даже для count==1 (баг окт-2026: молчало).
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 1, "bp": "day", "user_id": 7, "activated_at": "2026-01-01T00:00:00+00:00", "device_short": "AB12", "plan_name": "Лайт"}])
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "NEW", "app_name": "happ", "device_os": "Android", "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and bound == "NEW"
    assert _slot and _slot["count"] == 1 and _slot["already_active"] is True


@pytest.mark.asyncio
async def test_gate_slot_fresh_not_active_first_device_suppressed():
    # Свежая подписка (activated_at=None) → already_active=False → count==1 не шлём
    # (его закрывает «подписка активирована»).
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 1, "bp": "day", "user_id": 7, "activated_at": None, "device_short": "AB12", "plan_name": "Лайт"}])
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "NEW", "app_name": "happ", "device_os": "Android", "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and _slot and _slot["count"] == 1 and _slot["already_active"] is False


@pytest.mark.asyncio
async def test_gate_monthly_cap_full_denies():
    # все слоты заняты → deny, и НИЧЕГО не вставляем.
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 2, "bp": "month", "user_id": 7, "activated_at": None, "device_short": "CD34", "plan_name": "БС"}])
    conn.fetchval = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[{"hwid": "H1"}, {"hwid": "H2"}])
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "H3", "app_name": "happ", "device_os": "Android", "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is True and bound is None
    assert _insert_calls(conn) == []


@pytest.mark.asyncio
async def test_gate_monthly_claim_serialized_by_row_lock():
    """РЕГРЕСС на гонку N-HWID (аудит S11): занятие слота обязано идти в
    транзакции и брать `FOR UPDATE` на строку devices.

    Без этого два конкурентных `/sub` с РАЗНЫМИ hwid, видя один свободный слот,
    оба проходили проверку `count < cap` и оба вставляли (конфликта по PK нет)
    → cap превышался. Причём лишний слот оставался НАВСЕГДА: на следующих
    `/sub` такой hwid уже «known» → всегда разрешён, т.е. платный лимит
    «подписка на N человек» обходился накоплением гонок.
    """
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 3, "bp": "month", "user_id": 7, "activated_at": None, "device_short": "CD34", "plan_name": "БС"}])
    conn.fetchval = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[])
    tx = _tx()
    conn.transaction = MagicMock(return_value=tx)
    fp = {"hwid": "NEW", "app_name": "happ", "device_os": None, "device_model": None, "app_version": None, "os_version": None}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert (deny, bound) == (False, "NEW")
    conn.transaction.assert_called_once()      # claim внутри транзакции
    tx.__aenter__.assert_awaited()
    locks = [c.args[0] for c in conn.execute.await_args_list
             if "FROM devices" in c.args[0] and "FOR UPDATE" in c.args[0]]
    assert locks, "claim слота обязан брать FOR UPDATE на строку devices"


@pytest.mark.asyncio
async def test_gate_monthly_known_hwid_takes_no_lock():
    """Быстрый путь: уже известный hwid не берёт транзакцию/лок — `/sub` самый
    частый эндпоинт, и его цена должна остаться прежней (один SELECT)."""
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {"single": None, "n": 2, "bp": "month", "user_id": 7, "activated_at": None, "device_short": "CD34", "plan_name": "БС"}])
    conn.fetchval = AsyncMock(return_value=1)   # known → да
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "H1", "app_name": "happ", "device_os": None, "device_model": None, "app_version": None, "os_version": None}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert (deny, bound) == (False, "H1")
    conn.transaction.assert_not_called()


@pytest.mark.asyncio
async def test_gate_blocked_hwid_denied_before_device_fetch():
    # Активный блок HWID (permanent) → deny сразу, строку устройства даже не читаем.
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"permanent": True, "blocked_until": None})
    fp = {"hwid": "BLOCKED", "app_name": "happ", "device_os": None,
          "device_model": None, "app_version": None, "os_version": None}
    deny, bound, _slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is True and bound is None
    assert conn.fetchrow.await_count == 1   # до запроса устройства не дошли


@pytest.mark.asyncio
async def test_record_mismatch_increments_counter():
    conn = AsyncMock()
    await web._hwid_record_mismatch(_pool(conn), "dev-1")
    conn.execute.assert_awaited()
    sql = conn.execute.await_args.args[0]
    assert "hwid_mismatch_count = hwid_mismatch_count + 1" in sql
    assert "hwid_last_mismatch_at = NOW()" in sql


async def _default_msg(key, conn=None):
    """Хермётичный фолбэк get_message → DEFAULT_MESSAGES без похода в БД."""
    from bot import bot_content
    return bot_content._default_message(key)


@pytest.mark.asyncio
async def test_block_response_two_servers_and_announce(monkeypatch):
    import base64
    captured: dict = {}

    async def _fake_build(**kw):
        captured.update(kw)
        return "RESP"

    monkeypatch.setattr(web, "_build_sub_response", _fake_build)
    monkeypatch.setattr(web.bc, "get_message", _default_msg)   # без БД
    out = await web._hwid_block_response(_req({"user-agent": "v2raytun/android"}))
    assert out == "RESP"
    # текст ошибки — в announce (приоритет), title осмысленный
    assert "устройству" in captured["announce_override"]
    assert captured["title_override"]
    # INCY-баннер тоже прокинут (текст + кнопка) — редактируемый из админки
    assert "устройству" in captured["banner_text"]
    assert captured["banner_button"]
    # ровно два фейковых сервера в теле
    body = base64.b64decode(captured["content"]).decode("utf-8")
    assert body.count("vless://") == 2
    assert "Bound%20to%20another%20device" in body or "Bound to another device" in body


@pytest.mark.asyncio
async def test_block_texts_editable_via_bot_messages(monkeypatch):
    """Тексты HWID-блока берутся из bot_messages (get_message), не хардкод."""
    import base64
    captured: dict = {}

    async def _fake_build(**kw):
        captured.update(kw)
        return "RESP"

    async def _admin_msg(key, conn=None):
        return {
            "hwid_block_title": "ЗАГ",
            "hwid_block_announce": "АНОНС-из-БД",
            "hwid_block_server1": "СЕРВ1",
            "hwid_block_server2": "СЕРВ2",
            "hwid_block_banner": "БАННЕР-из-БД",
            "hwid_block_banner_button": "КНОПКА",
        }.get(key, "")

    monkeypatch.setattr(web, "_build_sub_response", _fake_build)
    monkeypatch.setattr(web.bc, "get_message", _admin_msg)
    await web._hwid_block_response(_req({"user-agent": "incy/1.0"}))
    assert captured["title_override"] == "ЗАГ"
    assert captured["announce_override"] == "АНОНС-из-БД"
    assert captured["banner_text"] == "БАННЕР-из-БД"
    assert captured["banner_button"] == "КНОПКА"
    body = base64.b64decode(captured["content"]).decode("utf-8")
    assert "%D0%A1%D0%95%D0%A0%D0%921" in body or "СЕРВ1" in body  # remark из БД


@pytest.mark.asyncio
async def test_build_sub_response_banner_only_for_incy(monkeypatch):
    """banner-text уходит ТОЛЬКО клиенту INCY (UA=incy); прочие — без него."""
    import base64

    async def _settings(key, default=None):
        return {
            "profile_title_stopped": "S",
            "support_url": "https://t.me/bot",
            "web_page_url": "https://example.com",
        }.get(key, default if default is not None else "")

    async def _empty_msg(key, conn=None):
        return ""   # subscription_announce пустой — не мешает

    monkeypatch.setattr(web.sub_settings, "get", _settings)
    monkeypatch.setattr(web.bc, "get_message", _empty_msg)

    # INCY → banner-* присутствует, текст декодируется из base64
    resp = await web._build_sub_response(
        content="", expires_at_unix=None, stopped=True,
        request=_req({"user-agent": "incy/1.2/ios"}),
        banner_text="Ключ занят", banner_button="Обновить",
    )
    hdrs = {k: v for k, v in resp.raw_headers}
    assert b"banner-text" in hdrs
    raw = hdrs[b"banner-text"].decode("ascii")
    assert raw.startswith("base64:")
    assert base64.b64decode(raw[len("base64:"):]).decode("utf-8") == "Ключ занят"
    assert hdrs[b"banner-bg-color"] == b"#E53E3E"
    assert b"banner-button-text" in hdrs and b"banner-button-url" in hdrs

    # не-INCY (v2raytun) → banner-* НЕ шлём
    resp2 = await web._build_sub_response(
        content="", expires_at_unix=None, stopped=True,
        request=_req({"user-agent": "v2raytun/android"}),
        banner_text="Ключ занят", banner_button="Обновить",
    )
    hdrs2 = {k: v for k, v in resp2.raw_headers}
    assert b"banner-text" not in hdrs2


@pytest.mark.asyncio
async def test_hwid_summary_query_and_label():
    from stores import telemetry_store
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[{
        "sub_id": "d1", "hwid": "HWID1", "app_name": "v2raytun",
        "device_os": "Android", "device_model": "Redmi", "mismatch_count": 3,
        "user_id": 42, "user_short": "A1B2C3D", "device_short": "0F9E",
        "bound_at": "2026-08-19 03:00", "last_mismatch": "2026-08-19 04:00",
    }])
    out = await telemetry_store.get_hwid_summary(conn, limit=100)
    sql = conn.fetch.await_args.args[0]
    assert "FROM devices" in sql and "hwid_mismatch_count" in sql
    assert out[0]["label"] == "A1B2C3D_0F9E"       # _with_label применён
    assert out[0]["mismatch_count"] == 3


# ═════════════ config-флаги по умолчанию ═════════════


def test_defaults_enforce_blocks():
    from core import config
    assert config.SUB_HWID_ENABLED is True     # подсистема включена
    assert config.SUB_HWID_ENFORCE is True     # по умолчанию БЛОКИРУЕТ чужой hwid


# ═════════════ Минимум слотов тарифа (plans.device_slots, дек-2026) ═════════════


@pytest.mark.asyncio
async def test_gate_daily_with_plan_slots_goes_nhwid_path():
    """Подневная подписка на тарифе с `device_slots=2` идёт по N-HWID пути
    (device_hwids), а не одиночным TOFU — «за 200 ₽ 2 устройства» без смены тира."""
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {
        "single": None, "n": 1, "bp": "day", "device_slots": 2, "user_id": 7,
        "activated_at": None, "device_short": "AB12", "plan_name": "Лайт"}])
    conn.fetchval = AsyncMock(return_value=None)      # hwid ещё не известен
    conn.fetch = AsyncMock(return_value=[])           # слотов занято 0
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "H1", "app_name": "happ", "device_os": "Android",
          "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and bound == "H1"
    assert slot and slot["count"] == 1 and slot["cap"] == 2   # 1 из 2
    assert any("INSERT INTO device_hwids" in q for q in _sql_calls(conn))


@pytest.mark.asyncio
async def test_gate_returns_slot_bind_time_for_dedup_key():
    """Гейт отдаёт МОМЕНТ привязки слота (INSERT … RETURNING first_seen) — он
    идёт в ключ дедупа уведомления, иначе повторно добавленное устройство
    молчало бы навсегда (боевой баг дек-2026)."""
    from datetime import UTC, datetime as _dt

    bound = _dt(2026, 12, 10, 14, 23, tzinfo=UTC)
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {
        "single": None, "n": 2, "bp": "month", "user_id": 7,
        "activated_at": None, "device_short": "CD34", "plan_name": "БС"}])
    conn.fetchval = AsyncMock(side_effect=[None, bound])   # known? → нет; INSERT → first_seen
    conn.fetch = AsyncMock(return_value=[{"hwid": "H1"}])
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "H2", "app_name": "happ", "device_os": "Android",
          "device_model": "m", "app_version": "1.0", "os_version": "14"}
    _deny, _b, slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert slot and slot["bound_at"] == bound
    key = hwid_connections.slot_ref_key("dev-1", fp["hwid"], slot["bound_at"])
    assert key.endswith(str(int(bound.timestamp())))


@pytest.mark.asyncio
async def test_gate_legacy_single_hwid_seeded_when_cap_raised():
    """У подписки был одиночный hwid в `devices.hwid`, тарифу подняли слоты до 2 →
    ЛЕГАСИ-владелец переносится первым слотом в device_hwids (иначе исчез бы из
    списка подключений и мог проиграть слот чужому устройству), новый hwid — второй."""
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {
        "single": "OLD", "n": 1, "bp": "day", "device_slots": 2, "user_id": 7,
        "activated_at": "x", "device_short": "AB12", "plan_name": "Лайт"}])
    conn.fetchval = AsyncMock(return_value=None)      # NEW ещё не известен
    conn.fetch = AsyncMock(return_value=[])           # в device_hwids пусто (легаси)
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "NEW", "app_name": "happ", "device_os": "Android",
          "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is False and bound == "NEW"
    assert slot and slot["count"] == 2 and slot["cap"] == 2   # легаси + новый = 2 из 2
    sqls = [c.args[0] for c in conn.execute.await_args_list]
    # перенос легаси берёт метаданные из той же строки devices
    assert any("FROM devices WHERE id = $1 AND hwid IS NOT NULL" in q for q in sqls)


@pytest.mark.asyncio
async def test_gate_plan_slots_full_denies_third_device():
    """Слоты тарифа — честный лимит: при 2 занятых третий hwid получает deny."""
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=[None, {
        "single": None, "n": 1, "bp": "day", "device_slots": 2, "user_id": 7,
        "activated_at": "x", "device_short": "AB12", "plan_name": "Лайт"}])
    conn.fetchval = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[{"hwid": "H1"}, {"hwid": "H2"}])
    conn.transaction = MagicMock(return_value=_tx())
    fp = {"hwid": "H3", "app_name": "happ", "device_os": "Android",
          "device_model": "m", "app_version": "1.0", "os_version": "14"}
    deny, bound, slot = await web._hwid_gate(_pool(conn), "dev-1", fp)
    assert deny is True and bound is None and slot is None
