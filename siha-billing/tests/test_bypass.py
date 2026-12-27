"""Phase 5 — тесты чистой логики БС/обход-тарифа (stores/bypass.py)."""
from datetime import datetime, timedelta, UTC
from decimal import Decimal

from stores import bypass

_GRID = {1: 200, 2: 350, 4: 480, 5: 550, 6: 600}


# ── сетка цен ───────────────────────────────────────────────────────────────
def test_price_exact_tiers():
    assert bypass.bypass_price(1, _GRID) == Decimal("200")
    assert bypass.bypass_price(2, _GRID) == Decimal("350")
    assert bypass.bypass_price(6, _GRID) == Decimal("600")


def test_price_str_keys_from_json():
    grid = {"1": 200, "4": "480"}
    assert bypass.bypass_price(4, grid) == Decimal("480")


def test_price_gap_and_invalid_return_none():
    assert bypass.bypass_price(3, _GRID) is None   # пропуск в сетке
    assert bypass.bypass_price(0, _GRID) is None
    assert bypass.bypass_price(None, _GRID) is None
    assert bypass.bypass_price(1, {}) is None


# ── формула скорости ────────────────────────────────────────────────────────
def test_speed_formula():
    assert bypass.bypass_speed_mbit(1) == 5.0
    assert bypass.bypass_speed_mbit(2) == 7.5
    assert bypass.bypass_speed_mbit(5) == 15.0
    assert bypass.bypass_speed_mbit(6) == 17.5


def test_speed_clamps_and_custom_params():
    assert bypass.bypass_speed_mbit(0) == 5.0          # клампим к N≥1
    assert bypass.bypass_speed_mbit(None) == 5.0
    assert bypass.bypass_speed_mbit(3, base_mbit=10, step_mbit=5) == 20.0


# ── N-HWID TOFU ─────────────────────────────────────────────────────────────
def test_hwid_known_device():
    assert bypass.hwid_decision({"a", "b"}, "a", cap=2) == (True, False)


def test_hwid_new_with_free_slot():
    assert bypass.hwid_decision({"a"}, "b", cap=2) == (True, True)
    assert bypass.hwid_decision(set(), "a", cap=1) == (True, True)


def test_hwid_cap_reached():
    assert bypass.hwid_decision({"a", "b"}, "c", cap=2) == (False, False)
    assert bypass.hwid_decision({"a"}, "b", cap=1) == (False, False)


def test_hwid_empty_incoming_not_blocked():
    assert bypass.hwid_decision({"a", "b"}, "", cap=2) == (True, False)
    assert bypass.hwid_decision({"a", "b"}, None, cap=2) == (True, False)


# ── стики-выбор фронта ──────────────────────────────────────────────────────
_FRONTS = [
    {"domain": "cdn.siha.one", "uplink_method": "OPTIONS", "enabled": True},
    {"domain": "cdn2.siha.one", "uplink_method": "GET", "enabled": True},
    {"domain": "cdn3.siha.one", "uplink_method": "OPTIONS", "enabled": False},
]


def test_pick_front_sticky_deterministic():
    a = bypass.pick_front(_FRONTS, 12345)
    b = bypass.pick_front(_FRONTS, 12345)
    assert a == b                      # стики: тот же юзер → тот же фронт
    assert a["enabled"] is True        # выключенные исключены


def test_pick_front_excludes_disabled_and_empty():
    only_disabled = [{"domain": "x", "enabled": False}]
    assert bypass.pick_front(only_disabled, 1) is None
    assert bypass.pick_front([], 1) is None
    assert bypass.pick_front(None, 1) is None


def test_pick_front_distributes_across_users():
    seen = {bypass.pick_front(_FRONTS, uid)["domain"] for uid in range(200)}
    # оба включённых фронта участвуют в раздаче
    assert seen == {"cdn.siha.one", "cdn2.siha.one"}


def test_exit_path():
    assert bypass.exit_path(7) == "/exit-7"
    assert bypass.exit_path(7, prefix="/e/") == "/e/7"


# ── сборка cdn_ctx ──────────────────────────────────────────────────────────
def test_build_cdn_ctx_shape_and_path_for():
    front = {"domain": "cdn.siha.one", "uplink_method": "GET"}
    ctx = bypass.build_cdn_ctx(
        uuid="u-1", front=front, built_in_reserve=True, cdn_standalone=False,
        auto_suffix=" (АВТО)", svoboda_name="СВОБОДА")
    assert ctx["front_domain"] == "cdn.siha.one"
    assert ctx["uplink_method"] == "GET"
    assert ctx["built_in_reserve"] is True
    assert ctx["cdn_standalone"] is False
    assert ctx["path_for"]({"id": 42}) == "/exit-42"


def test_build_cdn_ctx_none_without_front():
    assert bypass.build_cdn_ctx(
        uuid="u", front=None, built_in_reserve=True, cdn_standalone=True,
        auto_suffix="a", svoboda_name="s") is None
    assert bypass.build_cdn_ctx(
        uuid="u", front={"domain": ""}, built_in_reserve=True, cdn_standalone=True,
        auto_suffix="a", svoboda_name="s") is None


# ── месячный биллинг ────────────────────────────────────────────────────────
_NOW = datetime(2026, 9, 1, 12, 0, 0)


def test_next_expiry_same_day_next_month_noon():
    # 8 марта 11:19 → 8 апреля 12:00
    assert bypass.next_monthly_expiry(datetime(2026, 3, 8, 11, 19)) == datetime(2026, 4, 8, 12, 0, 0)


def test_next_expiry_skip_first_day_adds_one_day():
    # Активация месячного: сегодня (день покупки) НЕ входит → срок +1 день.
    # 8 марта → без skip 8 апреля, со skip 9 апреля 12:00.
    assert (bypass.next_monthly_expiry(datetime(2026, 3, 8, 11, 19), skip_first_day=True)
            == datetime(2026, 4, 9, 12, 0, 0))
    # февраль (жёстко +30д) + skip → +31 день.
    d = datetime(2026, 2, 8, 12, 0, 0)
    assert bypass.next_monthly_expiry(d, skip_first_day=True) == d + timedelta(days=31)


def test_next_expiry_extends_from_future_expiry():
    now = datetime(2026, 3, 1, 12, 0, 0)
    fut = datetime(2026, 3, 20, 9, 0, 0)
    assert bypass.next_monthly_expiry(now, fut) == datetime(2026, 4, 20, 12, 0, 0)


def test_next_expiry_from_now_when_lapsed_or_new():
    now = datetime(2026, 3, 5, 12, 0, 0)
    assert bypass.next_monthly_expiry(now, datetime(2026, 3, 2)) == datetime(2026, 4, 5, 12, 0, 0)
    assert bypass.next_monthly_expiry(now, None) == datetime(2026, 4, 5, 12, 0, 0)


def test_next_expiry_february_hardcoded_30_days():
    d = datetime(2026, 2, 8, 12, 0, 0)   # февраль → жёстко +30 дней
    assert bypass.next_monthly_expiry(d) == d + timedelta(days=30)


def test_next_expiry_invalid_day_falls_back_30():
    d = datetime(2026, 1, 31, 12, 0, 0)  # 31 фев не существует → +30 дней
    assert bypass.next_monthly_expiry(d) == d + timedelta(days=30)


def test_renewal_keep_when_not_due():
    action, charge = bypass.monthly_renewal_decision(
        _NOW, _NOW + timedelta(days=2), auto_renew=True, price=200, balance=0)
    assert action == "keep"
    assert charge == Decimal("0")


def test_renewal_renew_when_due_and_funded():
    action, charge = bypass.monthly_renewal_decision(
        _NOW, _NOW - timedelta(hours=1), auto_renew=True, price=200, balance=250)
    assert action == "renew"
    assert charge == Decimal("200")


def test_renewal_expire_when_no_funds_or_no_autorenew():
    a1, _ = bypass.monthly_renewal_decision(
        _NOW, _NOW - timedelta(hours=1), auto_renew=True, price=200, balance=199)
    a2, _ = bypass.monthly_renewal_decision(
        _NOW, _NOW - timedelta(hours=1), auto_renew=False, price=200, balance=9999)
    assert a1 == "expire"
    assert a2 == "expire"


def test_effective_quota_gb():
    assert bypass.effective_quota_gb(20, 0) == 20
    assert bypass.effective_quota_gb(20, 10) == 30
    assert bypass.effective_quota_gb(None, None) == 0
    assert bypass.effective_quota_gb(0, 5) == 5
    # целые остаются int (без «.0» в тексте карточки)
    assert isinstance(bypass.effective_quota_gb(20, 0), int)
    # дробная квота + докупка суммируются (0.5 приветственный + 2 промо → 2.5)
    assert bypass.effective_quota_gb(0.5, 2) == 2.5
    assert bypass.effective_quota_gb("0.5", "0.5") == 1
    assert bypass.effective_quota_gb(0.5, 0) == 0.5


