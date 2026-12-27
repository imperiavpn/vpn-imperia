"""Тесты исправлений по аудиту (Фаза 4).

Каждый тест — регресс на конкретную находку: если правку откатят или перепишут
«как было», тест упадёт. Реального Postgres/Redis не требуют.
"""
from __future__ import annotations

import json
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import metrics, utils


# ═════════════ S1: спуфинг X-Forwarded-For ═════════════
# nginx настроен как `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for`:
# то, что прислал клиент, остаётся СЛЕВА, а реальный $remote_addr дописывается
# В КОНЕЦ. Раньше брался левый элемент → клиент подделывал свой IP и обходил
# rate-limit логина/регистрации.

def test_real_ip_ignores_client_spoofed_left_hop():
    # Клиент прислал «X-Forwarded-For: 1.2.3.4», nginx дописал настоящий IP.
    got = utils.pick_real_ip("1.2.3.4, 203.0.113.9", None, "10.0.0.1", trusted_hops=1)
    assert got == "203.0.113.9"          # НЕ подделанный 1.2.3.4


def test_real_ip_prefers_x_real_ip_single_proxy():
    # X-Real-IP наш nginx перезатирает $remote_addr — ему доверяем в первую очередь.
    got = utils.pick_real_ip("1.2.3.4, 203.0.113.9", "203.0.113.9", "10.0.0.1")
    assert got == "203.0.113.9"


def test_real_ip_unchanged_for_legitimate_client():
    """Обратная совместимость: обычный клиент XFF не присылает, nginx создаёт
    заголовок с ОДНИМ элементом — результат совпадает со старым поведением
    (поэтому фикс не инвалидирует admin-куки и не сбивает IP-антифрод)."""
    assert utils.pick_real_ip("203.0.113.9", None, "10.0.0.1") == "203.0.113.9"
    assert utils.pick_real_ip("203.0.113.9", "203.0.113.9", "10.0.0.1") == "203.0.113.9"


def test_real_ip_two_trusted_hops_cdn():
    # CDN → nginx: реальный клиент на позиции -2, X-Real-IP уже промежуточный.
    got = utils.pick_real_ip(
        "1.2.3.4, 198.51.100.7, 203.0.113.9", "203.0.113.9", "10.0.0.1",
        trusted_hops=2,
    )
    assert got == "198.51.100.7"


def test_real_ip_chain_shorter_than_configured():
    # Хопов меньше ожидаемого — берём самый левый известный, не падаем.
    assert utils.pick_real_ip("203.0.113.9", None, "10.0.0.1", trusted_hops=3) == "203.0.113.9"


def test_real_ip_falls_back_to_peer_then_empty():
    assert utils.pick_real_ip(None, None, "10.0.0.1") == "10.0.0.1"
    assert utils.pick_real_ip("", "", "") == ""
    assert utils.pick_real_ip("  ,  ", None, "10.0.0.1") == "10.0.0.1"


# ═════════════ L1: атомарная запись конфигов ═════════════

def test_atomic_write_replaces_content(tmp_path):
    target = tmp_path / "business_settings.json"
    target.write_text('{"A": 1}', encoding="utf-8")
    utils.atomic_write_text(target, '{"A": 2, "B": 3}')
    assert json.loads(target.read_text(encoding="utf-8")) == {"A": 2, "B": 3}


def test_atomic_write_leaves_no_tmp_garbage(tmp_path):
    target = tmp_path / "routing.json"
    utils.atomic_write_text(target, '{"x": 1}')
    assert [p.name for p in tmp_path.iterdir()] == ["routing.json"]


def test_atomic_write_keeps_original_on_failure(tmp_path):
    """Главное свойство: при сбое записи целевой файл остаётся ЦЕЛЫМ и полным.

    Старый `open(path, "w")` усекал файл до нуля ДО записи, поэтому сбой
    (или просто параллельное чтение) оставлял пустой/обрезанный конфиг.
    """
    target = tmp_path / "apps.json"
    target.write_text('{"ok": true}', encoding="utf-8")
    with pytest.raises(UnicodeEncodeError):
        utils.atomic_write_text(target, "\ud800", encoding="utf-8")
    assert target.read_text(encoding="utf-8") == '{"ok": true}'   # не тронут
    assert [p.name for p in tmp_path.iterdir()] == ["apps.json"]  # tmp убран


