"""Тесты чистой логики выбора версий отката (`stores/deploy_versions.py`).

Контекст: откат из админки (одна кнопка + пароль) вместо SSH-команды. Источник
версий — git-теги `prod-ok-*` + «закреплённые» ⭐ (`.deploy/pinned`). Правила
безопасности (тест=бой, тут только чистые решения, без git/подпроцессов):
  • показываем последние `keep` + ВСЕ закреплённые;
  • закреплённые НИКОГДА не удаляются из архива;
  • откатиться можно ТОЛЬКО на версию из показанного списка (граница против
    checkout произвольного ref из веба = RCE).
"""
from stores import deploy_versions as dv


# ── normalize_pinned ─────────────────────────────────────────────────────────
def test_normalize_pinned_none_and_garbage():
    assert dv.normalize_pinned(None) == []
    assert dv.normalize_pinned(123) == []
    assert dv.normalize_pinned({"a": 1}) == []


def test_normalize_pinned_multiline_string():
    raw = "prod-ok-1\nprod-ok-2\n\n  prod-ok-3  \n"
    assert dv.normalize_pinned(raw) == ["prod-ok-1", "prod-ok-2", "prod-ok-3"]


def test_normalize_pinned_comma_string():
    assert dv.normalize_pinned("a, b ,c") == ["a", "b", "c"]


def test_normalize_pinned_skips_comments_and_empty():
    raw = "# заголовок\nprod-ok-1\n#ещё коммент\n\nprod-ok-2"
    assert dv.normalize_pinned(raw) == ["prod-ok-1", "prod-ok-2"]


def test_normalize_pinned_dedup_preserves_order():
    assert dv.normalize_pinned("b\na\nb\na\nc") == ["b", "a", "c"]


def test_normalize_pinned_list_and_set_and_tuple():
    assert dv.normalize_pinned(["x", " y ", "", "x"]) == ["x", "y"]
    assert dv.normalize_pinned(("p", "q")) == ["p", "q"]
    # set — порядок не гарантирован, проверяем множеством
    assert set(dv.normalize_pinned({"m", "n"})) == {"m", "n"}


# ── select_versions ──────────────────────────────────────────────────────────
def _entries(*tags):
    return [{"tag": t, "sha": t[-1]} for t in tags]


def test_select_versions_first_keep_only():
    ents = _entries("v5", "v4", "v3", "v2", "v1")
    got = dv.select_versions(ents, pinned=[], keep=3)
    assert [e["tag"] for e in got] == ["v5", "v4", "v3"]
    assert all(e["pinned"] is False for e in got)
    # метаданные сохраняются
    assert got[0]["sha"] == "5"


def test_select_versions_includes_pinned_beyond_keep():
    ents = _entries("v5", "v4", "v3", "v2", "v1")
    got = dv.select_versions(ents, pinned=["v1"], keep=2)
    tags = [e["tag"] for e in got]
    assert tags == ["v5", "v4", "v1"]
    # флаг pinned проставлен верно
    by_tag = {e["tag"]: e["pinned"] for e in got}
    assert by_tag == {"v5": False, "v4": False, "v1": True}


def test_select_versions_pinned_inside_keep_marked_pinned():
    ents = _entries("v5", "v4", "v3")
    got = dv.select_versions(ents, pinned=["v4"], keep=3)
    by_tag = {e["tag"]: e["pinned"] for e in got}
    assert by_tag == {"v5": False, "v4": True, "v3": False}


def test_select_versions_keep_zero_only_pinned():
    ents = _entries("v3", "v2", "v1")
    got = dv.select_versions(ents, pinned=["v2"], keep=0)
    assert [e["tag"] for e in got] == ["v2"]


def test_select_versions_negative_keep_clamped_to_zero():
    ents = _entries("v3", "v2", "v1")
    assert dv.select_versions(ents, pinned=[], keep=-5) == []


