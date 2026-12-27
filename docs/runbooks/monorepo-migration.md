# Monorepo migration — обновление systemd юнитов после переезда

**Дата:** 2026-07-11
**Ветка:** feature/tech-hygiene → main
**Изменение:** весь Python-бэкенд переехал из корня репозитория в
подпапку `siha-billing/`. Прод-хост клонирует репу в
`/opt/vpn_billing/backend` — раньше все юниты имели
`WorkingDirectory=/opt/vpn_billing/backend`, теперь должен быть
`WorkingDirectory=/opt/vpn_billing/backend/siha-billing`.

`venv/`, `.env` и `credstore` **не переезжают** — остаются в
`/opt/vpn_billing/backend/` (в родительской по отношению к
`siha-billing/`). Юниты подтягивают venv абсолютным путём, `.env`
читается по CWD → перейдёт вместе с ним.

---

## Что нужно сделать один раз при первом деплое `main` после мержа

### Шаг 0 — pull, проверить структуру

```bash
cd /opt/vpn_billing/backend
git fetch origin main
git checkout main
git pull --ff-only origin main
ls -la
# Должны увидеть в корне только: .github/, .git/, .gitignore, ansible/,
# docs/, CLAUDE.md, HANDOFF.md, README.md, а весь Python-код —
# в siha-billing/.
ls siha-billing/
# api  bot  core  frontend  panel  scripts  stores  tests  workers
# + requirements.txt, ruff.toml, .env.example и т.п.
```

### Шаг 1 — перенести `.env` внутрь `siha-billing/`

`.env` в `.gitignore`, git его не двигал. Физический файл нужно
перенести туда, где новый `WorkingDirectory`:

```bash
mv /opt/vpn_billing/backend/.env /opt/vpn_billing/backend/siha-billing/.env
```

`business_settings.json` (если есть — редактируется через админку)
тоже:

```bash
mv /opt/vpn_billing/backend/business_settings.json \
   /opt/vpn_billing/backend/siha-billing/business_settings.json 2>/dev/null || true
```

Оба файла проверить: владелец root, права 640 (у нас всё под root
до Code Freeze — CLAUDE.md, «Сервисы проекта»).

### Шаг 2 — обновить `WorkingDirectory` во всех юнитах через drop-in

Затрагиваются все юниты, читающие `config.py`:
`sihaweb`, `sihabot`, `sihaadmin`, `sihaworker@`, `sihamigrate`,
`sihanotify-balance`, `sihabilling`.

Идиоматичный путь — drop-in для каждого юнита. Через `tee` (не через
`systemctl edit`, там [ловушка с пустым сохранением][edit-trap]):

[edit-trap]: ../HANDOFF.md#code-freeze-действующее-состояние-на-момент-паузы

```bash
for u in sihaweb sihabot sihaadmin 'sihaworker@1' 'sihaworker@2' \
         sihamigrate sihanotify-balance sihabilling; do
    dir="/etc/systemd/system/${u}.service.d"
    sudo mkdir -p "$dir"
    sudo tee "$dir/monorepo-cwd.conf" > /dev/null <<'EOF'
[Service]
WorkingDirectory=/opt/vpn_billing/backend/siha-billing
EOF
done
sudo systemctl daemon-reload
```

`WorkingDirectory=` в drop-in **перезаписывает** значение из
основного юнита. Проверить merged-состояние:

```bash
sudo systemctl cat sihaweb.service | grep -i workingdirectory
# WorkingDirectory=/opt/vpn_billing/backend            ← из основного юнита
# WorkingDirectory=/opt/vpn_billing/backend/siha-billing  ← из drop-in (побеждает)
```

Второе значение — то, что реально применится (последнее указание
перекрывает предыдущее в systemd).

### Шаг 3 — рестарт сервисов

```bash
sudo systemctl restart sihaweb sihabot sihaadmin 'sihaworker@1' 'sihaworker@2' sihanotify-balance
# sihamigrate/sihabilling — one-shot по таймеру, daemon-reload достаточно.
```