def test_exclusive_file_lock_is_reentrant_across_calls(tmp_path):
    lock = tmp_path / "x.lock"
    with utils.exclusive_file_lock(lock):
        pass
    with utils.exclusive_file_lock(lock):       # повторный захват после release
        pass


# ── Регрессы Фазы 5 (дефекты, найденные в САМИХ исправлениях) ──

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits need a POSIX filesystem")
def test_atomic_write_preserves_file_mode(tmp_path):
    """РЕГРЕСС: `tempfile.mkstemp` создаёт файл 0600, а `os.replace` переносит
    режим вместе с новым inode — первая же атомарная запись молча превращала
    0644-конфиг в 0600. Сегодня всё работает от root и это незаметно, но после
    планового переезда на dedicated-юзера `siha` читатели (sihaweb/sihabot)
    потеряли бы доступ к файлу, записанному админкой.
    """
    import os
    import stat

    target = tmp_path / "business_settings.json"
    target.write_text('{"A": 1}', encoding="utf-8")
    os.chmod(target, 0o644)
    utils.atomic_write_text(target, '{"A": 2}')
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o644


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits need a POSIX filesystem")
def test_atomic_write_preserves_restrictive_mode(tmp_path):
    # И наоборот: если файл намеренно закрыт (0600) — не «открываем» его.
    import os
    import stat

    target = tmp_path / "secret.json"
    target.write_text("{}", encoding="utf-8")
    os.chmod(target, 0o600)
    utils.atomic_write_text(target, '{"x": 1}')
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits need a POSIX filesystem")
def test_atomic_write_new_file_is_readable(tmp_path):
    # Новый файл — как обычный open() под umask 022, а не 0600 от mkstemp.
    import os
    import stat

    target = tmp_path / "apps.json"
    utils.atomic_write_text(target, "{}")
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o644


def test_valid_ip_normalizes_and_rejects_garbage():
    assert utils._valid_ip("203.0.113.9") == "203.0.113.9"
    assert utils._valid_ip(" 203.0.113.9 ") == "203.0.113.9"
    assert utils._valid_ip("203.0.113.9:5678") == "203.0.113.9"   # порт отрезан
    assert utils._valid_ip("[2001:db8::1]:443") == "2001:db8::1"  # скобки сняты
    assert utils._valid_ip("::1") == "::1"
    # Мусор наружу не выходит:
    assert utils._valid_ip("not-an-ip") == ""
    assert utils._valid_ip("A" * 5000) == ""
    assert utils._valid_ip("999.999.999.999") == ""
    assert utils._valid_ip(None) == ""


def test_real_ip_rejects_garbage_xff_and_falls_back():
    """РЕГРЕСС: значение `real_ip()` уходит в КЛЮЧ Redis-лимитера
    (`rl:b:login_ip:<ip>`), в audit_log и device_ip_log. Без валидации клиент,
    достающий бэкенд напрямую (мимо nginx), мог прислать в XFF произвольный
    мусор любой длины — это и обход rate-limit (новое значение = новый bucket),
    и накачка памяти Redis длинными ключами.
    """
    # Мусор в XFF → проваливаемся к реальному peer'у сокета.
    assert utils.pick_real_ip("A" * 3000, None, "10.0.0.1") == "10.0.0.1"
    assert utils.pick_real_ip("<script>alert(1)</script>", None, "10.0.0.1") == "10.0.0.1"
    # Мусор и в peer → пустая строка, но НЕ мусор.
    assert utils.pick_real_ip("junk", None, "junk") == ""


