"""Тесты боевого слоя отката (`stores/deploy_ops.py`) на РЕАЛЬНОМ временном git.

Проверяем чтение prod-ok тегов с метаданными, ⭐-закрепление (.deploy/pinned),
показанный список (последние keep + ⭐), прунинг (dry/apply) и backstop
`trigger_rollback` (анти-RCE: только реальный prod-ok тег). Сам systemd-run НЕ
запускаем — тестируем ветки-отказы, которые возвращают до него.

deploy_ops НЕ импортирует core.config → тест не требует credstore/.env.
"""
import subprocess

import pytest

from stores import deploy_ops


def _run(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True,
                   capture_output=True, text=True)


def _init_repo(root):
    _run(root, "init", "-q")
    _run(root, "config", "user.email", "t@t.t")
    _run(root, "config", "user.name", "t")
    _run(root, "config", "commit.gpgsign", "false")


def _commit(root, msg):
    (root / "f.txt").write_text(msg, encoding="utf-8")
    _run(root, "add", "-A")
    _run(root, "commit", "-q", "-m", msg)
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    # 6 коммитов, на каждый — prod-ok тег со своим ts (имя = порядок деплоя)
    shas = []
    for i in range(1, 7):
        sha = _commit(root, f"commit {i}")
        shas.append(sha)
        _run(root, "tag", "-f", f"prod-ok-2026110{i}-120000", sha)
    return root, shas


# ── список версий ────────────────────────────────────────────────────────────
def test_list_version_entries_newest_first_with_meta(repo):
    root, _ = repo
    ents = deploy_ops.list_version_entries(str(root))
    tags = [e["tag"] for e in ents]
    assert tags == [f"prod-ok-2026110{i}-120000" for i in (6, 5, 4, 3, 2, 1)]
    # метаданные заполнены
    top = ents[0]
    assert top["sha"] and top["date"]
    assert top["subject"] == "commit 6"


def test_all_prod_ok_tags(repo):
    root, _ = repo
    tags = deploy_ops.all_prod_ok_tags(str(root))
    assert tags[0] == "prod-ok-20261106-120000"
    assert len(tags) == 6


# ── pinned ────────────────────────────────────────────────────────────────────
def test_pinned_roundtrip_and_normalize(repo):
    root, _ = repo
    assert deploy_ops.read_pinned(str(root)) == []
    deploy_ops.write_pinned(str(root), ["prod-ok-20261102-120000", "  ", "prod-ok-20261102-120000"])
    # дедуп + strip + пустые выкинуты; комментарии в файле не читаются как теги
    assert deploy_ops.read_pinned(str(root)) == ["prod-ok-20261102-120000"]


def test_toggle_pin_on_off(repo):
    root, _ = repo
    tag = "prod-ok-20261101-120000"
    now, pinned = deploy_ops.toggle_pin(str(root), tag)
    assert now is True and tag in pinned
    now2, pinned2 = deploy_ops.toggle_pin(str(root), tag)
    assert now2 is False and tag not in pinned2


def test_toggle_pin_rejects_unknown_tag(repo):
    root, _ = repo
    with pytest.raises(ValueError):
        deploy_ops.toggle_pin(str(root), "prod-ok-99999999-000000")
    with pytest.raises(ValueError):
        deploy_ops.toggle_pin(str(root), "")


# ── показанный список = последние keep + ⭐ ────────────────────────────────────
def test_shown_versions_keep_plus_pinned(repo):
    root, _ = repo
    deploy_ops.toggle_pin(str(root), "prod-ok-20261101-120000")  # самый старый — ⭐
    shown = deploy_ops.shown_versions(str(root), keep=3)
    tags = [v["tag"] for v in shown]
    # последние 3 (6,5,4) + закреплённый старый (1)
    assert tags == ["prod-ok-20261106-120000", "prod-ok-20261105-120000",
                    "prod-ok-20261104-120000", "prod-ok-20261101-120000"]
    by = {v["tag"]: v["pinned"] for v in shown}
    assert by["prod-ok-20261101-120000"] is True
    assert by["prod-ok-20261106-120000"] is False


# ── прунинг ────────────────────────────────────────────────────────────────────
def test_prune_dry_run_lists_but_keeps(repo):
    root, _ = repo
    res = deploy_ops.prune(str(root), keep=3, apply=False)
    # старше последних 3 (т.е. 3,2,1) — кандидаты
    assert res["targets"] == ["prod-ok-20261103-120000", "prod-ok-20261102-120000",
                              "prod-ok-20261101-120000"]
    assert res["deleted"] == []
    # dry-run ничего не удалил
    assert len(deploy_ops.all_prod_ok_tags(str(root))) == 6


def test_prune_apply_deletes_unpinned_only(repo):
    root, _ = repo
    deploy_ops.toggle_pin(str(root), "prod-ok-20261101-120000")  # защитим старейший
    res = deploy_ops.prune(str(root), keep=3, apply=True)
    # 2 и 3 удаляются, 1 закреплён → остаётся
    assert set(res["deleted"]) == {"prod-ok-20261103-120000", "prod-ok-20261102-120000"}
    remaining = set(deploy_ops.all_prod_ok_tags(str(root)))
    assert "prod-ok-20261101-120000" in remaining   # ⭐ уцелел
    assert "prod-ok-20261102-120000" not in remaining
    assert len(remaining) == 4   # 6,5,4 + закреплённый 1


# ── trigger_rollback backstop (без запуска systemd-run) ────────────────────────
def test_trigger_rollback_rejects_empty(repo):
    root, _ = repo
    ok, unit, msg = deploy_ops.trigger_rollback(str(root), "")
    assert ok is False and "пуст" in msg.lower()


def test_trigger_rollback_rejects_non_prod_ok_tag(repo):
    root, _ = repo
    # произвольный ref (даже валидный sha) НЕ разрешён — только prod-ok теги
    ok, unit, msg = deploy_ops.trigger_rollback(str(root), "HEAD")
    assert ok is False and "prod-ok" in msg


def test_trigger_rollback_script_missing(repo):
    root, _ = repo
    # реальный prod-ok тег есть, но rollback.sh в temp-репе отсутствует →
    # возвращаем «не найден скрипт» ДО вызова systemd-run
    ok, unit, msg = deploy_ops.trigger_rollback(str(root), "prod-ok-20261106-120000")
    assert ok is False and "не найден" in msg
