# SihaVPN — Ansible playbook

Декларативная инфраструктура для VDS. После выбора **Варианта D**
из Развилки #9 (Master Plan) — это единый источник правды по тому, **какие
сервисы должны быть на проде**, **как они настроены** и **как разворачиваются
на новом VDS с нуля**.

Сейчас покрывает только базовые скелет-роли (Sprint 1.A.0). По мере роста
(1.A.1+) добавятся роли для Redis, PgBouncer, arq worker, VictoriaMetrics
и т.д.

## Структура

```
ansible/
├── inventory.yml         — хосты (по умолчанию: localhost)
├── playbook.yml          — главный playbook (запускает все роли)
├── group_vars/
│   └── all.yml           — общие переменные (project_dir, db_*, и т.д.)
├── roles/
│   └── common/           — базовая подготовка системы
│       ├── defaults/main.yml
│       ├── tasks/main.yml
│       └── handlers/main.yml
└── README.md
```

## Требования

- **Ansible** 2.14+ (на той же машине, где будет деплой; или с управляющего хоста)
- **Python 3.10+** на целевом хосте
- **sudo** доступ для роли `common` (apt install, systemctl)

## Установка Ansible на VDS

```bash
# На Ubuntu/Debian:
sudo apt update
sudo apt install -y ansible

# Проверка версии:
ansible --version
# Должна быть >= 2.14
```

## Первый запуск

```bash
cd /opt/vpn_billing/backend/ansible

# Dry-run (показывает что будет сделано, ничего не меняет):
ansible-playbook -i inventory.yml playbook.yml --check --diff

# Реальный запуск:
ansible-playbook -i inventory.yml playbook.yml
```

## Конвенции

1. **Идемпотентность.** Каждая роль должна быть безопасной для повторного
   запуска. Если запустить `ansible-playbook` дважды — система не должна
   измениться второй раз (никаких лишних рестартов сервисов, дубль-конфигов).

2. **`defaults/main.yml`** — все настраиваемые переменные с разумными дефолтами.
   Перекрывать в `group_vars/all.yml` или per-host (если будет multi-host).

3. **`handlers/main.yml`** — рестарт сервисов только при изменении конфига.

4. **Чувствительные данные** (пароли, ключи) — пока остаются в `/opt/vpn_billing/backend/.env`
   (Sprint 1.A не трогает .env). В Sprint 5 переедет на systemd-creds.

## Roadmap ролей

| Sprint | Роль | Что |
|---|---|---|
| 1.A.0 (сейчас) | `common` | apt-пакеты, проектная директория, базовая подготовка |
| 1.A.1 | `redis` | Redis 7 с AOF + RDB persistence |
| 1.A.2 | `pgbouncer` | PgBouncer transaction mode |
| 1.A.4 | `arq_worker` | arq worker × 2 HA |
| 1.A.5 | `sihaadmin` | Отдельный uvicorn для /admin |
| 1.A.6 | `nginx` | Конфиг с /admin → :8001 |
| 1.D | `victoriametrics`, `grafana`, `loki`, `alertmanager` | Observability |
| 1.E | `pgbackrest` | Backups в Selectel S3 |
| 4 | `postgres_standby` | Hot standby Postgres |
| 4 | `xray_exporter` | Метрики 3x-ui на VPN-нодах |

## Дебаг

```bash
# Подробный output:
ansible-playbook -i inventory.yml playbook.yml -vv

# Запустить только одну роль:
ansible-playbook -i inventory.yml playbook.yml --tags common

# Запустить, остановиться на первой ошибке:
ansible-playbook -i inventory.yml playbook.yml --diff
```

## Мониторинг ВСЕХ сервисов (systemd-коллектор)

До этого Grafana/алерты видели только сервисы, отдающие `/metrics` (sihaweb,
sihaadmin, sihabot, sihaworker). Долгоживущий `sihasupport` и one-shot таймеры
(notify/cleanup/bypass/bonus/autodelete/partner-convert/geo-update) не
мониторились вообще — если `sihasupport` падал или ночной таймер переставал
срабатывать, никто не узнавал.

Теперь node_exporter включает **systemd-коллектор** (`--collector.systemd`,
scoped по `node_exporter_systemd_unit_include` в `group_vars/all.yml`) и отдаёт
`node_systemd_unit_state{name,state}` + `node_systemd_timer_last_trigger_seconds`
по всем нашим + инфра-юнитам. Поверх:

- **Алерты** (`vmalert`, `roles/vmalert/files/rules/80-systemd.yml` → Alertmanager → Telegram):
  `SystemdUnitFailed` (любой юнит в `failed`), `SihaSupportNotActive`
  (бот поддержки не active ≥5м), `SihaTimerNotFiring` (таймер молчит >26ч).
- **Dashboard** «SihaVPN — Сервисы (systemd)» (`roles/grafana/files/siha-services.json`):
  счётчик упавших, таблица состояния всех юнитов, таблица «когда таймеры
  запускались».

### Выкат только мониторинга

Используем тег `dashboards` (НЕ весь `grafana`): полная роль grafana требует
`ADMIN_PASSWORD`/`MAIN_DOMAIN` из `.env`, но после перехода на credstore
`ADMIN_PASSWORD` лежит зашифрованным, а не в `.env` → её install/config-гайды
падают. Нам для мониторинга нужны только **дашборды** (+ datasource/provider) и
**коллектор/алерты** — для них пароль не нужен. Тег `dashboards` помечает ровно
эти задачи. `--skip-tags install` тоже оставляем (не тянуть .deb из-под гео-
блока). Чтение `.env` помечено `always`, поэтому факты подхватываются.

```bash
cd /opt/vpn_billing/backend && git pull           # подтянуть ansible-изменения
cd ansible
# сперва dry-run — покажет diff, ничего не меняет:
ansible-playbook -i inventory.yml playbook.yml \
  --tags node_exporter,vmalert,dashboards --skip-tags install --check --diff
# затем боевой:
ansible-playbook -i inventory.yml playbook.yml \
  --tags node_exporter,vmalert,dashboards --skip-tags install --diff
```

> Полную роль grafana (apt-install, admin-пароль, grafana.ini) запускают
> отдельно и только когда `ADMIN_PASSWORD` доступен playbook'у (в `.env` или
> через `-e env_admin_password=…`). Для нашей задачи это не требуется.

### Проверка после выката

```bash
# 1) коллектор отдаёт состояние юнитов (должны быть строки siha*):
curl -s 127.0.0.1:9100/metrics | grep -E 'node_systemd_unit_state.*siha' | head

# 2) правило загрузилось в vmalert:
curl -s 127.0.0.1:8880/api/v1/rules | grep -o 'SystemdUnitFailed'   # порт vmalert из group_vars
```

Если `grep` в п.1 пустой — у node_exporter нет доступа к systemd D-Bus
(редко; обычно AppArmor-профиль пакета это разрешает). Тогда глянуть
`journalctl -u prometheus-node-exporter` на строки `collector.systemd`.
Dashboard появляется в Grafana (папка **SihaVPN**) автоматически — провайдер
подхватывает `*.json` из `/var/lib/grafana/dashboards` каждые 30с.

> **Замечание.** systemd-коллектор ловит *падения/остановки* юнитов и
> *зависшие таймеры*. Он НЕ ловит «процесс жив, но логически сломан» (как было,
> когда sihasupport работал, но постил в удалённый топик) — для таких случаев
> нужны app-метрики/лог-алерты, это отдельная задача.
