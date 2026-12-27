"""Диагностика конфигурации (ТОЛЬКО ЧТЕНИЕ, ничего не меняет).

Зачем: ключ в `business_settings.json` или `.env` работает ТОЛЬКО если он
объявлен в `core/config.py` (в `_HOT_KEYS` или статиком). Опечатка в имени и
мёртвый ключ (от удалённой фичи) игнорируются МОЛЧА — файл выглядит
правильным, а значение не применяется. Этот скрипт отвечает на вопрос
«что в моих файлах реально читается, а что нет» и «какие гейты сейчас
включены».

Печатает:
  1)  МЁРТВЫЕ ключи и опечатки — имя не встречается НИГДЕ в монорепе
      (ни в Python, ни в ansible/bash) + подсказка похожего имени;
  1a) ключи, которые читает Python НАПРЯМУЮ через business_settings, а не как
      атрибут config (stores/bypass_settings, stores/sub_cache, функции внутри
      config.py) — работают, трогать не надо;
  1b) ключи, которые читает НЕ наш Python, а ansible/bash (`ADMIN_WHITELIST_*`,
      `S3_*`) — должны оставаться в `.env`;
  1c) ДУБЛИ ключей в business_settings.json — JSON разрешает повтор, но
      применяется ПОСЛЕДНИЙ, а правка первого молча ни на что не влияет;
  2)  все гейты `*_ENABLED` — эффективное значение и ОТКУДА оно взято;
  3)  все прочие ключи, заданные в файлах — значение и источник.
Секреты (SECRET/TOKEN/PASS/KEY/HASH/URL с кредами) печатаются как `***`.

Запуск:
    sudo systemctl start sihabackfill@diag_config
    journalctl -u sihabackfill@diag_config --since "1 min ago" --no-pager
"""
from __future__ import annotations

import difflib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import business_settings as bs  # noqa: E402
from core import config  # noqa: E402

# Маскируем по ГРАНИЦАМ слова, иначе «BYPASS_GB_PACKS» ловится на PASS внутри
# «BYPASS», а «ENTRY_TOKEN_TTL_DAYS» — на TOKEN (оба не секреты).
_MASK_RE = re.compile(r"(^|_)(SECRET|TOKEN|PASSWORD|PASS|APIKEY|KEY|HASH|DSN)(_|$)")
_MASK_WHOLE = {"DATABASE_URL", "PROXY_URL"}


_SCAN_EXT = (".py", ".sh", ".yml", ".yaml", ".j2", ".conf", ".js")
_SCAN_SKIP = {".git", "venv", ".venv", "__pycache__", "node_modules", "files"}


def _known_keys() -> set[str]:
    """Имена, которые код действительно читает: статики config + hot-keys."""
    static = {k for k in dir(config) if k.isupper()}
    return static | set(getattr(config, "_HOT_KEYS", {}))


def _scan_sources() -> list[tuple[bool, str]]:
    """Тексты исходников монорепы: (это_python, содержимое).

    Нужно, потому что ключ может читаться НЕ через `core/config.py`:
    напрямую через `_bs.get*` в сторах (stores/bypass_settings.py,
    stores/sub_cache.py), внутри функций config.py (LIFELINE_ALLOW_*), или
    вообще не Python'ом — Ansible/bash (`ADMIN_WHITELIST_*`, `S3_*`,
    `ALERTS_TOPIC_WARN|INFO` читает ansible/roles/common/tasks/read_env.yml).
    Без этой проверки такие ключи выглядели бы «мёртвыми» — ложная тревога.
    """
    out: list[tuple[bool, str]] = []
    roots = [config.REPO_ROOT, config.REPO_ROOT.parent]
    # САМ этот файл не сканируем: его docstring перечисляет имена ключей
    # (ALERTS_TOPIC_WARN|INFO, S3_*), и они ложно читались как «использование
    # в Python» — ключ уезжал в 1a вместо 1b.
    seen: set[Path] = {Path(__file__).resolve()}
    for root in roots:
        if not root.is_dir():
            continue
        for f in root.rglob("*"):
            if f.suffix not in _SCAN_EXT or not f.is_file():
                continue
            if any(part in _SCAN_SKIP for part in f.parts):
                continue
            if f in seen:
                continue
            seen.add(f)
            try:
                if f.stat().st_size > 4_000_000:
                    continue
                out.append((f.suffix == ".py", f.read_text(encoding="utf-8", errors="ignore")))
            except Exception:                                # noqa: BLE001
                continue
    return out


def _usage(key: str, sources: list[tuple[bool, str]]) -> str:
    """'' — нигде; 'py' — читается Python'ом напрямую; 'ext' — только bash/ansible."""
    hit = ""
    for is_py, text in sources:
        if key not in text:
            continue
        if is_py:
            return "py"
        hit = "ext"
    return hit