def test_real_ip_skips_invalid_hop_in_chain():
    # Битый элемент на позиции доверенного хопа — берём следующий валидный
    # кандидат (X-Real-IP), а не возвращаем мусор.
    assert utils.pick_real_ip("1.2.3.4, junk", "203.0.113.9", "10.0.0.1") == "203.0.113.9"


# ═════════════ L2: битый JSON не обнуляет конфиг ═════════════

def test_business_settings_keeps_previous_on_broken_json(tmp_path, monkeypatch):
    from core import business_settings as bs

    cfg = tmp_path / "business_settings.json"
    cfg.write_text('{"BONUS_SUBSCRIBE": 25}', encoding="utf-8")
    monkeypatch.setattr(bs, "PATH", cfg)
    monkeypatch.setattr(bs, "_settings", {}, raising=False)

    bs._load()
    assert bs.get_int("BONUS_SUBSCRIBE", 0) == 25

    cfg.write_text('{"BONUS_SUBSCRIBE": 25', encoding="utf-8")   # оборванный JSON
    bs._load()
    # Раньше здесь было {} → все бизнес-значения молча уезжали в дефолты.
    assert bs.get_int("BONUS_SUBSCRIBE", 0) == 25


def test_business_settings_keeps_previous_when_file_vanishes(tmp_path, monkeypatch):
    from core import business_settings as bs

    cfg = tmp_path / "business_settings.json"
    cfg.write_text('{"MIN_TOPUP_AMOUNT": 70}', encoding="utf-8")
    monkeypatch.setattr(bs, "PATH", cfg)
    monkeypatch.setattr(bs, "_settings", {}, raising=False)
    bs._load()
    cfg.unlink()
    bs._load()
    assert bs.get_int("MIN_TOPUP_AMOUNT", 0) == 70


def test_business_settings_rejects_non_object(tmp_path, monkeypatch):
    from core import business_settings as bs

    cfg = tmp_path / "business_settings.json"
    cfg.write_text('{"MIN_TOPUP_AMOUNT": 70}', encoding="utf-8")
    monkeypatch.setattr(bs, "PATH", cfg)
    monkeypatch.setattr(bs, "_settings", {}, raising=False)
    bs._load()
    cfg.write_text("[1, 2, 3]", encoding="utf-8")   # массив вместо объекта
    bs._load()
    assert bs.get_int("MIN_TOPUP_AMOUNT", 0) == 70


def test_load_if_changed_reloads_only_on_mtime_change(tmp_path, monkeypatch):
    """Страховка от ПОТЕРЯННОГО invalidate: перечитываем по mtime на каждом
    (пере)коннекте подписки, поэтому расхождение настроек между процессами не
    может длиться бесконечно."""
    from core import business_settings as bs

    cfg = tmp_path / "business_settings.json"
    cfg.write_text('{"A": 1}', encoding="utf-8")
    monkeypatch.setattr(bs, "PATH", cfg)
    monkeypatch.setattr(bs, "_settings", {}, raising=False)
    monkeypatch.setattr(bs, "_last_stamp", None, raising=False)

    calls: list[int] = []
    real_load = bs._load
    monkeypatch.setattr(bs, "_load", lambda: (calls.append(1), real_load())[1])

    bs._load_if_changed()
    assert len(calls) == 1
    bs._load_if_changed()          # mtime не менялся → без перечитывания
    assert len(calls) == 1


# ═════════════ L5: потолок write-behind очереди sub:ipq ═════════════

class _FakePipe:
    def __init__(self) -> None:
        self.ops: list[tuple] = []

    def lpush(self, key, val):
        self.ops.append(("lpush", key, val))

    def ltrim(self, key, start, stop):
        self.ops.append(("ltrim", key, start, stop))

    async def execute(self):
        return [1, True]


