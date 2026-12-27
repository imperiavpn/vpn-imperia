"""Тесты чистой логики Telegram-разблокировки IP админки (stores/admin_unlock)."""
from stores import admin_unlock as au


def test_parse_tg_ids_separators():
    assert au.parse_tg_ids("111, 222;333 444") == {111, 222, 333, 444}
    assert au.parse_tg_ids("") == set()
    assert au.parse_tg_ids("-100500, abc, 7") == {-100500, 7}   # мусор отброшен


def test_tg_allowed():
    assert au.tg_allowed(222, "111,222,333") is True
    assert au.tg_allowed("222", "111,222") is True              # строкой тоже
    assert au.tg_allowed(999, "111,222") is False
    assert au.tg_allowed(111, "") is False                      # пустой список → никому
    assert au.tg_allowed(None, "111") is False


def test_clamp_tier():
    assert au.clamp_tier(2) == 2
    assert au.clamp_tier(5) == 2
    assert au.clamp_tier(1) == 1
    assert au.clamp_tier(0) == 1       # 0 бессмысленно для разблокировки → 1
    assert au.clamp_tier("x") == 2     # дефолт


def test_build_allow_inc_drops_expired():
    now = 1000.0
    entries = [
        {"ip": "1.2.3.4", "tier": 2, "exp": 2000},   # живой
        {"ip": "5.6.7.8", "tier": 1, "exp": 500},     # протух
        {"ip": "9.9.9.9", "tier": 2, "exp": 1500},    # живой
    ]
    out = au.build_allow_inc(entries, now)
    assert "1.2.3.4/32 2;" in out
    assert "9.9.9.9/32 2;" in out
    assert "5.6.7.8" not in out            # протухший выпал
    assert "exp=2000" in out


def test_build_allow_inc_dedup_last_wins():
    now = 0.0
    entries = [
        {"ip": "1.2.3.4", "tier": 1, "exp": 100},
        {"ip": "1.2.3.4", "tier": 2, "exp": 200},   # перезапись
    ]
    out = au.build_allow_inc(entries, now)
    assert out.count("1.2.3.4/32") == 1
    assert "1.2.3.4/32 2;" in out and "exp=200" in out


def test_build_allow_inc_empty_valid():
    out = au.build_allow_inc([], 0.0)
    assert out.startswith("#")            # только заголовок-комментарий
    assert "/32" not in out               # ни одной записи


def test_build_allow_inc_skips_bad_ip():
    out = au.build_allow_inc([{"ip": "not-an-ip", "tier": 2, "exp": 9999}], 0.0)
    assert "/32" not in out


def test_parse_roundtrip():
    now = 100.0
    entries = [{"ip": "1.2.3.4", "tier": 2, "exp": 5000},
               {"ip": "10.0.0.1", "tier": 1, "exp": 6000}]
    text = au.build_allow_inc(entries, now)
    parsed = au.parse_allow_inc(text)
    got = {e["ip"]: (e["tier"], e["exp"]) for e in parsed}
    assert got == {"1.2.3.4": (2, 5000), "10.0.0.1": (1, 6000)}


def test_parse_ignores_comments_and_junk():
    text = "# header\n\n  \nbad line here\n1.2.3.4/32 2;  # exp=777\n"
    parsed = au.parse_allow_inc(text)
    assert parsed == [{"ip": "1.2.3.4", "tier": 2, "exp": 777}]


def test_upsert_entry_replaces_same_ip():
    entries = [{"ip": "1.2.3.4", "tier": 1, "exp": 100}]
    out = au.upsert_entry(entries, "1.2.3.4", 2, 999)
    assert out == [{"ip": "1.2.3.4", "tier": 2, "exp": 999}]
    out2 = au.upsert_entry(out, "5.5.5.5", 2, 50)
    assert len(out2) == 2


def test_valid_token_shape():
    assert au.valid_token_shape("abcDEF-123_xyz") is True
    assert au.valid_token_shape("") is False
    assert au.valid_token_shape("bad token") is False           # пробел
    assert au.valid_token_shape("x" * 200) is False             # слишком длинный
    assert au.valid_token_shape("дроп;table") is False