def test_plan_price_label():
    # подневный → «X.XX ₽/день»
    assert bypass.plan_price_label("day", 3.33, {}) == "3.33 ₽/день"
    assert bypass.plan_price_label("day", None, None) == "0.00 ₽/день"
    # месячный с сеткой → «от N ₽/мес» (минимальный тир)
    assert bypass.plan_price_label("month", 0, {"1": 200, "2": 350}) == "от 200 ₽/мес"
    assert bypass.plan_price_label("month", 0, {2: 350, 5: 550}) == "от 350 ₽/мес"
    # месячный без сетки → «помесячно»
    assert bypass.plan_price_label("month", 0, {}) == "помесячно"


def test_quota_progress():
    GB = 1024 ** 3
    # ровно исчерпано → 100%
    assert bypass.quota_progress(30 * GB, 30) == {
        "used_gb": 30.0, "total_gb": 30, "percent": 100}
    # половина → 50%
    assert bypass.quota_progress(10 * GB, 20)["percent"] == 50
    # переполнение клампится в 100
    assert bypass.quota_progress(50 * GB, 20)["percent"] == 100
    # total 0 (без лимита) → percent 0, не деление на ноль
    assert bypass.quota_progress(5 * GB, 0) == {
        "used_gb": 5.0, "total_gb": 0, "percent": 0}
    # мусор/None → нули
    assert bypass.quota_progress(None, None) == {
        "used_gb": 0.0, "total_gb": 0, "percent": 0}
    # used_gb округляется до 0.01
    assert bypass.quota_progress(int(1.5 * GB), 20)["used_gb"] == 1.5
    # дробная итоговая квота (0.5 ГБ): total_gb сохраняется, percent корректен
    p = bypass.quota_progress(int(0.25 * GB), 0.5)
    assert p["total_gb"] == 0.5 and p["percent"] == 50


# ── sub_cdn_ctx: гейт горячего пути /sub (flag-off parity) ───────────────────
_FRONT = {"id": 1, "domain": "cdn.siha.one", "uplink_method": "OPTIONS"}
_CTX_KW = dict(auto_suffix="(АВТО)", svoboda_name="СВОБОДА")


def test_sub_cdn_ctx_flag_off_is_none():
    # SUB_CDN_ENABLED off → None даже у bypass-тарифа с фронтом (паритет с проды).
    assert bypass.sub_cdn_ctx(
        enabled=False, device_id="d1", is_bypass=True,
        built_in_reserve=True, cdn_standalone=True, front=_FRONT, **_CTX_KW,
    ) is None


def test_sub_cdn_ctx_not_bypass_is_none():
    assert bypass.sub_cdn_ctx(
        enabled=True, device_id="d1", is_bypass=False,
        built_in_reserve=True, cdn_standalone=True, front=_FRONT, **_CTX_KW,
    ) is None


def test_sub_cdn_ctx_both_flags_off_is_none():
    assert bypass.sub_cdn_ctx(
        enabled=True, device_id="d1", is_bypass=True,
        built_in_reserve=False, cdn_standalone=False, front=_FRONT, **_CTX_KW,
    ) is None


def test_sub_cdn_ctx_no_front_is_none():
    assert bypass.sub_cdn_ctx(
        enabled=True, device_id="d1", is_bypass=True,
        built_in_reserve=False, cdn_standalone=True, front=None, **_CTX_KW,
    ) is None


def test_sub_cdn_ctx_standalone_ok():
    ctx = bypass.sub_cdn_ctx(
        enabled=True, device_id="dev-uuid-1", is_bypass=True,
        built_in_reserve=False, cdn_standalone=True, front=_FRONT, **_CTX_KW,
    )
    assert ctx is not None
    assert ctx["uuid"] == "dev-uuid-1"            # uuid клиента = device_id
    assert ctx["front_domain"] == "cdn.siha.one"
    assert ctx["cdn_standalone"] is True
    assert ctx["built_in_reserve"] is False


def test_sub_cdn_ctx_reserve_ok():
    ctx = bypass.sub_cdn_ctx(
        enabled=True, device_id="d2", is_bypass=True,
        built_in_reserve=True, cdn_standalone=False, front=_FRONT, **_CTX_KW,
    )
    assert ctx is not None and ctx["built_in_reserve"] is True


# ── strip_origin: origin-мост убираем из «нормальных» серверов /sub ──────────
def test_strip_origin_removes_origin():
    assert bypass.strip_origin({1, 2, 3}, {2}) == {1, 3}


def test_strip_origin_only_origin_returns_none():
    # чистый БС-тариф: единственный сервер — мост → нормальных контейнеров нет.
    assert bypass.strip_origin({2}, {2}) is None


def test_strip_origin_legacy_none_passthrough():
    assert bypass.strip_origin(None, {2}) is None


def test_strip_origin_no_origins_noop():
    assert bypass.strip_origin({1, 2}, set()) == {1, 2}
    assert bypass.strip_origin({1, 2}, None) == {1, 2}


# ── plan_monthly_actions: агрегированное решение месячного воркера ───────────
_NOW = datetime(2026, 9, 5, 12, 0, 0)
_FUT = _NOW + timedelta(days=10)
_PAST = _NOW - timedelta(days=1)


def _row(**kw):
    # price_tiers — сетка ТАРИФА (цена теперь ТОЛЬКО отсюда, не из глобальной).
    base = dict(device_id="d", user_id=1, expires_at=_PAST,
                auto_renew=True, user_count=1, balance=1000, price_tiers=_GRID)
    base.update(kw)
    return base


def test_monthly_actions_keep_when_future():
    a = bypass.plan_monthly_actions([_row(expires_at=_FUT)], _NOW, _GRID)[0]
    assert a["action"] == "keep" and a["charge"] == Decimal("0")
    assert a["new_expiry"] is None


def test_monthly_actions_renew_charges_and_extends():
    a = bypass.plan_monthly_actions([_row(user_count=2, balance=1000)], _NOW, _GRID)[0]
    assert a["action"] == "renew" and a["charge"] == Decimal("350")
    # _NOW=5 сен 12:00, expires_at протух → база=now → 5 окт 12:00 (тот же день +1 мес)
    assert a["new_expiry"] == datetime(2026, 10, 5, 12, 0, 0)


def test_monthly_actions_expire_low_balance():
    a = bypass.plan_monthly_actions([_row(user_count=6, balance=100)], _NOW, _GRID)[0]
    assert a["action"] == "expire" and a["new_expiry"] is None


def test_monthly_actions_expire_autorenew_off():
    a = bypass.plan_monthly_actions([_row(auto_renew=False)], _NOW, _GRID)[0]
    assert a["action"] == "expire"


def test_monthly_actions_expire_tier_without_price():
    # Тир 3 отсутствует в сетке ТАРИФА этого устройства (_row → price_tiers=_GRID,
    # а _GRID тройку пропускает) → bypass_price None → expire.
    a = bypass.plan_monthly_actions([_row(user_count=3, balance=99999)], _NOW)[0]
    assert a["action"] == "expire"


def test_monthly_actions_price_from_plan_grid_not_global():
    """Окт-2026: ночной биллинг берёт цену ИСКЛЮЧИТЕЛЬНО из сетки тарифа
    (row.price_tiers), НЕ из глобальной _GRID. Тир 3 есть в сетке ТАРИФА (450₽),
    хотя в дефолтной _GRID его нет → renew, не expire (боевой баг: раньше воркер
    считал по глобальной сетке и экспарил тир-3 устройства)."""
    a = bypass.plan_monthly_actions(
        [_row(user_count=3, balance=1000, price_tiers={"3": 450})], _NOW)[0]
    assert a["action"] == "renew" and a["charge"] == Decimal("450")
    # Сырая JSONB-строка сетки тарифа (как из asyncpg) — тоже работает.
    a2 = bypass.plan_monthly_actions(
        [_row(user_count=3, balance=1000, price_tiers='{"3": 450}')], _NOW)[0]
    assert a2["action"] == "renew" and a2["charge"] == Decimal("450")
    # Нет сетки у тарифа → тир не продаётся → expire (НЕ откат на глобальную).
    b = bypass.plan_monthly_actions(
        [_row(user_count=1, balance=1000, price_tiers=None)], _NOW)[0]
    assert b["action"] == "expire"


def test_monthly_actions_new_device_none_expiry_renews():
    a = bypass.plan_monthly_actions([_row(expires_at=None)], _NOW, _GRID)[0]
    assert a["action"] == "renew" and a["charge"] == Decimal("200")


# ── Ленивая активация: приостановленную месячную воркер НЕ воскрешает ──────────
def test_monthly_actions_deferred_holds_paused():
    # deferred=True + was_paused → 'hold' (no-op), даже если баланса хватало бы на
    # renew: возобновление приостановленной месячной — ТОЛЬКО по /sub, не ночью.
    a = bypass.plan_monthly_actions(
        [_row(was_paused=True, balance=100000)], _NOW, _GRID, deferred=True)[0]
    assert a["action"] == "hold" and a["charge"] == Decimal("0")
    assert a["new_expiry"] is None


def test_monthly_actions_deferred_active_still_renews():
    # deferred=True, но подписка НЕ на паузе (обычный авто-ренью используемой) →
    # продлеваем как прежде (это не воскрешение мёртвой).
    a = bypass.plan_monthly_actions(
        [_row(was_paused=False, user_count=2, balance=1000)], _NOW, _GRID,
        deferred=True)[0]
    assert a["action"] == "renew" and a["charge"] == Decimal("350")


