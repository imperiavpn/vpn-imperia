"""Прунинг архива версий отката: удаляет `prod-ok-*` теги старше последних
`--keep` И не закреплённых ⭐ (`.deploy/pinned`). ⭐ НИКОГДА не трогает.

Зовётся автоматически из `scripts/ops/deploy.sh` после успешного деплоя (чтобы
теги не копились бесконечно), и вручную из админки/шелла.

⚠️ STANDALONE-safe: НЕ импортирует `core.config` (значит НЕ требует credstore/.env),
только `stores.deploy_ops` → `stores.deploy_versions` (stdlib + git). Поэтому
deploy.sh может звать его напрямую `venv/bin/python -m scripts.prune_rollback_tags`
(в отличие от миграций/бэкфиллов, которым нужен credstore → sihabackfill@).

Запуск:
  cd siha-billing
  # DRY-RUN (только показать кандидатов, НИЧЕГО не удалять):
  ../venv/bin/python -m scripts.prune_rollback_tags --keep 5
  # ПРИМЕНИТЬ:
  ../venv/bin/python -m scripts.prune_rollback_tags --keep 5 --apply
Env-альтернативы флагам: ROLLBACK_KEEP=<N>, PRUNE_APPLY=true.
"""
from __future__ import annotations

import argparse
import os
import sys

# Пакеты репы импортируемы, когда скрипт запущен из siha-billing/ (deploy.sh так
# и делает). На всякий случай добавим корень siha-billing в sys.path.
_HERE = os.path.dirname(os.path.abspath(__file__))
_BILLING_ROOT = os.path.dirname(_HERE)
if _BILLING_ROOT not in sys.path:
    sys.path.insert(0, _BILLING_ROOT)

from stores import deploy_ops  # noqa: E402


def _env_bool(name: str) -> bool:
    return (os.environ.get(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def main() -> int:
    ap = argparse.ArgumentParser(description="Прунинг prod-ok тегов (архив отката).")
    ap.add_argument("--keep", type=int,
                    default=int(os.environ.get("ROLLBACK_KEEP", "5") or 5),
                    help="сколько последних версий держать (+ все ⭐). Деф. 5.")
    ap.add_argument("--apply", action="store_true", default=_env_bool("PRUNE_APPLY"),
                    help="реально удалить теги (без флага — dry-run).")
    ap.add_argument("--root", default="",
                    help="корень репы (по умолчанию — git toplevel).")
    args = ap.parse_args()

    root = args.root.strip() or deploy_ops.repo_root()
    res = deploy_ops.prune(root, keep=max(0, args.keep), apply=args.apply)

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[prune_rollback_tags] {mode} root={root} keep={res['keep']} "
          f"всего_prod-ok={res['total_tags']} ⭐закреплено={len(res['kept_pinned'])}")
    if res["kept_pinned"]:
        print("  ⭐ (никогда не удаляются): " + ", ".join(res["kept_pinned"]))
    targets = res["targets"]
    if not targets:
        print("  Нечего удалять (версий ≤ keep или все закреплены).")
        return 0
    if args.apply:
        print(f"  Удалено ({len(res['deleted'])}): " + ", ".join(res["deleted"]))
        if res["failed"]:
            print(f"  ⚠ НЕ удалось ({len(res['failed'])}): " + ", ".join(res["failed"]))
            return 1
    else:
        print(f"  Кандидаты на удаление ({len(targets)}): " + ", ".join(targets))
        print("  (dry-run — ничего не удалено; добавь --apply чтобы применить)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
