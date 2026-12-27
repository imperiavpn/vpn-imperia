"""Тесты чистой логики чистки клиентов на нодах (`stores/node_cleanup.py`).

Ключевое: трогаем ТОЛЬКО per-device emails и их (old); lifeline/bridge-vision/TEST →
'other' → не трогаем (skip-список по построению). (old) → снести. Мигрированный под
длинным → heal. Немигрированный бездействующий без оплаты → удалить.
"""
from datetime import datetime, timedelta

from stores import node_cleanup as nc


# ── classify_email (skip-список по построению) ───────────────────────────────
def test_classify_device_email():
    assert nc.classify_email("A1B2C3D_4E5F") == "device"
    assert nc.classify_email("a1b2c3d_4e5f") == "device"   # регистр любой


def test_classify_old_email():
    assert nc.classify_email("A1B2C3D_4E5F(old)") == "old"
    assert nc.canonical_of_old("A1B2C3D_4E5F(old)") == "A1B2C3D_4E5F"
    assert nc.canonical_of_old("A1B2C3D_4E5F") == ""


def test_classify_special_emails_are_other():
    # Ровно те, что просили не трогать:
    for e in ("lifeline", "bridge-vision", "TEST", "TEST_1", "random-manual", ""):
        assert nc.classify_email(e) == "other", e


# ── node_client_action ───────────────────────────────────────────────────────
def _dev(device_id, client_uuid=None):
    return {"device_id": device_id, "client_uuid": client_uuid}


def test_action_skip_special():
    assert nc.node_client_action("lifeline", "whatever", None) == "skip"
    assert nc.node_client_action("bridge-vision", "x", _dev("d")) == "skip"


def test_action_delete_old():
    assert nc.node_client_action("A1B2C3D_4E5F(old)", "longid", None) == "delete_old"


def test_action_orphan_device_email_no_db():
    assert nc.node_client_action("A1B2C3D_4E5F", "x", None) == "orphan"


def test_action_ok_effective_matches():
    # немигрированное: эффективный = device_id
    assert nc.node_client_action("A1B2C3D_4E5F", "longdevid", _dev("longdevid")) == "ok"
    # мигрированное: эффективный = client_uuid (короткий)
    assert nc.node_client_action("A1B2C3D_4E5F", "abc123hex", _dev("longdevid", "abc123hex")) == "ok"


def test_action_heal_migrated_wrong():
    # мигрирован (client_uuid короткий), а на ноде длинный device_id → heal
    assert nc.node_client_action("A1B2C3D_4E5F", "longdevid",
                                 _dev("longdevid", "abc123short")) == "heal"


def test_action_drift_unmigrated_mismatch():
    # немигрирован, но node_id ≠ device_id — странно → drift (только отчёт)
    assert nc.node_client_action("A1B2C3D_4E5F", "someother", _dev("longdevid")) == "drift"


# ── should_delete_inactive ───────────────────────────────────────────────────
_NOW = datetime(2026, 11, 7, 12, 0, 0)


def test_delete_migrated_never():
    # мигрированное (client_uuid задан) НЕ удаляем здесь
    assert nc.should_delete_inactive("short", None, _NOW - timedelta(days=999),
                                     None, _NOW, 30) is False


def test_delete_inactive_no_online_old_created():
    # немигрирован, онлайна нет, создан 40 дней назад, не оплачен → удалить
    assert nc.should_delete_inactive(None, None, _NOW - timedelta(days=40),
                                     None, _NOW, 30) is True


def test_keep_recent_created_never_online():
    # новое устройство (создано 5 дней назад, онлайна ещё нет) → НЕ удалять
    assert nc.should_delete_inactive(None, None, _NOW - timedelta(days=5),
                                     None, _NOW, 30) is False


def test_keep_recent_online():
    # онлайн был 10 дней назад → активно → не удалять
    assert nc.should_delete_inactive(None, _NOW - timedelta(days=10),
                                     _NOW - timedelta(days=200), None, _NOW, 30) is False


def test_delete_inactive_online_old():
    # онлайн был 45 дней назад, не оплачен → удалить
    assert nc.should_delete_inactive(None, _NOW - timedelta(days=45),
                                     _NOW - timedelta(days=200), None, _NOW, 30) is True