def test_select_versions_dedup_by_tag():
    ents = _entries("v3", "v3", "v2")
    got = dv.select_versions(ents, pinned=[], keep=10)
    assert [e["tag"] for e in got] == ["v3", "v2"]


def test_select_versions_empty_and_blank_tags_skipped():
    ents = [{"tag": ""}, {"tag": "  "}, {"tag": "v1"}]
    got = dv.select_versions(ents, pinned=[], keep=10)
    assert [e["tag"] for e in got] == ["v1"]


def test_select_versions_none_entries():
    assert dv.select_versions(None, pinned=["x"], keep=5) == []


# ── prune_targets ────────────────────────────────────────────────────────────
def test_prune_targets_unpinned_beyond_keep():
    tags = ["v6", "v5", "v4", "v3", "v2", "v1"]
    assert dv.prune_targets(tags, pinned=[], keep=3) == ["v3", "v2", "v1"]


def test_prune_targets_pinned_never_deleted():
    tags = ["v6", "v5", "v4", "v3", "v2", "v1"]
    # v1 закреплён — остаётся, несмотря на то что он за пределами keep=3
    assert dv.prune_targets(tags, pinned=["v1"], keep=3) == ["v3", "v2"]


def test_prune_targets_pinned_does_not_consume_keep_slot():
    # Закреплённое НЕ занимает слот keep: при keep=2 держим 2 НЕзакреплённых
    # свежих (v6,v5) + закреплённый v4; удаляем v3,v2,v1.
    tags = ["v6", "v5", "v4", "v3", "v2", "v1"]
    assert dv.prune_targets(tags, pinned=["v4"], keep=2) == ["v3", "v2", "v1"]


def test_prune_targets_keep_zero_deletes_all_unpinned():
    tags = ["v3", "v2", "v1"]
    assert dv.prune_targets(tags, pinned=["v2"], keep=0) == ["v3", "v1"]


def test_prune_targets_negative_keep_clamped():
    tags = ["v3", "v2", "v1"]
    assert dv.prune_targets(tags, pinned=[], keep=-1) == ["v3", "v2", "v1"]


def test_prune_targets_dedup_and_blank_skipped():
    tags = ["v3", "v3", "", "  ", "v2", "v1"]
    assert dv.prune_targets(tags, pinned=[], keep=1) == ["v2", "v1"]


def test_prune_targets_none_tags():
    assert dv.prune_targets(None, pinned=[], keep=3) == []


def test_prune_targets_fewer_than_keep_nothing_deleted():
    assert dv.prune_targets(["v2", "v1"], pinned=[], keep=5) == []


# ── target_allowed (граница безопасности) ────────────────────────────────────
def test_target_allowed_in_shown_dicts():
    shown = _entries("v3", "v2", "v1")
    assert dv.target_allowed("v2", shown) is True
    assert dv.target_allowed("v9", shown) is False


def test_target_allowed_in_shown_names():
    shown = ["v3", "v2", "v1"]
    assert dv.target_allowed("v1", shown) is True
    assert dv.target_allowed("nope", shown) is False


def test_target_allowed_strips_whitespace():
    shown = _entries("v3")
    assert dv.target_allowed("  v3  ", shown) is True


def test_target_allowed_empty_or_none_false():
    shown = _entries("v3")
    assert dv.target_allowed("", shown) is False
    assert dv.target_allowed("   ", shown) is False
    assert dv.target_allowed(None, shown) is False


def test_target_allowed_empty_shown_false():
    assert dv.target_allowed("v3", []) is False
    assert dv.target_allowed("v3", None) is False


def test_target_allowed_mixed_shown_set():
    # shown как множество имён (альтернативный вызов)
    assert dv.target_allowed("v2", {"v1", "v2"}) is True


def test_target_allowed_not_substring_match():
    # Защита: "v1" не должен матчить "v10" частично
    shown = _entries("v10")
    assert dv.target_allowed("v1", shown) is False