def test_monthly_actions_flag_off_resumes_paused_as_before():
    # Флаг OFF (deferred=False, дефолт) → прежнее поведение: приостановленную
    # месячную с балансом воркер воскрешает (renew). Обратная совместимость.
    a = bypass.plan_monthly_actions(
        [_row(was_paused=True, user_count=2, balance=1000)], _NOW, _GRID)[0]
    assert a["action"] == "renew" and a["charge"] == Decimal("350")


# ── отложенное удаление месячной (delete_on_expiry) ───────────────────────────
def test_monthly_actions_delete_on_expiry_expired():
    # Помечена «Удалить» и месяц истёк → 'delete' (а не expire/pause), без списания.
    a = bypass.plan_monthly_actions(
        [_row(auto_renew=False, delete_on_expiry=True)], _NOW, _GRID)[0]
    assert a["action"] == "delete" and a["charge"] == Decimal("0")
    assert a["new_expiry"] is None


def test_monthly_actions_delete_on_expiry_future_keeps():
    # Помечена «Удалить», но месяц ещё НЕ истёк → 'keep' (доживает оплаченный период).
    a = bypass.plan_monthly_actions(
        [_row(expires_at=_FUT, auto_renew=False, delete_on_expiry=True)],
        _NOW, _GRID)[0]
    assert a["action"] == "keep"


def test_monthly_actions_delete_on_expiry_overrides_hold():
    # deferred + was_paused обычно 'hold'; delete_on_expiry перебивает → 'delete'
    # (истёкшая помеченная подписка удаляется, а не висит на паузе).
    a = bypass.plan_monthly_actions(
        [_row(auto_renew=False, was_paused=True, delete_on_expiry=True)],
        _NOW, _GRID, deferred=True)[0]
    assert a["action"] == "delete"


# ── monthly_expire_note: запись «стоп месячной подписки» в историю ───────────
def test_expire_note_underfunded_calls_topup():
    title, desc = bypass.monthly_expire_note("0534", auto_renew=True)
    assert title == "Месячная подписка остановлена"
    assert "0534" in desc
    assert "Недостаточно средств" in desc and "Пополните счёт" in desc


def test_expire_note_autorenew_off_no_topup():
    title, desc = bypass.monthly_expire_note("0534", auto_renew=False)
    assert "Автопродление выключено" in desc
    assert "Пополните" not in desc


def test_expire_note_missing_short_safe_default():
    _, desc = bypass.monthly_expire_note(None, auto_renew=True)
    assert "—" in desc


# ── monthly_renew_note: реальный тариф + число юзеров (не хардкод «Обход/БС») ──
def test_renew_note_shows_plan_and_users():
    title, desc = bypass.monthly_renew_note("СВОБОДА", "4B35", 5)
    assert title == "СВОБОДА — месяц"            # реальный тариф, НЕ «Обход/БС — месяц»
    assert "4B35" in desc and "5 устройств" in desc


def test_renew_note_defaults_safe():
    title, desc = bypass.monthly_renew_note("", None, None)
    assert title == "Месячная подписка — месяц"
    assert "—" in desc and "1 устройство" in desc


# ── monthly_resume_price: «Возобновить» месячного = месяц по сетке ───────────
def test_resume_price_from_plan_grid():
    # Цена возобновления = месяц по сетке ТАРИФА (2-й арг), НЕ подневная pro-rata.
    assert bypass.monthly_resume_price(1, _GRID) == Decimal("200")
    assert bypass.monthly_resume_price(2, _GRID) == Decimal("350")


def test_resume_price_plan_grid_is_sole_source():
    # Окт-2026: сетка ТАРИФА — единственный источник; глобальная (3-й арг) игнорится.
    assert bypass.monthly_resume_price(1, {"1": 250}, _GRID) == Decimal("250")
    # Нет сетки у тарифа → None (возобновление недоступно), БЕЗ отката на _GRID.
    assert bypass.monthly_resume_price(1, None, _GRID) is None


def test_resume_price_tier_gap_none():
    # Тир отсутствует в сетке ТАРИФА (_GRID пропускает 3) → None → недоступно.
    assert bypass.monthly_resume_price(3, _GRID) is None


# ── monthly_resume_on_topup: мгновенное возобновление при пополнении ──────────
def test_resume_on_topup_enough_balance():
    assert bypass.monthly_resume_on_topup(Decimal("200"), 200) is True
    assert bypass.monthly_resume_on_topup(Decimal("200"), 199.99) is False


def test_resume_on_topup_free_plan_never():
    # СВОБОДА (price 0/None) — НЕ воскрешаем на пополнение (боевой баг).
    assert bypass.monthly_resume_on_topup(Decimal("0"), 10000) is False
    assert bypass.monthly_resume_on_topup(None, 10000) is False


def test_resume_on_topup_negative_or_bad():
    assert bypass.monthly_resume_on_topup(Decimal("-5"), 10000) is False
    assert bypass.monthly_resume_on_topup("garbage", 10000) is False


# ── quota_bytes / bypass_limits: провижн-лимиты BS-устройства ────────────────
def test_quota_bytes():
    assert bypass.quota_bytes(20) == 20 * 1024 ** 3
    assert bypass.quota_bytes(0) == 0
    assert bypass.quota_bytes(None) == 0
    assert bypass.quota_bytes(-5) == 0
    # дробная квота бонус-тарифа (0.5 ГБ) → ровно половина ГБ в байтах
    assert bypass.quota_bytes(0.5) == 1024 ** 3 // 2
    assert bypass.quota_bytes("0.5") == 1024 ** 3 // 2
    assert bypass.quota_bytes(2.5) == int(round(2.5 * 1024 ** 3))


def test_bypass_limits_hard_stop_and_no_ip():
    lim = bypass.bypass_limits(20, 0)
    assert lim["totalGB"] == 20 * 1024 ** 3   # hard-stop квоты
    assert lim["limitIp"] == 0                # обход по xHWID, не по IP


def test_bypass_limits_includes_bonus():
    lim = bypass.bypass_limits(20, 10)        # тариф 20 + докупка 10
    assert lim["totalGB"] == 30 * 1024 ** 3


# ── effective_tier_prices / round-robin фронтов / front_params ───────────────
def test_effective_tier_prices_plan_only_no_default_fallback():
    # Требование владельца (окт-2026): тиры ТОЛЬКО из тарифа, без отката на дефолт.
    assert bypass.effective_tier_prices({"1": 250}, _GRID) == {"1": 250}
    assert bypass.effective_tier_prices(None, _GRID) == {}   # нет сетки тарифа → пусто (НЕ _GRID!)
    assert bypass.effective_tier_prices({}, _GRID) == {}     # пустая сетка тарифа → пусто
    assert bypass.effective_tier_prices({"3": 450}) == {"3": 450}  # default_grid не обязателен


def test_effective_tier_prices_parses_raw_jsonb_string():
    """Боевой баг окт-2026: price_tiers приходил СЫРОЙ JSONB-строкой (asyncpg не
    декодит JSONB), effective_tier_prices видел не-dict → терял сетку тарифа.
    У тарифа свой тир 3 (450₽) → месячная активация падала `tier_unavailable`.
    Фикс: строка декодится внутри. Тест = бой (activate_device/plan_monthly_actions
    передают сюда именно сырую строку из p.price_tiers)."""
    plan_json = '{"1": 200, "2": 350, "3": 450, "4": 500}'  # у тарифа тир 3 ЕСТЬ
    grid = bypass.effective_tier_prices(plan_json)
    assert bypass.bypass_price(3, grid) == Decimal("450")    # до фикса было None
    assert bypass.bypass_price(1, grid) == Decimal("200")
    # dict возвращается как есть; битая/пустая/не-dict-JSON строка → пусто (НЕ дефолт)
    assert bypass.effective_tier_prices({"3": 450}) == {"3": 450}
    assert bypass.effective_tier_prices("not json", _GRID) == {}
    assert bypass.effective_tier_prices("", _GRID) == {}
    assert bypass.effective_tier_prices("[1, 2, 3]", _GRID) == {}  # JSON, но не dict


def test_plan_sellable():
    # Подневный — всегда продаётся (цена price_per_day).
    assert bypass.plan_sellable({"billing_period": "day", "price_per_day": 2}) is True
    assert bypass.plan_sellable({"billing_period": "day"}) is True
    assert bypass.plan_sellable({}) is True  # деф. 'day'
    # Месячный с сеткой — продаётся (dict и сырая JSONB-строка).
    assert bypass.plan_sellable({"billing_period": "month", "price_tiers": {"1": 200}}) is True
    assert bypass.plan_sellable({"billing_period": "month", "price_tiers": '{"1": 200}'}) is True
    # Месячный БЕЗ сетки / пустая сетка — КРИВОЙ, клиенту не показываем.
    assert bypass.plan_sellable({"billing_period": "month", "price_tiers": None}) is False
    assert bypass.plan_sellable({"billing_period": "month", "price_tiers": {}}) is False
    assert bypass.plan_sellable({"billing_period": "month"}) is False
    # Нет привязанных нод (has_binding=False) → не продаётся, даже валидный тариф.
    assert bypass.plan_sellable({"billing_period": "day", "price_per_day": 2}, has_binding=False) is False
    assert bypass.plan_sellable({"billing_period": "month", "price_tiers": {"1": 200}}, has_binding=False) is False
    # has_binding=True (дефолт) — поведение как выше.
    assert bypass.plan_sellable({"billing_period": "day"}, has_binding=True) is True


