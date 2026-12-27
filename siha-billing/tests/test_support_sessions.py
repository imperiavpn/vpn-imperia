"""Поддержка Фаза 3 (операторы/сессии) — ЧИСТЫЕ функции решений. Тест=бой: бот
зовёт ровно эти функции для раздачи/claim/авто-закрытия/приватности."""
from datetime import UTC, datetime, timedelta

from core.config import _HOT_KEYS
from stores import support_store as ss


def _now():
    return datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)


# ─────────── session_topic_title: БЕЗ имени клиента (приватность) ───────────
def test_session_topic_title():
    assert ss.session_topic_title(7) == "Сессия #7"


# ─────────── thread_header_operator: редактировано, БЕЗ контактов ───────────
def test_operator_header_redacts_contacts():
    h = ss.thread_header_operator(
        {"name": "Иван", "username": "ivan", "tg_user_id": 42,
         "user_short": "A1B2C3D", "balance": 150.5}, session_id=7)
    # Контакты НЕ должны утечь оператору:
    assert "Иван" not in h
    assert "ivan" not in h and "@" not in h
    assert "42" not in h          # tg_id скрыт
    # Разрешено: номер сессии, внутренний user_short, баланс:
    assert "Сессия #7" in h
    assert "A1B2C3D" in h
    assert "150.50₽" in h
    assert "скрыт" in h.lower()


def test_operator_header_minimal():
    h = ss.thread_header_operator(None, session_id=3)
    assert "Сессия #3" in h and "скрыт" in h.lower()


# ─────────── has_free_slot ───────────
def test_has_free_slot():
    assert ss.has_free_slot(4, 5) is True
    assert ss.has_free_slot(5, 5) is False
    assert ss.has_free_slot(0, 5) is True


# ─────────── pick_dispatch_targets: отдохнувший первым, затем эскалация ───────────
def _op(uid, mins_ago=None):
    la = None if mins_ago is None else _now() - timedelta(minutes=mins_ago)
    return {"tg_user_id": uid, "last_active_at": la}


def test_dispatch_rested_first_before_escalation():
    # op1 брал 2 мин назад, op2 — 60 мин назад, op3 — никогда.
    free = [_op(1, 2), _op(2, 60), _op(3, None)]
    got = ss.pick_dispatch_targets(free, first_k=1, elapsed_min=0,
                                   escalate_after_min=3)
    # Самый отдохнувший — тот, кто НИКОГДА не брал (op3), затем дольше всех (op2).
    assert got == [3]


def test_dispatch_first_k_two():
    free = [_op(1, 2), _op(2, 60), _op(3, None)]
    got = ss.pick_dispatch_targets(free, first_k=2, elapsed_min=0,
                                   escalate_after_min=3)
    assert got == [3, 2]          # два самых отдохнувших


def test_dispatch_escalation_all():
    free = [_op(1, 2), _op(2, 60), _op(3, None)]
    got = ss.pick_dispatch_targets(free, first_k=1, elapsed_min=5,
                                   escalate_after_min=3)
    assert set(got) == {1, 2, 3}  # прошло 5≥3 мин — всем свободным
    assert got[0] == 3            # порядок всё равно «отдохнувший первым»


def test_dispatch_empty():
    assert ss.pick_dispatch_targets([], first_k=1, elapsed_min=0,
                                    escalate_after_min=3) == []


# ─────────── should_autoclose: оператор ответил последним + клиент молчит ───────────
def test_autoclose_when_operator_last_and_idle():
    s = {"status": "assigned",
         "operator_last_reply_at": _now() - timedelta(hours=13),
         "client_last_msg_at": _now() - timedelta(hours=14)}
    assert ss.should_autoclose(s, _now(), 12) is True


def test_no_autoclose_when_client_wrote_after():
    s = {"status": "assigned",
         "operator_last_reply_at": _now() - timedelta(hours=13),
         "client_last_msg_at": _now() - timedelta(hours=1)}   # клиент написал позже
    assert ss.should_autoclose(s, _now(), 12) is False


def test_no_autoclose_when_not_idle_enough():
    s = {"status": "assigned",
         "operator_last_reply_at": _now() - timedelta(hours=3),
         "client_last_msg_at": None}
    assert ss.should_autoclose(s, _now(), 12) is False


def test_no_autoclose_when_operator_never_replied():
    s = {"status": "assigned", "operator_last_reply_at": None,
         "client_last_msg_at": _now() - timedelta(hours=20)}
    assert ss.should_autoclose(s, _now(), 12) is False


def test_no_autoclose_when_unassigned():
    s = {"status": "unassigned", "operator_last_reply_at": _now() - timedelta(hours=20)}
    assert ss.should_autoclose(s, _now(), 12) is False


# ─────────── should_start_new_session: нет открытой / протухла по гэпу ───────────
def test_new_session_when_none_open():
    assert ss.should_start_new_session(None, _now(), 12) is True


def test_no_new_session_when_fresh_open():
    s = {"client_last_msg_at": _now() - timedelta(hours=1), "opened_at": _now()}
    assert ss.should_start_new_session(s, _now(), 12) is False


def test_new_session_when_open_but_stale():
    s = {"client_last_msg_at": _now() - timedelta(hours=20), "opened_at": _now()}
    assert ss.should_start_new_session(s, _now(), 12) is True


# ─────────── operator_visible: только своя текущая сессия ───────────
def test_operator_visible_same_session():
    assert ss.operator_visible(5, 5) is True


def test_operator_visible_other_session():
    assert ss.operator_visible(5, 4) is False          # старая переписка не видна


def test_operator_visible_none():
    assert ss.operator_visible(5, None) is False
    assert ss.operator_visible(None, 5) is False


# ─────────── config-ключи Ф3 зарегистрированы ───────────
def test_phase3_config_present():
    import core.config as cfg
    assert hasattr(cfg, "SUPPORT_OPERATORS_ENABLED")
    assert cfg.SUPPORT_OPERATOR_MAX_SLOTS >= 1
    # ретеншн архива — hot-reload ключ
    assert "SUPPORT_ARCHIVE_TTL_DAYS" in _HOT_KEYS
