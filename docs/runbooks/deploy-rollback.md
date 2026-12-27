# Деплой и быстрый откат бэкенда

Безопасный выкат нового кода бэкенда с **автооткатом по health-check** и
**мгновенный ручной откат** на предыдущее состояние, если что-то пошло не так.

Скрипты: `siha-billing/scripts/ops/deploy.sh` и
`siha-billing/scripts/ops/rollback.sh` (общие хелперы — `_deploy_common.sh`).
Запускать **от root** на проде (сервисы и venv сейчас под root — см. CLAUDE.md
«Сервисы проекта»).

> **Зачем.** Раньше выкат был ручной (`git pull` → `sihamigrate` → `restart`), а
> отката «одной кнопкой» не было — если новый код ломал прод, приходилось
> вспоминать прошлый коммит и откатываться на нервах. Теперь deploy.sh сам
> запоминает точку отката и откатывается, если прод не поднялся; rollback.sh
> возвращает прод назад за секунды.

## ⚡ Шпаргалка

```bash
cd /opt/vpn_billing/backend/siha-billing/scripts/ops

sudo ./deploy.sh                 # выкатить upstream текущей ветки (с автооткатом)
sudo ./deploy.sh origin/main     # выкатить конкретную ветку/тег/sha
sudo ./rollback.sh               # ОТКАТ на точку из прошлого deploy.sh
sudo ./rollback.sh --list        # показать доступные точки отката
sudo ./rollback.sh <sha|тег>     # откат на конкретный коммит/тег
```

Флаги: `--yes` (без интерактивного подтверждения, для автоматизации),
`--help`. У deploy — ещё `--no-migrate` (пропустить миграцию). У rollback —
`--list`.

## Почему откат КОДА безопасен без отката БД

Миграции проекта **аддитивны и идемпотентны** (`ADD COLUMN IF NOT EXISTS`,
`CREATE … IF NOT EXISTS` в `scripts/migrate.py`). Поэтому старый код спокойно
работает с более новой схемой — лишние колонки/таблицы он просто не трогает.
Значит откат на предыдущий коммит = `git checkout` + рестарт, **без отката
схемы**. Схему откатывать (через pgBackRest) нужно ТОЛЬКО если миграция была
**разрушительной** (DROP/переписала данные) — это редкость, и rollback.sh об
этом предупредит, если между коммитами менялся `migrate.py`.

## Что делает `deploy.sh` (по шагам)

1. Проверяет root и **чистое рабочее дерево** (незакоммиченные правки трекаемых
   файлов — стоп; `.env`/`business_settings.json`/`routing.json` gitignored, их
   не трогаем).
2. **Запоминает точку отката**: текущий коммит → `.deploy/rollback_point`
   (+ git-тег `prod-rollback-<ts>`).
3. `git fetch` + checkout целевого ref (по умолчанию — upstream текущей ветки).
4. `pip install` — **только если менялся** `requirements.txt`.
5. **Миграция — штатно**: `sudo systemctl start sihamigrate.service` (блокирующе,
   проверяем успех), и то лишь если менялся `migrate.py`. Напрямую `migrate.py`
   НИКОГДА (см. CLAUDE.md).
6. `daemon-reload` + рестарт сервисов.
7. **Health-check** readiness (`/health/ready` → Postgres+Redis). Не поднялся за
   `SIHA_HEALTH_TIMEOUT`с → **АВТООТКАТ** на точку из шага 2.
8. Успех → тег `prod-ok-<ts>` на новый коммит (история известно-рабочих).

## Что делает `rollback.sh`

1. Цель отката: аргумент → `.deploy/rollback_point` → последний `prod-ok-*` тег
   до HEAD. Показывает «откуда → куда» + предупреждение про миграцию.
2. `git checkout` цели (detached HEAD — проду нужен лишь правильный код).
3. `pip install`, если у цели отличается `requirements.txt`.
4. `daemon-reload` + рестарт + health-check.
5. **БД не трогает** (см. выше). Если откат из-за разрушительной миграции —
   восстановить БД отдельно: [`pgbackrest-restore.md`](pgbackrest-restore.md)
   (сценарий A — PITR).

## Переменные окружения (перекрыть дефолты)

| Переменная | Дефолт | Зачем |
|---|---|---|
| `SIHA_ROOT` | git-корень / `/opt/vpn_billing/backend` | корень чекаута |
| `SIHA_SERVICES` | `sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 sihasupport` | что рестартить (ТОЛЬКО долгоживущие; one-shot-таймеры НЕ трогаем — рестарт one-shot'а его запускает) |
| `SIHA_HEALTH_URL` | `http://127.0.0.1:8000/health/ready` | health-проба |
| `SIHA_HEALTH_TIMEOUT` | `60` | сек ждать готовности |
| `ASSUME_YES` | `0` | `1` = без подтверждения (как `--yes`) |

## Ручной откат (если скрипты недоступны)

```bash
cd /opt/vpn_billing/backend
git fetch --tags
git checkout --force <sha-или-тег>        # напр. prod-ok-20261024-120000
/opt/vpn_billing/backend/venv/bin/pip install -r siha-billing/requirements.txt  # если requirements менялся
sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 sihasupport
curl -fsS http://127.0.0.1:8000/health/ready && echo OK
# Не знаешь, куда откатываться? git reflog  /  git tag -l 'prod-ok-*'
```

## Типичные проблемы

- **«Запускать от root»** — забыл `sudo`.
- **«В рабочем дереве есть незакоммиченные правки»** — `git stash` или закоммить
  их; checkout бы их затёр. (Прод-файлы `.env`/`business_settings.json`/
  `routing.json` сюда НЕ попадают — они gitignored.)
- **Health красный после отката** — смотри `journalctl -u sihaweb --since "2 min ago"`;
  частое: не поднялся Postgres/Redis (их проверяет `/health/ready`), или
  несовместимость venv (запусти `pip install -r requirements.txt` на коде цели).
- **Откатился, а данные всё равно битые** — значит проблема в БД, не в коде:
  [`pgbackrest-restore.md`](pgbackrest-restore.md).