def test_tiers_missing_for_devices():
    new_grid = {"1": 200, "2": 350}  # тира 3 в НОВОЙ сетке НЕТ
    # Устройства используют тиры 1 и 3 → тир 3 осиротел (его убирать нельзя).
    assert bypass.tiers_missing_for_devices(new_grid, [1, 3]) == [3]
    assert bypass.tiers_missing_for_devices(new_grid, [1, 2]) == []       # все покрыты
    assert bypass.tiers_missing_for_devices(new_grid, [3, 3, 4]) == [3, 4]  # дедуп + сорт
    assert bypass.tiers_missing_for_devices({}, [1]) == [1]               # пустая сетка → всё осиротело
    assert bypass.tiers_missing_for_devices('{"1": 200, "3": 450}', [3]) == []  # сырая JSONB-строка, тир есть
    assert bypass.tiers_missing_for_devices(new_grid, []) == []           # нет устройств → ок
    assert bypass.tiers_missing_for_devices(new_grid, [None, "x", 2]) == []  # мусор игнорится


def test_normalize_price_tiers():
    # dict {N: цена} — целые N≥1, числовые цены ≥0; мусор отбрасываем.
    assert bypass.normalize_price_tiers({"1": 200, "2": "350", 4: 480}) == {
        "1": 200.0, "2": 350.0, "4": 480.0}
    assert bypass.normalize_price_tiers({"0": 100, "-1": 50, "x": 9}) == {}
    # список пар и список объектов
    assert bypass.normalize_price_tiers([[1, 200], [2, 350]]) == {"1": 200.0, "2": 350.0}
    assert bypass.normalize_price_tiers([{"n": 5, "price": 550}]) == {"5": 550.0}
    # пусто/мусор → {}
    assert bypass.normalize_price_tiers(None) == {}
    assert bypass.normalize_price_tiers("nope") == {}


def test_pick_front_round_robin():
    fs = [{"domain": "a"}, {"domain": "b"}, {"domain": "c"}]
    assert bypass.pick_front_round_robin(fs, 0)["domain"] == "a"
    assert bypass.pick_front_round_robin(fs, 1)["domain"] == "b"
    assert bypass.pick_front_round_robin(fs, 3)["domain"] == "a"   # по кругу
    assert bypass.pick_front_round_robin([], 5) is None


def test_front_params_merge_over_defaults():
    defaults = {"path": "/api-test", "uplink_method": "OPTIONS", "xPaddingKey": "dc"}
    front = {"uplink_method": "GET", "params": {"xPaddingKey": "zz", "path": "/x"}}
    out = bypass.front_params(front, defaults)
    assert out["uplink_method"] == "GET"      # колонка перекрывает
    assert out["xPaddingKey"] == "zz"          # params перекрывает
    assert out["path"] == "/x"
    # без фронта — дефолты как есть
    assert bypass.front_params(None, defaults) == defaults


def test_front_params_uplink_post_tspu():
    # POST для обхода ТСПУ (глушит OPTIONS-аплоад на LTE). front_params — общий
    # резолвер JSON- и plain-подписки обхода (после фикса _bypass_plain_links).
    defaults = {"uplink_method": "OPTIONS", "padding_key": "dc"}
    # (1) колонка cdn_fronts.uplink_method = POST
    col = bypass.front_params({"uplink_method": "POST", "params": {}}, defaults)
    assert col["uplink_method"] == "POST"
    # (2) прямой camelCase-оверрайд в params — кладётся как есть; оба эмиттера
    #     (build_cdn_outbound + _bypass_plain_links) применяют его как xhttp-оверрайд.
    cam = bypass.front_params(
        {"uplink_method": "OPTIONS", "params": {"uplinkHTTPMethod": "POST"}}, defaults)
    assert cam["uplinkHTTPMethod"] == "POST"


def test_split_fronts_by_testing():
    fronts = [
        {"domain": "cdn.siha.one"},                        # боевой (testing отсутствует)
        {"domain": "edge-sel.siha.lat", "testing": True},  # тестовый
        {"testing": True},                                  # без domain → отброшен
        {"domain": "tw.siha.one", "testing": False},       # боевой
    ]
    prod, test = bypass.split_fronts_by_testing(fronts)
    assert [f["domain"] for f in prod] == ["cdn.siha.one", "tw.siha.one"]
    assert [f["domain"] for f in test] == ["edge-sel.siha.lat"]
    assert bypass.split_fronts_by_testing(None) == ([], [])


def test_testing_front_containers():
    defaults = {"uplink_method": "OPTIONS", "padding_key": "dc"}
    test_fronts = [
        {"domain": "edge-sel.siha.lat", "origin_server_id": 5, "testing": True,
         "uplink_method": "POST", "params": {}},
        {"domain": "tw.siha.one", "origin_server_id": 5, "testing": True, "params": {}},
        {"domain": "other.siha.one", "origin_server_id": 9, "testing": True, "params": {}},
    ]
    out = bypass.testing_front_containers(test_fronts, 5, path="/x",
                                         defaults=defaults, name="Тестирование")
    # только фронты origin=5, по контейнеру на каждый; имена суффиксируются (их >1)
    assert [c["name"] for c in out] == ["Тестирование-1", "Тестирование-2"]
    assert [c["front_domain"] for c in out] == ["edge-sel.siha.lat", "tw.siha.one"]
    assert out[0]["front_params"]["uplink_method"] == "POST"   # колонка перекрыла дефолт
    assert all(c["path"] == "/x" for c in out)
    # один тестовый фронт ноды → без суффикса
    one = bypass.testing_front_containers(
        [test_fronts[2]], 9, path="/x", defaults=defaults, name="Тестирование")
    assert [c["name"] for c in one] == ["Тестирование"]
    # нет path (у origin нет размеченных входов) → пусто
    assert bypass.testing_front_containers(test_fronts, 5, path=None,
                                           defaults=defaults, name="Тестирование") == []
    # нет тестовых фронтов этой ноды → пусто
    assert bypass.testing_front_containers(test_fronts, 999, path="/x",
                                           defaults=defaults, name="Тестирование") == []


def test_testing_front_containers_test_path():
    """Пер-фронт test_path: валидный путь перекрывает СВОБОДА-вход, невалидный —
    фолбэк на него; valid_paths=None — путь применяется как есть."""
    defaults = {"uplink_method": "OPTIONS"}
    fronts = [
        {"domain": "a.tld", "origin_server_id": 5, "testing": True,
         "test_path": "/exit-7", "params": {}},   # валиден → свой путь
        {"domain": "b.tld", "origin_server_id": 5, "testing": True,
         "test_path": "/nope", "params": {}},      # невалиден → СВОБОДА
        {"domain": "c.tld", "origin_server_id": 5, "testing": True,
         "params": {}},                             # без test_path → СВОБОДА
    ]
    valid = {"/exit-7", "/svoboda"}
    out = bypass.testing_front_containers(
        fronts, 5, path="/svoboda", defaults=defaults, name="Тест", valid_paths=valid)
    paths = {c["front_domain"]: c["path"] for c in out}
    assert paths == {"a.tld": "/exit-7",   # test_path валиден
                     "b.tld": "/svoboda",  # test_path невалиден → фолбэк
                     "c.tld": "/svoboda"}  # нет test_path → СВОБОДА
    # valid_paths=None → test_path применяется без проверки существования
    out2 = bypass.testing_front_containers(
        [fronts[0]], 5, path="/svoboda", defaults=defaults, name="Тест", valid_paths=None)
    assert out2[0]["path"] == "/exit-7"
    # валидный test_path работает ДАЖЕ без СВОБОДЫ (path=None)
    out3 = bypass.testing_front_containers(
        [fronts[0]], 5, path=None, defaults=defaults, name="Тест", valid_paths=valid)
    assert [c["path"] for c in out3] == ["/exit-7"]
    # test_path невалиден И нет СВОБОДЫ → фронт пропускается (нет годного пути)
    out4 = bypass.testing_front_containers(
        [fronts[1]], 5, path=None, defaults=defaults, name="Тест", valid_paths=valid)
    assert out4 == []


def test_testing_front_containers_test_uuid():
    """test_uuid → контейнер несёт этот UUID (xray_json использует его вместо
    UUID устройства); пусто → None (берётся UUID устройства)."""
    defaults = {"uplink_method": "OPTIONS"}
    fronts = [
        {"domain": "a.tld", "origin_server_id": 5, "testing": True,
         "test_uuid": "11111111-1111-1111-1111-111111111111", "params": {}},
        {"domain": "b.tld", "origin_server_id": 5, "testing": True, "params": {}},
    ]
    out = bypass.testing_front_containers(
        fronts, 5, path="/sv", defaults=defaults, name="Тест")
    by_dom = {c["front_domain"]: c["uuid"] for c in out}
    assert by_dom["a.tld"] == "11111111-1111-1111-1111-111111111111"
    assert by_dom["b.tld"] is None   # нет test_uuid → UUID устройства (в web.py)


