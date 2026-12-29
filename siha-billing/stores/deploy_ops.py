"""Боевой слой отката из админки (ноя-2026): git-теги `prod-ok-*`, файл
`.deploy/pinned` (⭐-закреплённые) и ЗАПУСК `scripts/ops/rollback.sh` детачем
через `systemd-run --no-block`.

Почему детач: `rollback.sh` рестартит сервисы, В ТОМ ЧИСЛЕ `sihaadmin` — процесс,
который обслуживает сам admin-запрос. Синхронно ждать нельзя (убьём свой же
воркер на середине). Поэтому откат уходит в transient-юнит systemd и живёт
отдельно от веба; админка возвращает имя юнита (journalctl -u …) и обновляет
карточку версии через ~минуту.

Граница безопасности — НЕ здесь: какой `target` вообще разрешён, решает
вызывающий через чистую `deploy_versions.target_allowed` (только версии из
показанного списка). Здесь дополнительный backstop: откат ТОЛЬКО на реальный
наш `prod-ok-*` тег (никакого произвольного ref из веба = анти-RCE).

⚠️ НЕ импортирует `core.config` — чтобы standalone-скрипт прунинга
(`scripts/prune_rollback_tags.py`) мог звать `prune()` без credstore
(иначе упал бы на валидации секретов, см. CLAUDE.md про standalone-CLI).
Чистые решения (select/prune/validate) — в `stores/deploy_versions.py`.
"""
from __future__ import annotations

from core.time_utils import iso_utc, parse_instant
import os
import subprocess
import time

from stores import deploy_versions

_PROD_OK_GLOB = "prod-ok-*"
_SEP = "\x1f"                       # разделитель полей git-формата (вряд ли в subject)
_FALLBACK_ROOT = "/opt/vpn_billing/backend"
_ROLLBACK_REL = os.path.join("siha-billing", "scripts", "ops", "rollback.sh")