### Шаг 4 — прогнать миграцию из нового пути

```bash
sudo systemctl start sihamigrate.service
sudo journalctl -u sihamigrate --since "1 min ago" --no-pager | tail -20
# Должен быть "✅ Миграция завершена успешно" — если упадёт с
# ошибкой про пути к .env / credstore, значит .env забыл перенести
# (шаг 1).
```

### Шаг 5 — smoke-тест

```bash
sudo systemctl status sihaweb sihabot sihaadmin --no-pager | grep Active
# Должно быть: active (running) во всех.

# Прод-ЛК доступен?
curl -sI https://sihavpn.site/ | head -3
# HTTP/2 200

# Прод-админка доступна?
curl -sI https://sihavpn.site/admin/login | head -3
# HTTP/2 200

# Бот отвечает? Открой @SihaVPN_bot в Telegram, отправь /start.
```

---

## Что ломается если сделать неправильно

**Не перенёс `.env`:** сервис стартует, `config.py` пытается прочитать
`/opt/vpn_billing/backend/siha-billing/.env` — не находит — падает
через 5 сек с «BOT_TOKEN: не задана» (и подобными). Fix — шаг 1.

**Не сделал drop-in для одного из юнитов:** этот юнит стартует с
`WorkingDirectory=/opt/vpn_billing/backend`, где теперь нет пакетов
Python — упадёт с `ModuleNotFoundError: No module named 'core'`.
Fix — добавить drop-in по тому же паттерну.

**Забыл `daemon-reload`:** новый drop-in не подхватится, `WorkingDirectory`
останется старым. `systemctl status <unit>` покажет «Drop-In:» блок с
файлом, если файл видит; но пока `daemon-reload` не сделан, изменения
не применятся.

---

## Как откатить (rollback)

Удалить drop-in'ы и переместить `.env` обратно:

```bash
for u in sihaweb sihabot sihaadmin 'sihaworker@1' 'sihaworker@2' \
         sihamigrate sihanotify-balance sihabilling; do
    sudo rm -f "/etc/systemd/system/${u}.service.d/monorepo-cwd.conf"
done
sudo systemctl daemon-reload

mv /opt/vpn_billing/backend/siha-billing/.env /opt/vpn_billing/backend/.env
mv /opt/vpn_billing/backend/siha-billing/business_settings.json \
   /opt/vpn_billing/backend/business_settings.json 2>/dev/null || true

# И вернуть код с main до monorepo-коммита (revert PR / git reset).
sudo systemctl restart sihaweb sihabot sihaadmin 'sihaworker@1' 'sihaworker@2'
```

---

## Почему именно drop-in, а не редактировать основной юнит

- Основные `.service` файлы обычно управляются или Ansible ролью
  (`ansible/roles/*/templates/`), или руками — в обоих случаях
  прямая правка боли перезаписывается при следующем деплое роли.
- Drop-in переживает переустановку основного юнита.
- Один файл на юнит — легко откатить и легко увидеть в
  `systemctl cat <unit>` историю изменений.

Когда Ansible-роли будут переписаны под monorepo структуру
(отдельная задача) — drop-in'ы уйдут, `WorkingDirectory=` попадёт
прямо в шаблон роли. Пока — оверрайд через drop-in достаточен.

## Прочие последствия monorepo

- **CI:** `.github/workflows/ci.yml` теперь запускает всё из
  `siha-billing/` через `defaults.run.working-directory`. Для новых
  Go-микросервисов заведём отдельный job/workflow с
  `working-directory: <имя-микросервиса>`.
- **CLAUDE.md → «Сервисы проекта»:** название `sihamigrate` и др.
  не меняется. Только путь. Пункт «префикс `siha` в именах юнитов
  — только договорённость» остаётся в силе.
- **`docs/`, `ansible/`:** остались в корне монорепы — общие для
  всех будущих компонентов.