# ── resolve_origin_fronts: origin-нода → CDN-фронт (round-robin + стики) ──────
_DEF = {"path": "/api-test", "uplink_method": "OPTIONS", "padding_key": "dc"}
_RF = [
    {"id": 1, "domain": "cdn1.siha.one", "origin_server_id": 10, "params": {}},
    {"id": 2, "domain": "cdn2.siha.one", "origin_server_id": 10, "params": {"path": "/p2"}},
    {"id": 3, "domain": "cdnX.siha.one", "origin_server_id": 99, "params": {}},
]


def test_resolve_origin_fronts_round_robin_and_persist():
    # counter=0 → первый фронт ноды 10; стики ещё нет → persist его id.
    m, persist = bypass.resolve_origin_fronts({10}, _RF, None, 0, _DEF)
    assert m[10]["front_domain"] == "cdn1.siha.one"
    assert m[10]["front_id"] == 1
    assert persist == 1
    assert m[10]["params"]["path"] == "/api-test"   # из defaults
    # counter=1 → второй фронт по кругу, его params перекрывают path.
    m2, _ = bypass.resolve_origin_fronts({10}, _RF, None, 1, _DEF)
    assert m2[10]["front_domain"] == "cdn2.siha.one"
    assert m2[10]["params"]["path"] == "/p2"


def test_resolve_origin_fronts_sticky_pins():
    # sticky=2 принадлежит ноде 10 → используем его, round-robin игнорим, persist None.
    m, persist = bypass.resolve_origin_fronts({10}, _RF, 2, 0, _DEF)
    assert m[10]["front_id"] == 2
    assert persist is None


def test_resolve_origin_fronts_sticky_invalid_falls_back():
    # sticky=777 нет среди фронтов → round-robin + persist нового.
    m, persist = bypass.resolve_origin_fronts({10}, _RF, 777, 0, _DEF)
    assert m[10]["front_id"] == 1
    assert persist == 1


def test_resolve_origin_fronts_origin_without_front_skipped():
    # нода 55 без фронтов → её нет в карте.
    m, persist = bypass.resolve_origin_fronts({55}, _RF, None, 0, _DEF)
    assert m == {}
    assert persist is None


# ── parse_conn_marker / bypass_render_plan (обход-маркеры) ───────────────────
def test_parse_conn_marker():
    assert bypass.parse_conn_marker("from-cdn | #3") == {
        "name": "from-cdn", "kind": "exit", "exit_id": 3}
    assert bypass.parse_conn_marker("Проводной | only") == {
        "name": "Проводной", "kind": "only", "exit_id": None}
    assert bypass.parse_conn_marker("X | double") == {
        "name": "X", "kind": "double", "exit_id": None}
    # регистр директивы игнорируем
    assert bypass.parse_conn_marker("Y | ONLY")["kind"] == "only"
    # нет директивы → normal, имя = весь remark
    r = bypass.parse_conn_marker("Нидерланды")
    assert r["kind"] == "normal" and r["name"] == "Нидерланды"
    # мусор после | → тоже normal (имя целиком)
    assert bypass.parse_conn_marker("A | B")["kind"] == "normal"
    # 3x-ui дописывает "-<email>" к remark в клиентской ссылке — терпим суффикс
    assert bypass.parse_conn_marker("from-cdn | #4-6727982_8D30") == {
        "name": "from-cdn", "kind": "exit", "exit_id": 4}
    assert bypass.parse_conn_marker("Проводной | only-6727982_8D30") == {
        "name": "Проводной", "kind": "only", "exit_id": None}
    assert bypass.parse_conn_marker("X | double-abc_DEF")["kind"] == "double"
    # | pool — спец-подключение только для пула подключений (Gemini и т.п.)
    assert bypass.parse_conn_marker("Gemini xHTTP | pool") == {
        "name": "Gemini xHTTP", "kind": "pool", "exit_id": None}
    assert bypass.parse_conn_marker("Gemini | POOL-6727982_8D30")["kind"] == "pool"
    assert bypass.parse_conn_marker("Gemini | pool")["name"] == "Gemini"
    # многозначный exit_id с суффиксом
    assert bypass.parse_conn_marker("o | #42-mail")["exit_id"] == 42
    # Правило админа (окт-2026): РЕАЛЬНЫЙ exit = «<имя> | #<id>» (Нидерланды | #1);
    # ТЕСТОВЫЙ/служебный вход НЕ содержит ни '|', ни '#' → kind='normal' (клиенту
    # как exit НЕ отдаётся, в авто-дубли/СВОБОДУ/plain не попадает).
    assert bypass.parse_conn_marker("Нидерланды | #1") == {
        "name": "Нидерланды", "kind": "exit", "exit_id": 1}
    assert bypass.parse_conn_marker("Тестовый вход")["kind"] == "normal"
    assert bypass.parse_conn_marker("Gemini xHTTP test")["kind"] == "normal"
    # даже если есть '#' но нет '|' (или наоборот) — это НЕ exit (нужны оба маркера)
    assert bypass.parse_conn_marker("test #5")["kind"] == "normal"
    assert bypass.parse_conn_marker("origin pipe only")["kind"] == "normal"
    # ── Маркер ШАБЛОНА `| @tpl<id>` ОРТОГОНАЛЕН директиве (ставит apply-templates в КОНЕЦ).
    # Он не должен ломать распознавание pool/#id/only/double (был бы 'normal' без фикса).
    assert bypass.parse_conn_marker("🇳🇱 🎮 GAMING 🎮 | pool | @tpl3") == {
        "name": "🇳🇱 🎮 GAMING 🎮", "kind": "pool", "exit_id": None}
    assert bypass.parse_conn_marker("from-cdn | #3 | @tpl7") == {
        "name": "from-cdn", "kind": "exit", "exit_id": 3}
    assert bypass.parse_conn_marker("X | only | @tpl2")["kind"] == "only"
    # @tpl-хвост + 3x-ui суффикс "-<email>" в клиентской ссылке
    assert bypass.parse_conn_marker("Gemini | pool | @tpl5-6727982_8D30") == {
        "name": "Gemini", "kind": "pool", "exit_id": None}
    # обычный инбаунд из шаблона (без директивы) → normal, имя БЕЗ @tpl-хвоста
    assert bypass.parse_conn_marker("🇳🇱 NL xHTTP | @tpl2") == {
        "name": "🇳🇱 NL xHTTP", "kind": "normal", "exit_id": None}


def test_bypass_render_plan():
    ibs = [
        {"exit_id": 3, "path": "/lv", "name": "from-cdn"},
        {"exit_id": 5, "path": "/nl", "name": "from-cdn"},
    ]
    # 1) ни один assigned не совпал → нет дублей, СВОБОДА из первого входа
    p = bypass.bypass_render_plan({99}, ibs)
    assert p["auto_exits"] == {}
    assert p["svoboda"]["exit_id"] == 3
    # 2) совпал один (Латвия=3) → дубль 3 + СВОБОДА через ДРУГОЙ exit (5, не 3)
    p = bypass.bypass_render_plan({3, 99}, ibs)
    assert set(p["auto_exits"]) == {3}
    assert p["svoboda"]["exit_id"] == 5           # не дублирует авто-exit 3
    # 3) совпали оба → дублируются оба, свободных exit'ов нет → фолбэк на первый авто
    p = bypass.bypass_render_plan({3, 5}, ibs)
    assert set(p["auto_exits"]) == {3, 5}
    assert p["svoboda"]["exit_id"] == 3
    # 4) кейс из прода: 4 exit'а, 2 в авто (2,3) → СВОБОДА из оставшихся (1, не 2/3)
    ibs4 = [{"exit_id": e, "path": f"/e{e}", "name": "from-cdn"} for e in (1, 2, 3, 4)]
    p = bypass.bypass_render_plan({2, 3}, ibs4)
    assert set(p["auto_exits"]) == {2, 3}
    assert p["svoboda"]["exit_id"] == 1           # наименьший НЕ-авто exit
    # нет размеченных входов → пусто
    assert bypass.bypass_render_plan({3}, []) == {"auto_exits": {}, "svoboda": None}


def test_origin_keep_inbound_ids_assigned_plus_svoboda():
    # Кейс из ТЗ: клиенту отданы exit-ноды {1,2,4}; origin имеет from-cdn входы
    # #1..#4 (inbound_id 11..14) + «тест»-инбаунд без маркера (exit_id=None).
    # Ожидаем: авто-дубли для 1,2,4 (inbound 11,12,14) + СВОБОДА = наименьший
    # НЕ-авто exit (3 → inbound 13). Тест-инбаунд (99) исключён.
    origin = [
        {"exit_id": 1, "inbound_id": 11},
        {"exit_id": 2, "inbound_id": 12},
        {"exit_id": 3, "inbound_id": 13},
        {"exit_id": 4, "inbound_id": 14},
        {"exit_id": None, "inbound_id": 99},   # «тест» без | #id → не провижим
    ]
    keep = bypass.origin_keep_inbound_ids({1, 2, 4}, origin)
    assert keep == {11, 12, 13, 14}            # 11,12,14 (авто) + 13 (СВОБОДА)
    assert 99 not in keep