# ───────────────────────── git helpers ──────────────────────────────────────
def repo_root() -> str:
    """Корень репы (git toplevel, где лежит `.git`) или фолбэк на прод-путь."""
    start = os.path.dirname(os.path.abspath(__file__))
    try:
        r = subprocess.run(["git", "-C", start, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return _FALLBACK_ROOT


def _git(root: str, *args: str, timeout: int = 10):
    """(returncode, stdout, stderr). Исключения → (1, '', текст)."""
    try:
        r = subprocess.run(["git", "-C", root, *args],
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def _git_out(root: str, *args: str) -> str:
    code, out, _ = _git(root, *args)
    return out.strip() if code == 0 else ""


def all_prod_ok_tags(root: str) -> list[str]:
    """Имена всех `prod-ok-*` тегов, свежие-сверху. Сортировка по ИМЕНИ тега:
    имя несёт ts деплоя (`prod-ok-YYYYMMDD-HHMMSS`, zero-padded) → лексикографика
    = хронология ДЕПЛОЯ (вернее creatordate при откате на старый коммит)."""
    out = _git_out(root, "tag", "-l", _PROD_OK_GLOB, "--sort=-refname")
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def list_version_entries(root: str) -> list[dict]:
    """Все `prod-ok-*` теги с метаданными, свежие-сверху. Каждый —
    `{tag, sha, date, subject}` (sha/subject — у коммита, на который указывает
    lightweight-тег). Один вызов git на весь список (фругально)."""
    fmt = _SEP.join([
        "%(refname:short)", "%(objectname:short)",
        "%(creatordate:iso8601-strict)", "%(contents:subject)",
    ])
    out = _git_out(root, "tag", "-l", _PROD_OK_GLOB, "--sort=-refname",
                   f"--format={fmt}")
    entries: list[dict] = []
    for ln in out.splitlines():
        if not ln.strip():
            continue
        parts = ln.split(_SEP)
        tag = (parts[0] if len(parts) > 0 else "").strip()
        if not tag:
            continue
        entries.append({
            "tag": tag,
            "sha": (parts[1] if len(parts) > 1 else "").strip(),
            "date": iso_utc(parse_instant(parts[2].strip())) if len(parts)>2 and parts[2].strip() else None,
            "subject": (parts[3] if len(parts) > 3 else ""),
        })
    return entries


def commit_line(root: str, ref: str) -> str:
    """`<short-sha> <subject>` для произвольного ref (для показа «текущая»)."""
    out = _git_out(root, "log", "-1", "--format=%h %s", ref)
    return out or ref


# ───────────────────────── pinned (.deploy/pinned) ──────────────────────────
def _pinned_path(root: str) -> str:
    return os.path.join(root, ".deploy", "pinned")


def read_pinned(root: str) -> list[str]:
    """⭐-закреплённые теги из `.deploy/pinned` (нормализованы). Нет файла → []."""
    try:
        with open(_pinned_path(root), encoding="utf-8") as f:
            return deploy_versions.normalize_pinned(f.read())
    except (FileNotFoundError, OSError):
        return []


def write_pinned(root: str, tags) -> list[str]:
    """Атомарно (tmp+rename) переписать `.deploy/pinned`. Возвращает записанное."""
    tags = deploy_versions.normalize_pinned(tags)
    path = _pinned_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# ⭐ Закреплённые версии отката — НИКОГДА не удаляются из архива.\n"
                "# Правится из админки (вкладка Серверы → «Версия на проде») или вручную.\n")
        for t in tags:
            f.write(t + "\n")
    os.replace(tmp, path)
    return tags


def toggle_pin(root: str, tag: str) -> tuple[bool, list[str]]:
    """Поставить/снять ⭐. Возвращает (закреплён_ли_теперь, новый_список).
    Тег обязан быть реальным `prod-ok-*` (иначе ValueError — не засоряем файл)."""
    tag = (tag or "").strip()
    if not tag:
        raise ValueError("пустой тег")
    if tag not in set(all_prod_ok_tags(root)):
        raise ValueError(f"нет такого prod-ok тега: {tag}")
    pinned = read_pinned(root)
    if tag in pinned:
        pinned = [t for t in pinned if t != tag]
        now = False
    else:
        pinned = [*pinned, tag]
        now = True
    write_pinned(root, pinned)
    return now, pinned


def shown_versions(root: str, keep: int = 5) -> list[dict]:
    """Версии для показа в админке: последние `keep` + ВСЕ ⭐ (с метаданными и
    флагом `pinned`). Это же множество — граница разрешённых целей отката."""
    entries = list_version_entries(root)
    pinned = read_pinned(root)
    return deploy_versions.select_versions(entries, pinned, keep=keep)


# ───────────────────────── запуск отката ────────────────────────────────────
def trigger_rollback(root: str, target: str) -> tuple[bool, str, str]:
    """Детачем запускает `rollback.sh --yes <target>` через systemd-run.

    Возвращает (ok, unit, msg). `target` ВАЛИДИРУЕТСЯ дважды: вызывающий обязан
    проверить `deploy_versions.target_allowed(target, shown)` (политика «только
    последние 5 + ⭐»), а здесь — backstop: target ∈ реальные prod-ok теги
    (анти-RCE: никакого произвольного ref/sha из веба)."""
    target = (target or "").strip()
    if not target:
        return False, "", "пустой target"
    if target not in set(all_prod_ok_tags(root)):
        return False, "", f"target не является prod-ok тегом: {target}"
    script = os.path.join(root, _ROLLBACK_REL)
    if not os.path.isfile(script):
        return False, "", f"не найден скрипт отката: {script}"
    unit = f"siha-rollback-{int(time.time())}"
    cmd = [
        "systemd-run", "--no-block", f"--unit={unit}",
        f"--description=SihaVPN admin rollback -> {target}",
        "/bin/bash", script, "--yes", target,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        return False, unit, "systemd-run не найден (нужен systemd; откат через SSH)."
    except Exception as e:  # noqa: BLE001
        return False, unit, f"не удалось запустить: {e}"
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "systemd-run вернул ошибку").strip()
        return False, unit, msg[:500]
    return True, unit, f"Откат на {target} запущен (unit {unit})."


# ───────────────────────── прунинг архива ───────────────────────────────────
def prune(root: str, keep: int = 5, apply: bool = False) -> dict:
    """Теги `prod-ok-*` старше последних `keep` И НЕ закреплённые — кандидаты на
    удаление. `apply=False` → только список (dry-run). ⭐ НИКОГДА не трогаем.
    Используется и deploy.sh-хуком, и standalone `scripts/prune_rollback_tags.py`."""
    tags = all_prod_ok_tags(root)
    pinned = read_pinned(root)
    targets = deploy_versions.prune_targets(tags, pinned, keep=keep)
    deleted: list[str] = []
    failed: list[str] = []
    if apply:
        for t in targets:
            code, _, _err = _git(root, "tag", "-d", t)
            (deleted if code == 0 else failed).append(t)
    return {
        "targets": targets, "deleted": deleted, "failed": failed,
        "kept_pinned": pinned, "keep": keep, "apply": apply,
        "total_tags": len(tags),
    }