def _mask(key: str, value) -> str:
    s = "" if value is None else str(value)
    # Числа/булевы секретами не бывают (TTL, лимиты, тумблеры) — не маскируем.
    if isinstance(value, bool | int | float):
        return s
    k = key.upper()
    if _MASK_RE.search(k) or k in _MASK_WHOLE:
        return f"*** ({len(s)} симв.)"
    if len(s) > 120:
        return s[:117] + "…"
    return s


def _env_file_keys() -> dict[str, str]:
    """Ключи .env как в файле (без системного окружения)."""
    path = config.REPO_ROOT / ".env"
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip().strip('"').strip("'")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️  .env не прочитан ({path}): {e}")
    return out


def _dup_hook(sink: list[str]):
    """object_pairs_hook для json.loads: собирает ПОВТОРЯЮЩИЕСЯ ключи.

    json молча берёт ПОСЛЕДНЕЕ значение, поэтому дубль не виден глазами и
    правка первого вхождения ни на что не влияет (боевой кейс ноя-2026:
    PLATEGA_BASE_URL был указан дважды).
    """
    def hook(pairs):
        seen: set[str] = set()
        for k, _v in pairs:
            if k in seen:
                sink.append(k)
            seen.add(k)
        return dict(pairs)
    return hook


def _effective(key: str):
    try:
        return getattr(config, key)
    except Exception as e:  # noqa: BLE001
        return f"<ошибка чтения: {e}>"


def main() -> None:
    known = _known_keys()
    bs_raw: dict = {}
    bs_dups: list[str] = []
    if bs.PATH.is_file():
        try:
            bs_raw = json.loads(bs.PATH.read_text(encoding="utf-8"),
                                object_pairs_hook=_dup_hook(bs_dups)) or {}
        except Exception as e:  # noqa: BLE001
            print(f"❌ business_settings.json НЕ разобран ({e}) — файл НЕ применён!")
    env_raw = _env_file_keys()

    print("═══ Диагностика конфигурации (только чтение) ═══")
    print(f"business_settings.json: {bs.PATH} "
          f"({'есть' if bs.PATH.is_file() else 'НЕТ ФАЙЛА'}, ключей: {len(bs_raw)})")
    print(f".env:                   {config.REPO_ROOT / '.env'} (ключей: {len(env_raw)})")

    # 1) незнакомые ключи
    sources = _scan_sources()
    dead: list[str] = []
    direct: list[str] = []
    external: list[str] = []
    for src, data in (("business_settings.json", bs_raw), (".env", env_raw)):
        for k in sorted(data):
            if k.startswith("_") or k in known:
                continue                      # _comment — намеренный комментарий файла
            use = _usage(k, sources)
            line = f"   • [{src}] {k} = {_mask(k, data[k])}"
            if use == "py":
                direct.append(line)
            elif use == "ext":
                external.append(line)
            else:
                near = difflib.get_close_matches(k, known, n=1, cutoff=0.82)
                dead.append(line + (f"  ← похоже на {near[0]}" if near
                                    else "  ← НИГДЕ не встречается (мёртвый — удалить)"))

    print(f"\n1) МЁРТВЫЕ / опечатки — ключ не читает ни код, ни ansible ({len(dead)}):")
    print("\n".join(dead) if dead else "   — нет ✅")
    if direct:
        print(f"\n1a) Читаются Python'ом НАПРЯМУЮ через business_settings, не как "
              f"атрибут config ({len(direct)}) — это нормально, работают:")
        print("\n".join(direct))
    if external:
        print(f"\n1b) Читает НЕ наш Python, а ansible/bash ({len(external)}) — "
              f"должны оставаться в .env:")
        print("\n".join(external))

    # 2) гейты
    gates = sorted(k for k in known if k.endswith("_ENABLED"))
    if bs_dups:
        print(f"\n1c) ДУБЛИ ключей в business_settings.json ({len(bs_dups)}) — "
              f"применяется ПОСЛЕДНЕЕ значение, лишнее вхождение удалить:")
        for k in sorted(set(bs_dups)):
            print(f"   • {k}")
    print(f"\n2) Гейты *_ENABLED ({len(gates)}) — эффективное значение | источник:")
    for k in gates:
        src = ("файлы" if k in bs_raw else ".env" if k in env_raw else "дефолт")
        val = _effective(k)
        mark = "✅" if val is True else ("—" if val is False else "?")
        print(f"   {mark} {k} = {val} | {src}")

    # 3) прочие ключи, заданные в файлах
    print("\n3) Прочие ключи, заданные в файлах (значение | источник):")
    others = sorted((set(bs_raw) | set(env_raw)) & known - set(gates))
    for k in others:
        src = ("файлы" if k in bs_raw else ".env")
        print(f"   • {k} = {_mask(k, _effective(k))} | {src}")

    print("\nГотово. Пункт 1 — что удалить/переименовать (1a/1b — рабочие, не трогать); "
          "пункт 2 — что включено.")


if __name__ == "__main__":
    os.environ.setdefault("SIHA_DIAG", "1")
    main()