def test_origin_keep_inbound_ids_no_match_svoboda_only():
    # Ни один assigned не совпал → авто-дублей нет, остаётся одна СВОБОДА
    # (наименьший exit = 3 → inbound 13). Только один вход, не все.
    origin = [{"exit_id": 3, "inbound_id": 13}, {"exit_id": 5, "inbound_id": 15}]
    assert bypass.origin_keep_inbound_ids({99}, origin) == {13}


def test_origin_keep_inbound_ids_all_assigned():
    # Все exit'ы совпали с assigned → все в авто, СВОБОДА фолбэкает на первый
    # (3) — он уже в наборе, так что keep = оба входа.
    origin = [{"exit_id": 3, "inbound_id": 13}, {"exit_id": 5, "inbound_id": 15}]
    assert bypass.origin_keep_inbound_ids({3, 5}, origin) == {13, 15}


def test_origin_keep_inbound_ids_failsoft_when_no_markers():
    # Нет ни одного размеченного '| #id' входа (всё «тест») → None = НЕ фильтруем
    # (fail-soft: вызывающий провижнит как раньше, не хуже).
    assert bypass.origin_keep_inbound_ids({1, 2}, [
        {"exit_id": None, "inbound_id": 99},
        {"exit_id": None, "inbound_id": 98},
    ]) is None
    assert bypass.origin_keep_inbound_ids({1, 2}, []) is None
    assert bypass.origin_keep_inbound_ids({1, 2}, None) is None


def test_origin_keep_inbound_ids_empty_assigned_svoboda_not_test():
    # ПУСТОЙ набор assigned (bypass_assigned_exits None → set() в фиксе xray_api окт-2026):
    # авто-дублей нет, остаётся одна СВОБОДА (наименьший exit) — но НЕ «тест»-инбаунд
    # (exit_id=None). Это защищает от бага «клиент на всех входах origin, включая тест»:
    # даже с пустым assigned фильтр оставляет РЕАЛЬНЫЙ exit, а тест исключает.
    origin = [
        {"exit_id": 3, "inbound_id": 13},
        {"exit_id": 5, "inbound_id": 15},
        {"exit_id": None, "inbound_id": 99},   # «тест» без | #id
    ]
    keep = bypass.origin_keep_inbound_ids(set(), origin)
    assert keep == {13}                         # только СВОБОДА (наименьший exit=3)
    assert 99 not in keep                       # тест-инбаунд НЕ провижится


def test_origin_keep_inbound_ids_empty_assigned_gives_svoboda():
    # Нет закреплённых exit'ов (assigned пуст) → авто пусто, но СВОБОДА всё равно
    # одна (первый exit). Так устройство без резолва не остаётся без обхода.
    origin = [{"exit_id": 2, "inbound_id": 12}, {"exit_id": 7, "inbound_id": 17}]
    assert bypass.origin_keep_inbound_ids(set(), origin) == {12}


# ── per-тир override квоты трафика ───────────────────────────────────────────
def test_normalize_quota_tiers_dict():
    # только тиры с override>0 остаются; 0/пусто отбрасываются
    assert bypass.normalize_quota_tiers({"1": 0, "2": 25, "3": ""}) == {"2": 25}


def test_normalize_quota_tiers_list_pairs():
    assert bypass.normalize_quota_tiers([[2, 25], [4, 40], [5, 0]]) == {"2": 25, "4": 40}


def test_normalize_quota_tiers_garbage():
    assert bypass.normalize_quota_tiers(None) == {}
    assert bypass.normalize_quota_tiers("xx") == {}
    assert bypass.normalize_quota_tiers([{"n": "x", "gb": "y"}]) == {}


def test_normalize_quota_tiers_fractional():
    # дробный override квоты (0.5 ГБ) сохраняется, не режется в 0
    assert bypass.normalize_quota_tiers({"2": 0.5, "3": 0}) == {"2": 0.5}


def test_tier_quota_override_wins():
    # общая 20 ГБ, но для 2 чел. — 25
    q = {"2": 25}
    assert bypass.tier_quota_gb(2, q, 20) == 25


def test_tier_quota_fallback_to_default():
    q = {"2": 25}
    assert bypass.tier_quota_gb(1, q, 20) == 20   # для 1 override нет → общая
    assert bypass.tier_quota_gb(3, q, 20) == 20


def test_tier_quota_no_tiers():
    assert bypass.tier_quota_gb(2, None, 20) == 20
    assert bypass.tier_quota_gb(2, {}, 20) == 20


def test_tier_quota_default_none():
    assert bypass.tier_quota_gb(1, None, None) == 0


def test_tier_quota_fractional():
    # дробная общая квота бонус-тарифа (0.5 ГБ) не режется в 0
    assert bypass.tier_quota_gb(1, None, 0.5) == 0.5
    assert bypass.tier_quota_gb(1, None, "0.5") == 0.5
    assert bypass.tier_quota_gb(2, {"2": 2.5}, 20) == 2.5   # дробный override
    assert isinstance(bypass.tier_quota_gb(1, None, 20), int)


# ── перенос докупленного пакета (carry_bonus_gb) ─────────────────────────────
def test_carry_unused_quota_not_carried():
    # квота 20, перенос 3 (totalGB 23), потратил 19 → перенос 3 (не 4):
    # неиспользованная квота НЕ переносится.
    assert bypass.carry_bonus_gb(used_gb=19, base_gb=20, bonus_gb=3) == 3


def test_carry_overage_eats_bonus():
    # потратил 21 (на 1 сверх квоты) → пакет 3−1 = 2.
    assert bypass.carry_bonus_gb(21, 20, 3) == 2


def test_carry_exhausts_bonus():
    # съел всю квоту + весь пакет и больше → перенос 0.
    assert bypass.carry_bonus_gb(30, 20, 3) == 0
    assert bypass.carry_bonus_gb(23, 20, 3) == 0


def test_carry_fresh_purchase_month():
    # купил 10, квота 20, потратил 27 (квота + 7 пакета) → перенос 3.
    assert bypass.carry_bonus_gb(27, 20, 10) == 3


def test_carry_no_bonus():
    assert bypass.carry_bonus_gb(50, 20, 0) == 0


def test_carry_zero_usage_keeps_all():
    assert bypass.carry_bonus_gb(0, 20, 5) == 5


# ── plain-подписка обхода: per-exit хосты + ссылки (ROUND 5) ─────────────────
def test_plain_host_labels_both():
    hl = bypass.plain_host_labels(origin_domain="o.example", cdn_domain="cdn.example",
                                  allowed="own,cdn")
    assert hl == [("o.example", "свой домен"), ("cdn.example", "CDN")]


def test_plain_host_labels_filter_and_empty():
    assert bypass.plain_host_labels(origin_domain="o.x", cdn_domain="c.x",
                                    allowed="cdn") == [("c.x", "CDN")]
    assert bypass.plain_host_labels(origin_domain="o.x", cdn_domain="c.x",
                                    allowed="own") == [("o.x", "свой домен")]
    # пустой cdn-домен (фронтов нет) — пропускаем, даже если cdn запрошен
    assert bypass.plain_host_labels(origin_domain="o.x", cdn_domain="",
                                    allowed="own,cdn") == [("o.x", "свой домен")]
    assert bypass.plain_host_labels(origin_domain="", cdn_domain="",
                                    allowed="own,cdn") == []


def test_build_exit_plain_links_two_hosts():
    from urllib.parse import parse_qs, unquote, urlparse

    import json as _json

    from panel import xray_api
    links = xray_api.build_exit_plain_links(
        "UUID-1", exit_id=3, exit_name="🇺🇸 US", path="/exit-3",
        hosts=[("o.example", "свой домен"), ("cdn.example", "CDN")],
        xhttp_extra={"xPaddingKey": "dc", "uplinkHTTPMethod": "OPTIONS"})
    assert len(links) == 2
    for link, host, label in ((links[0], "o.example", "свой домен"),
                              (links[1], "cdn.example", "CDN")):
        u = urlparse(link)
        assert u.scheme == "vless" and u.hostname == host and u.port == 443
        q = parse_qs(u.query)
        assert q["type"] == ["xhttp"]
        assert q["security"] == ["tls"]        # НЕ none — иначе к nginx origin:443 не подключится
        assert q["path"] == ["/exit-3"]
        assert q["sni"] == [host] and q["host"] == [host]
        assert q["mode"] == ["packet-up"]
        # форк-параметры packet-up (padding/uplink) — в query `extra` (JSON), не плоско
        extra = _json.loads(q["extra"][0])
        assert extra["xPaddingKey"] == "dc" and extra["uplinkHTTPMethod"] == "OPTIONS"
        frag = unquote(u.fragment)
        assert label in frag and "US" in frag