@pytest.mark.asyncio
async def test_enqueue_ip_write_caps_queue(monkeypatch):
    """LPUSH+LTRIM: очередь не растёт безгранично при деградации воркера.
    Иначе список копился в памяти Redis → OOM валил rate-limit (а он на auth
    fail-open → открывался brute-force), sub_cache и arq разом."""
    from core import config
    from stores import sub_cache

    pipe = _FakePipe()
    redis = MagicMock()
    redis.pipeline = MagicMock(return_value=pipe)
    monkeypatch.setattr(sub_cache, "_get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(config, "SUB_IPQ_MAX_LEN", 1000, raising=False)

    await sub_cache.enqueue_ip_write("dev-1", "203.0.113.9")

    assert [o[0] for o in pipe.ops] == ["lpush", "ltrim"]
    assert pipe.ops[1][2:] == (0, 999)          # LTRIM 0 max_len-1


@pytest.mark.asyncio
async def test_enqueue_ip_write_unlimited_when_zero(monkeypatch):
    from core import config
    from stores import sub_cache

    redis = MagicMock()
    redis.lpush = AsyncMock(return_value=1)
    redis.pipeline = MagicMock(side_effect=AssertionError("pipeline не нужен"))
    monkeypatch.setattr(sub_cache, "_get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(config, "SUB_IPQ_MAX_LEN", 0, raising=False)

    await sub_cache.enqueue_ip_write("dev-1", "203.0.113.9")
    redis.lpush.assert_awaited_once()


# ═════════════ L6: доступ к /metrics ═════════════

def test_metrics_allowlist_disabled_by_default(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "METRICS_ALLOW_IPS", [], raising=False)
    assert metrics.metrics_access_allowed("203.0.113.9") is True


def test_metrics_allowlist_filters(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "METRICS_ALLOW_IPS", ["10.0.0.5"], raising=False)
    assert metrics.metrics_access_allowed("10.0.0.5") is True
    assert metrics.metrics_access_allowed("203.0.113.9") is False
    assert metrics.metrics_access_allowed("") is False


# ═════════════ L7: рассылка — ссылка на task и защита от двойного запуска ═════════════

@pytest.mark.asyncio
async def test_broadcast_start_sets_running_synchronously(monkeypatch):
    """TOCTOU: раньше `running` выставлялся ВНУТРИ _run (после первого await),
    поэтому два быстрых клика запускали ДВЕ параллельные рассылки — каждый
    юзер получал сообщение дважды, а суммарный rate превышал лимит Telegram."""
    import asyncio

    from workers import broadcast

    started = asyncio.Event()

    async def _fake_run(text, buttons=None):
        started.set()
        await asyncio.sleep(0.05)

    monkeypatch.setattr(broadcast, "_run", _fake_run)
    monkeypatch.setattr(broadcast, "_task", None, raising=False)
    broadcast._state["running"] = False

    ok, _ = broadcast.start("привет")
    assert ok is True
    # Флаг виден СРАЗУ, до передачи управления в event loop.
    assert broadcast._state["running"] is True
    ok2, msg2 = broadcast.start("второй раз")
    assert ok2 is False and "уже идёт" in msg2

    # Ссылка на задачу удержана в module-scope (иначе GC мог её собрать).
    assert broadcast._task is not None
    await asyncio.wait_for(started.wait(), timeout=1)
    await broadcast._task
    assert broadcast._state["running"] is False      # снято done-callback'ом


@pytest.mark.asyncio
async def test_broadcast_clears_running_on_crash(monkeypatch):
    """Крах `_run` не должен оставлять running=True навсегда — иначе start()
    вечно отвечает «Рассылка уже идёт» и рассылки мертвы до рестарта."""
    import asyncio

    from workers import broadcast

    async def _boom(text, buttons=None):
        raise RuntimeError("bang")

    monkeypatch.setattr(broadcast, "_run", _boom)
    monkeypatch.setattr(broadcast, "_task", None, raising=False)
    broadcast._state["running"] = False

    ok, _ = broadcast.start("текст")
    assert ok is True
    task = broadcast._task
    with pytest.raises(RuntimeError):
        await task
    await asyncio.sleep(0)               # даём done-callback отработать
    assert broadcast._state["running"] is False
    assert "RuntimeError" in (broadcast._state["last_error"] or "")