def test_keep_paid_future_even_if_inactive():
    # бездействует, НО оплачено вперёд (expires в будущем) → НЕ удалять
    assert nc.should_delete_inactive(None, _NOW - timedelta(days=99),
                                     _NOW - timedelta(days=200),
                                     _NOW + timedelta(days=5), _NOW, 30) is False


def test_delete_paid_expired_inactive():
    # оплаченный период истёк + бездействует → удалить
    assert nc.should_delete_inactive(None, _NOW - timedelta(days=99),
                                     _NOW - timedelta(days=200),
                                     _NOW - timedelta(days=1), _NOW, 30) is True


def test_threshold_boundary():
    # ровно 30 дней → удалять (>=)
    assert nc.should_delete_inactive(None, _NOW - timedelta(days=30),
                                     _NOW - timedelta(days=200), None, _NOW, 30) is True
    assert nc.should_delete_inactive(None, _NOW - timedelta(days=29),
                                     _NOW - timedelta(days=200), None, _NOW, 30) is False


# ── node_id_state ────────────────────────────────────────────────────────────
def test_node_id_state_missing():
    assert nc.node_id_state(None, _dev("longid")) == "missing"


def test_node_id_state_short():
    assert nc.node_id_state("shortid", _dev("longid", "shortid")) == "short"


def test_node_id_state_long():
    assert nc.node_id_state("longid", _dev("longid", "shortid")) == "long"
    # немигрированное: длинный = норма (но state всё равно 'long')
    assert nc.node_id_state("longid", _dev("longid")) == "long"


def test_node_id_state_other():
    assert nc.node_id_state("alien", _dev("longid", "shortid")) == "other"


# ── diag_device ──────────────────────────────────────────────────────────────
def test_diag_drift_migrated_long_on_one_node():
    # 58925EF_7DED: нода 2 держит длинный, ноды 1/3 короткий → drift на [2]
    dev = {"device_id": "longdevid", "client_uuid": "shortcuid",
           "user_count": 1, "email": "58925EF_7DED"}
    panel = {
        1: {"58925EF_7DED": "shortcuid"},
        2: {"58925EF_7DED": "longdevid"},
        3: {"58925EF_7DED": "shortcuid"},
    }
    d = nc.diag_device(dev, [1, 2, 3], panel)
    assert d["migrated"] is True
    assert d["drift_sids"] == [2]
    assert d["short_sids"] == [1, 3]
    assert d["incomplete"] is True


def test_diag_complete_no_drift():
    dev = {"device_id": "longdevid", "client_uuid": "shortcuid",
           "user_count": 1, "email": "AAAAAAA_BBBB"}
    panel = {1: {"AAAAAAA_BBBB": "shortcuid"}, 2: {"AAAAAAA_BBBB": "shortcuid"}}
    d = nc.diag_device(dev, [1, 2], panel)
    assert d["drift_sids"] == [] and d["incomplete"] is False


def test_diag_unreachable_node_skipped():
    dev = {"device_id": "longdevid", "client_uuid": "shortcuid",
           "user_count": 1, "email": "AAAAAAA_BBBB"}
    panel = {1: {"AAAAAAA_BBBB": "shortcuid"}, 2: None}   # нода 2 недоступна
    d = nc.diag_device(dev, [1, 2], panel)
    assert d["unreachable_sids"] == [2]
    assert d["incomplete"] is False   # по доступным — всё коротко


def test_diag_old_present():
    dev = {"device_id": "longdevid", "client_uuid": "shortcuid",
           "user_count": 2, "email": "AAAAAAA_BBBB"}
    panel = {1: {"AAAAAAA_BBBB": "shortcuid", "AAAAAAA_BBBB(old)": "longdevid"}}
    d = nc.diag_device(dev, [1], panel)
    assert d["old_sids"] == [1] and d["multi"] is True


def test_diag_unmigrated_long_is_norm():
    dev = {"device_id": "longdevid", "client_uuid": None,
           "user_count": 1, "email": "AAAAAAA_BBBB"}
    panel = {1: {"AAAAAAA_BBBB": "longdevid"}}
    d = nc.diag_device(dev, [1], panel)
    assert d["migrated"] is False
    assert d["drift_sids"] == []        # немигрированное — не дрифт
    assert d["long_sids"] == [1]