def test_build_exit_plain_links_dedup_host():
    from panel import xray_api
    links = xray_api.build_exit_plain_links(
        "U", exit_id=1, exit_name="X", path="/exit-1",
        hosts=[("same.example", "a"), ("same.example", "b")])
    assert len(links) == 1


# ── цена докупки ГБ (gb_purchase_price) ──────────────────────────────────────
def test_gb_price_basic():
    assert bypass.gb_purchase_price(10, 4.0) == 40.0
    assert bypass.gb_purchase_price(5, 4.0) == 20.0


def test_gb_price_zero_and_none():
    assert bypass.gb_purchase_price(0, 4.0) == 0.0
    assert bypass.gb_purchase_price(None, 4.0) == 0.0
    assert bypass.gb_purchase_price(10, 0) == 0.0


# ── раскладка кнопок докупки (gb_pack_rows) ──────────────────────────────────
def test_gb_pack_rows_layout():
    assert bypass.gb_pack_rows([5]) == [[5]]
    assert bypass.gb_pack_rows([1, 5]) == [[1, 5]]
    assert bypass.gb_pack_rows([1, 5, 10]) == [[1, 5, 10]]
    assert bypass.gb_pack_rows([1, 5, 10, 20]) == [[1, 5], [10, 20]]
    assert bypass.gb_pack_rows([1, 2, 3, 4, 5]) == [[1, 2, 3], [4, 5]]
    assert bypass.gb_pack_rows([]) == []


# ── Роли CDN-фронтов + раздача CDN по авто-дублям (Часть 1) ──
def _F(id, domain, origin, **kw):
    d = {"id": id, "domain": domain, "origin_server_id": origin,
         "role_bypass": True, "role_sub": False, "template": ""}
    d.update(kw)
    return d


def test_bypass_role_fronts_filters():
    fs = [_F(1, "a", 5), _F(2, "b", 5, role_bypass=False), _F(3, "", 5),
          {"id": 4}]  # без домена / мусор — отбрасываем
    out = bypass.bypass_role_fronts(fs)
    assert [f["id"] for f in out] == [1]  # только role_bypass + с доменом


def test_bypass_role_fronts_legacy_default_true():
    # Легаси-строка без колонки role_bypass → считается обходной (прежнее поведение).
    out = bypass.bypass_role_fronts([{"id": 1, "domain": "a", "origin_server_id": 5}])
    assert [f["id"] for f in out] == [1]


def test_sub_role_fronts_filters():
    fs = [_F(1, "a", 5), _F(2, "b", 5, role_sub=True), _F(3, "c", 5, role_sub=True)]
    out = bypass.sub_role_fronts(fs)
    assert [f["id"] for f in out] == [2, 3]


# ── fronts_for_plan: пер-тарифная привязка role_sub-хоста (cdn_front_plans) ──
def test_fronts_for_plan_empty_binding_is_all():
    # Фронт без plan_ids доступен любому тарифу (как edge_domains).
    fs = [{"id": 1, "domain": "a", "plan_ids": []},
          {"id": 2, "domain": "b"}]              # ключа нет → тоже «для всех»
    assert [f["id"] for f in bypass.fronts_for_plan(fs, 7)] == [1, 2]


def test_fronts_for_plan_scoped():
    fs = [{"id": 1, "domain": "a", "plan_ids": [7, 8]},   # тарифу 7 — да
          {"id": 2, "domain": "b", "plan_ids": [9]},      # тарифу 7 — нет
          {"id": 3, "domain": "c", "plan_ids": []}]       # для всех — да
    assert [f["id"] for f in bypass.fronts_for_plan(fs, 7)] == [1, 3]


def test_fronts_for_plan_none_plan_keeps_all():
    fs = [{"id": 1, "domain": "a", "plan_ids": [9]}, {"id": 2, "domain": "b"}]
    assert [f["id"] for f in bypass.fronts_for_plan(fs, None)] == [1, 2]


def test_fronts_for_plan_skips_domainless():
    fs = [{"id": 1, "domain": "", "plan_ids": []}, {"id": 2, "domain": "b"}]
    assert [f["id"] for f in bypass.fronts_for_plan(fs, 7)] == [2]


def test_distribute_two_exits_two_cdns():
    # origin #5 с 2 фронтами, 2 авто-дубля → каждому дублю свой CDN.
    fs = [_F(10, "cdn1", 5), _F(11, "cdn2", 5)]
    primary, by_exit, persist = bypass.distribute_exit_fronts(
        5, fs, [101, 102], None, 0, {})
    assert by_exit[101]["front_domain"] == "cdn1"
    assert by_exit[102]["front_domain"] == "cdn2"
    assert primary["front_domain"] == "cdn1"
    assert persist == 10  # закрепили стартовый фронт


def test_distribute_one_exit_next_in_rotation():
    # 1 авто-дубль → 1 CDN = следующий по кругу (counter=1 → cdn2).
    fs = [_F(10, "cdn1", 5), _F(11, "cdn2", 5)]
    primary, by_exit, persist = bypass.distribute_exit_fronts(
        5, fs, [101], None, 1, {})
    assert by_exit[101]["front_domain"] == "cdn2"
    assert persist == 11


def test_distribute_sticky_pins_start():
    # Закреплённый фронт (sticky) задаёт старт → профиль не прыгает.
    fs = [_F(10, "cdn1", 5), _F(11, "cdn2", 5)]
    primary, by_exit, persist = bypass.distribute_exit_fronts(
        5, fs, [101, 102], 11, 0, {})
    assert by_exit[101]["front_domain"] == "cdn2"  # старт с cdn2 (sticky)
    assert by_exit[102]["front_domain"] == "cdn1"  # wrap
    assert persist is None  # стики уже стоял — не перезаписываем


def test_distribute_no_fronts_for_origin():
    # Фронты другой ноды → пусто (фолбэк наверху: без CDN).
    fs = [_F(10, "cdn1", 7)]
    primary, by_exit, persist = bypass.distribute_exit_fronts(
        5, fs, [101], None, 0, {})
    assert primary is None and by_exit == {} and persist is None


def test_pick_sub_front_rotation_and_sticky():
    fs = [_F(1, "s1", 5, role_sub=True), _F(2, "s2", 5, role_sub=True)]
    # ротация по счётчику
    f, persist = bypass.pick_sub_front(fs, None, 1)
    assert f["domain"] == "s2" and persist == 2
    # стики закреплён → без ротации, без перезаписи
    f2, persist2 = bypass.pick_sub_front(fs, 1, 99)
    assert f2["domain"] == "s1" and persist2 is None
    # нет фронтов → None (URL остаётся на мастере)
    assert bypass.pick_sub_front([], None, 0) == (None, None)


# ── URL подписки: новый путь + хост CDN (Часть 2) ──
def test_valid_sub_path():
    assert bypass.valid_sub_path("Ab3xK9m2") == "Ab3xK9m2"  # 8 букв/цифр
    assert bypass.valid_sub_path("  Ab3xK9m2 ") == "Ab3xK9m2"  # strip
    assert bypass.valid_sub_path("short7") == ""          # <8
    assert bypass.valid_sub_path("toolong123") == ""      # >8
    assert bypass.valid_sub_path("Ab3x-K9m") == ""        # символ
    assert bypass.valid_sub_path("Ab3x/K9m") == ""        # слэш
    assert bypass.valid_sub_path("") == ""
    assert bypass.valid_sub_path("абвгдеёж") == ""        # не ASCII


def test_build_sub_url_legacy_when_disabled():
    # enabled=False → всегда легаси /sub (старые ссылки живут вечно).
    u = bypass.build_sub_url("DID", base_url="https://sihavpn.site/",
                             sub_path="Ab3xK9m2", sub_front_domain="cdn.x", enabled=False)
    assert u == "https://sihavpn.site/sub/DID"


def test_build_sub_url_new_path_on_master_without_front():
    # enabled, SUB_PATH задан, нет CDN-фронта → новый путь на мастере.
    u = bypass.build_sub_url("DID", base_url="https://sihavpn.site",
                             sub_path="Ab3xK9m2", sub_front_domain=None, enabled=True)
    assert u == "https://sihavpn.site/Ab3xK9m2/DID"


def test_build_sub_url_cdn_host():
    # enabled + CDN-фронт → хост = домен CDN, новый путь.
    u = bypass.build_sub_url("DID", base_url="https://sihavpn.site",
                             sub_path="Ab3xK9m2", sub_front_domain="cdn7.example.net",
                             enabled=True)
    assert u == "https://cdn7.example.net/Ab3xK9m2/DID"


def test_build_sub_url_no_path_falls_back_legacy():
    # SUB_PATH пустой (невалидный) → легаси даже при enabled.
    u = bypass.build_sub_url("DID", base_url="https://sihavpn.site",
                             sub_path="", sub_front_domain="cdn.x", enabled=True)
    assert u == "https://sihavpn.site/sub/DID"


# ── forecast_rows: разложение устройств юзера для прогноза остатка ────────────
# ⚠️ Уникальные имена (_FR_NOW/_fr_dev) — в модуле уже есть _NOW (наивный, для
# plan_monthly_actions-тестов); переопределение сломало бы их сравнения дат.
_FR_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _fr_dev(billing_period="day", is_paused=False, is_bonus=False, user_count=1,
            price_tiers=None, plan_price=None, expires_at=None):
    return {"billing_period": billing_period, "is_paused": is_paused,
            "is_bonus": is_bonus, "user_count": user_count,
            "price_tiers": price_tiers, "plan_price": plan_price,
            "expires_at": expires_at}


def test_forecast_rows_daily_sum_active_vs_all():
    rows = [
        _fr_dev(plan_price=3.0),                    # активный подневной
        _fr_dev(plan_price=5.0, is_paused=True),    # приостановленный подневной
        _fr_dev(plan_price=2.0, is_bonus=True),     # бонус — не считается
    ]
    fr = bypass.forecast_rows(rows, now=_FR_NOW)
    assert fr["daily_all"] == 8.0        # 3 + 5 (пауза в дисплее учтена)
    assert fr["daily_active"] == 3.0     # только активный (вход прогноза)
    assert fr["monthly_pairs"] == [] and fr["monthly_days_left"] is None
    assert fr["has_paid"] is True


def test_forecast_rows_daily_null_price_uses_fallback():
    fr = bypass.forecast_rows([_fr_dev(plan_price=None)], price_per_device=4.0,
                              now=_FR_NOW)
    assert fr["daily_active"] == 4.0 and fr["daily_all"] == 4.0


def test_forecast_rows_monthly_active_pair():
    exp = _FR_NOW + timedelta(days=10)
    fr = bypass.forecast_rows(
        [_fr_dev(billing_period="month", user_count=1, price_tiers=_GRID,
                 expires_at=exp)],
        now=_FR_NOW)
    assert fr["monthly_pairs"] == [(10, 200.0)]
    assert fr["monthly_prices"] == [200.0]
    assert fr["monthly_days_left"] == 10
    assert fr["daily_active"] == 0.0 and fr["has_paid"] is True


def test_forecast_rows_monthly_paused_bonus_notier_skipped():
    exp = _FR_NOW + timedelta(days=10)
    rows = [
        _fr_dev(billing_period="month", price_tiers=_GRID, expires_at=exp,
                is_paused=True),
        _fr_dev(billing_period="month", price_tiers=_GRID, expires_at=exp,
                is_bonus=True),
        _fr_dev(billing_period="month", user_count=3, price_tiers=_GRID,
                expires_at=exp),
    ]
    fr = bypass.forecast_rows(rows, now=_FR_NOW)  # тир 3 нет в _GRID → цену не знаем → skip
    assert fr["monthly_pairs"] == [] and fr["monthly_prices"] == []
    assert fr["has_paid"] is False


def test_forecast_rows_empty():
    fr = bypass.forecast_rows([], now=_FR_NOW)
    assert fr == {"daily_all": 0.0, "daily_active": 0.0, "monthly_prices": [],
                  "monthly_pairs": [], "monthly_days_left": None, "has_paid": False}


# ═══════ tier_refund_amount — возврат разницы при снижении цены тира (дек-2026) ═══════


def test_tier_refund_actual_mode_uses_real_spending():
    """`actual` — из фактически списанного вычитаем новую цену тира: вернём ровно
    переплату (кейс владельца: заплатил 350 за 2 места, новая цена 200 → 150)."""
    assert bypass.tier_refund_amount(spent=350, new_price=200) == 150.0
    assert bypass.tier_refund_amount(spent=450, new_price=300) == 150.0
    assert bypass.tier_refund_amount(spent=600, new_price=600) == 0.0   # цена не менялась
    assert bypass.tier_refund_amount(spent=200, new_price=300) == 0.0   # подорожало → не доплачиваем


def test_tier_refund_grid_mode_uses_old_price():
    """`grid` — по таблице (старая цена тира минус новая), фактические деньги не смотрим."""
    assert bypass.tier_refund_amount(spent=0, new_price=200, old_price=350, mode="grid") == 150.0
    assert bypass.tier_refund_amount(spent=999, new_price=500, old_price=550, mode="grid") == 50.0


def test_tier_refund_skips_tiny_and_unknown():
    assert bypass.tier_refund_amount(spent=200.5, new_price=200) == 0.0   # < 1 ₽ — не трогаем баланс
    assert bypass.tier_refund_amount(spent=200.5, new_price=200, min_amount=0.1) == 0.5
    assert bypass.tier_refund_amount(spent=350, new_price=None) == 0.0    # тира нет в сетке
    assert bypass.tier_refund_amount(spent=None, new_price=200) == 0.0    # списаний не нашли
    assert bypass.tier_refund_amount(spent="bad", new_price="bad") == 0.0


def test_tier_refund_rounds_down_to_kopeck():
    assert bypass.tier_refund_amount(spent=350.129, new_price=200) == 150.12


# ── БАЗОВЫЙ тир сетки: «тир 1» больше не синоним базы (дек-2026) ────────────
# Сетка ПРЕМИУМ начинается с 2 мест ({2:200,...,6:500}), поэтому хардкод
# user_count=1 в путях покупки/конверсии дал бы bypass_price→None («Тариф
# недоступен»). База берётся из сетки.
_GRID_2_6 = {"2": 200, "3": 290, "4": 370, "5": 440, "6": 500}


def test_tier_prices_sorted_skips_junk():
    assert bypass.tier_prices_sorted({"2": 200, "x": 1, "0": 5, "3": 290}) == [2, 3]
    assert bypass.tier_prices_sorted(None) == []


def test_min_tier_is_grid_base():
    assert bypass.min_tier(_GRID_2_6) == 2
    assert bypass.min_tier({"1": 200, "2": 350}) == 1
    assert bypass.min_tier({}) is None


def test_tier_for_new_lifts_below_base_to_base():
    # не задан / 1 / 0 → БАЗА сетки (2), а не «1»
    for raw in (None, 0, 1, "1"):
        assert bypass.tier_for_new(raw, _GRID_2_6) == 2
    # цена базы находится → покупка возможна
    assert float(bypass.bypass_price(bypass.tier_for_new(None, _GRID_2_6), _GRID_2_6)) == 200.0


def test_tier_for_new_keeps_requested_tier():
    assert bypass.tier_for_new(4, _GRID_2_6) == 4          # выбран клиентом — уважаем
    assert bypass.tier_for_new(6, _GRID_2_6) == 6


def test_tier_for_new_above_max_stays_unavailable():
    # Выше максимума / в пропуске сетки НЕ подменяем базой (иначе продали бы
    # дешевле запрошенного) — вызывающий получит None и честную ошибку.
    assert bypass.tier_for_new(9, _GRID_2_6) == 9
    assert bypass.bypass_price(9, _GRID_2_6) is None
    assert bypass.tier_for_new(3, {"2": 200, "4": 370}) == 3
    assert bypass.bypass_price(3, {"2": 200, "4": 370}) is None


def test_tier_for_new_without_grid_is_passthrough():
    assert bypass.tier_for_new(None, {}) == 1
    assert bypass.tier_for_new(3, None) == 3


def test_devices_label_russian_plural():
    assert bypass.devices_label(1) == "1 устройство"
    assert bypass.devices_label(2) == "2 устройства"
    assert bypass.devices_label(5) == "5 устройств"
    assert bypass.devices_label(None) == "1 устройство"


# ── возврат режима capped: переплата от СТАРОЙ цены тира ────────────────────
def test_refund_capped_uses_old_price_ceiling():
    # Период оплачен по старой цене 350, новая 200 → вернуть 150.
    assert bypass.tier_refund_amount(
        spent=350, new_price=200, old_price=350, mode="capped") == 150.0
    # Два периода в окне поиска (700) → всё равно возврат за ОДИН период.
    assert bypass.tier_refund_amount(
        spent=700, new_price=200, old_price=350, mode="capped") == 150.0
    # Не платил (подарок/бонус) → ничего не возвращаем.
    assert bypass.tier_refund_amount(
        spent=0, new_price=200, old_price=350, mode="capped") == 0.0
    # Заплатил меньше новой цены → 0 (а не отрицательное).
    assert bypass.tier_refund_amount(
        spent=150, new_price=200, old_price=350, mode="capped") == 0.0
    # Без old_price capped ведёт себя как actual.
    assert bypass.tier_refund_amount(
        spent=350, new_price=200, mode="capped") == 150.0


def test_parse_tier_grid_from_env_string():
    assert bypass.parse_tier_grid("2:200,3:290,4:370,5:440,6:500") == {
        "2": 200.0, "3": 290.0, "4": 370.0, "5": 440.0, "6": 500.0}
    # мусор/пустое/отрицательное/тир 0 — пропускаем, остальное работает
    assert bypass.parse_tier_grid("2:200, x:1, 3:-5, 0:10, ,4:370") == {
        "2": 200.0, "4": 370.0}
    assert bypass.parse_tier_grid("") == {}
    assert bypass.parse_tier_grid(None) == {}
    # квоты тем же парсером
    assert bypass.parse_tier_grid("2:25;3:35") == {"2": 25.0, "3": 35.0}
