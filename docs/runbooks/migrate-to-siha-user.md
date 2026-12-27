# Runbook: переезд процессов на dedicated user `siha`

## Что и зачем

Сейчас все процессы SihaVPN (`sihaweb`, `sihabot`, `sihaadmin`,
`sihaworker@1/2`, `sihamigrate`, `sihabilling.timer`, `sihanotify-balance.timer`)
работают **от `root`**. Префикс `siha` в именах юнитов — это только
договорённость об имени, не пользователь ОС.

Проблема:
- Скомпрометированный `sihaweb`-процесс = мгновенный root-доступ ко
  всему хосту (чтение любых файлов, установка пакетов, изменение
  systemd, вход в SSH).
- Ошибки типа `os.remove("/etc/...")` или `subprocess.run` с юзер-input
  не имеют ограничений прав.

После этого runbook'а все процессы работают от `siha:siha` (systemd-user
с минимальными правами), и prod-инсталляция получает «глубину защиты».

**Требование**: прод стабилен (нет активных инцидентов), нагрузка низкая
(лучше делать в окно maintenance).

**Время выполнения**: 15–20 минут работы + downtime сервисов ~2 минуты.

## Предварительный чек-лист

```bash
# На прод-хосте (root)
sudo systemctl is-active sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
# все должны быть active. Если что-то down — сначала починить, потом мигрировать.

sudo journalctl -u sihaweb --since "10 min ago" | grep -iE 'error|critical'
# в логах не должно быть свежих критических ошибок.

# База — жива
sudo -u postgres psql -d sihavpn -c "SELECT COUNT(*) FROM users;"

# Redis — жив
redis-cli ping   # → PONG
```

Если всё зелёное — можно мигрировать.

## Шаг 1. Создать системного юзера `siha`

```bash
# --system     : системный юзер (без /home, без login shell)
# --group      : создать одноимённую группу
# --shell      : явно /usr/sbin/nologin — интерактивный вход запрещён
# --home       : /nonexistent (юзеру не нужен home; venv в /opt/…)
# --no-create-home
sudo adduser --system --group --shell /usr/sbin/nologin \
  --home /nonexistent --no-create-home siha

# Проверить
id siha
# → uid=XXX(siha) gid=XXX(siha) groups=XXX(siha)

grep siha /etc/passwd
# → siha:x:XXX:XXX::/nonexistent:/usr/sbin/nologin
```

Пароля у `siha` нет, login shell выключен — только через `sudo -u siha`
или `systemd User=siha`.

## Шаг 2. Остановить процессы SihaVPN

```bash
# Остановить все юниты. sihamigrate/sihabilling/sihanotify-balance —
# one-shot таймеры, их только выключаем (сам сервис не работает
# длительно).
sudo systemctl stop \
  sihaweb sihabot sihaadmin \
  sihaworker@1 sihaworker@2

# Отключить таймеры на время миграции — чтобы не сработали случайно
sudo systemctl stop sihabilling.timer sihanotify-balance.timer

# Убедиться что все процессы завершились
ps -eo user,pid,cmd | grep -E 'sihavpn|arq|uvicorn' | grep -v grep
# Пустой вывод — идём дальше.
```

**Внимание**: с этого момента сервис недоступен пользователям. Дальше
надо действовать быстро (~2–5 минут downtime).

## Шаг 3. Сменить владельца файлов

```bash
# Основная директория проекта + venv + логи
sudo chown -R siha:siha /opt/vpn_billing/backend

# Проверить
sudo -u siha stat /opt/vpn_billing/backend | grep -E 'Access|Uid|Gid'

# Файл(ы) конфигурации в корне репо — .env остаётся 0600, но owner siha
sudo chmod 0640 /opt/vpn_billing/backend/.env
sudo chown siha:siha /opt/vpn_billing/backend/.env

# business_settings.json создаётся админкой — уже под siha после
# рестарта sihaweb; если он уже существует до миграции:
if [ -f /opt/vpn_billing/backend/business_settings.json ]; then
  sudo chown siha:siha /opt/vpn_billing/backend/business_settings.json
  sudo chmod 0640 /opt/vpn_billing/backend/business_settings.json
fi

# Логи из cron/one-shot (если куда-то писались от root'а — journalctl OK)
# Если проект пишет в /var/log/sihavpn/ или подобное:
[ -d /var/log/sihavpn ] && sudo chown -R siha:siha /var/log/sihavpn

# Проверка: siha может писать в свою директорию
sudo -u siha touch /opt/vpn_billing/backend/.write_probe
sudo -u siha rm /opt/vpn_billing/backend/.write_probe
# Без ошибок — OK.
```

**Тонкость с credstore**: файлы `/etc/credstore.encrypted/*` остаются
`root:root 0400`. Их читает **systemd** (не Python-процесс) при старте
юнита и подмонтирует расшифрованное в `/run/credentials/<unit>/`, куда
у `siha` доступ через `CREDENTIALS_DIRECTORY=` env-переменную. Ничего
менять в credstore не надо.

## Шаг 4. Обновить systemd-юниты

Для каждого из 7 юнитов добавить `User=siha` + `Group=siha`.

### 4a. Юниты из репо (управляются через `git`)

`scripts/systemd/sihamigrate.service`, `sihabilling.service`,
`sihanotify-balance.service` — в репе уже есть эти файлы. Правки в них
уже применены (`.example` шаблоны в репе — обновились в этом runbook'е).

```bash
# Актуализировать файлы в /etc/systemd/system/
cd /opt/vpn_billing/backend
sudo cp scripts/systemd/sihamigrate.service        /etc/systemd/system/
sudo cp scripts/systemd/sihabilling.service        /etc/systemd/system/
sudo cp scripts/systemd/sihabilling.timer          /etc/systemd/system/
sudo cp scripts/systemd/sihanotify-balance.service /etc/systemd/system/
sudo cp scripts/systemd/sihanotify-balance.timer   /etc/systemd/system/
```

### 4b. Юниты, которые НЕ в репе (написаны руками при первом деплое)

Это `sihaweb.service`, `sihabot.service`, `sihaadmin.service`,
`sihaworker@.service`. Для каждого — добавить в `[Service]`:

```
User=siha
Group=siha
```

Один способ (через drop-in — не трогает основной .service):

```bash
for unit in sihaweb sihabot sihaadmin 'sihaworker@'; do
  sudo systemctl edit --full "${unit}.service"
  # или (безопаснее — только override):
  sudo systemctl edit "${unit}.service"
  # В открывшемся редакторе добавить:
  #   [Service]
  #   User=siha
  #   Group=siha
done
```

Проверить что drop-in создан:

```bash
sudo ls -la /etc/systemd/system/sihaweb.service.d/
# → override.conf (или ваш drop-in) — с User=/Group=siha
```

Шаблон для reference — `scripts/systemd/sihaweb.service.example`
(и другие `.example`); в этом runbook'е они актуализированы.

### 4c. Применить

```bash
sudo systemctl daemon-reload
```

## Шаг 5. Стартануть под `siha`

```bash
sudo systemctl start sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# Через 5 секунд — проверить что все active и от siha
sleep 5
sudo systemctl status sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 \
  --no-pager | grep -E 'Active:|Main PID'

# Каждый Main PID должен быть от юзера siha:
ps -eo user,pid,comm | grep -E 'sihavpn|uvicorn|arq|python' | grep -v grep
# → колонка user везде == "siha"

# Логи — без ошибок
sudo journalctl -u sihaweb -u sihabot -u sihaadmin \
  --since "1 min ago" --no-pager | grep -iE 'error|critical'
# → пусто
```

Если что-то не поднялось — самая частая причина:
- Право на venv (`/opt/vpn_billing/backend/venv/bin/python`) — не тот
  owner. `sudo chown -R siha:siha /opt/vpn_billing/backend` пересмотреть.
- Право на `/var/log/…` — сервис пытается писать, а не может.
  `sudo mkdir -p /var/log/sihavpn && sudo chown siha:siha /var/log/sihavpn`.

## Шаг 6. Включить таймеры обратно

```bash
sudo systemctl start sihabilling.timer sihanotify-balance.timer
sudo systemctl list-timers sihabilling sihanotify-balance
# → active (waiting), next run time видно
```

## Шаг 7. Функциональные проверки

```bash
# 1) Веб отвечает
curl -sS -o /dev/null -w "%{http_code}\n" https://sihavpn.site/
# → 200

# 2) Админка отдаёт login (не 500)
curl -sS -o /dev/null -w "%{http_code}\n" https://sihavpn.site/admin/login
# → 200

# 3) /sub возвращает подписку (проверить на своём device_id)
curl -sS "https://sihavpn.site/sub/<device_id>" | head -c 100

# 4) Бот отвечает — открыть Telegram, написать /start
```

## Шаг 8. Обновить документацию (уже сделано в этом runbook'е)

- `CLAUDE.md` → «Сервисы проекта»: убрать формулировку «сейчас все
  работают от root» → «работают от dedicated user siha».
- `README.md` → «Быстрая карта импортов»: убрать «Все процессы работают
  от root» → «Все процессы работают от siha».
- Команды `pip install`, `git pull` в README/CLAUDE — вернуть префикс
  `sudo -u siha …` (для работы с venv от siha).

Правки сделать в отдельном коммите после успешного бэйк-периода
(24–48 часов работы под siha без инцидентов).

## Откат (если что-то пошло не так)

```bash
# 1. Остановить всё
sudo systemctl stop sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 \
  sihabilling.timer sihanotify-balance.timer

# 2. Убрать User=/Group= из drop-in'ов
for unit in sihaweb sihabot sihaadmin 'sihaworker@'; do
  # Открой drop-in и удали строки User=siha/Group=siha (или удали весь
  # override.conf):
  sudo rm /etc/systemd/system/${unit}.service.d/override.conf
done

# Для юнитов из репо — вернуть предыдущую версию из git:
cd /opt/vpn_billing/backend
git show HEAD~1:scripts/systemd/sihamigrate.service | sudo tee /etc/systemd/system/sihamigrate.service
# (аналогично для sihabilling, sihanotify-balance)

# 3. Вернуть владельца
sudo chown -R root:root /opt/vpn_billing/backend

sudo systemctl daemon-reload
sudo systemctl start sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
sudo systemctl start sihabilling.timer sihanotify-balance.timer
```

Откат оставляет юзера `siha` в системе — это не мешает; при следующей
попытке миграции пропускаем шаг 1.

## После бэйк-периода

Через 24–48 часов работы под `siha` без инцидентов:
1. Обновить `CLAUDE.md` / `README.md` / `HANDOFF.md`: «работают от
   siha» (убрать пометки «сейчас от root»).
2. Заменить `scripts/systemd/*.service.example` шаблоны — прописать
   `User=siha` / `Group=siha` для reference.
3. Написать в HANDOFF.md запись про этот эпик.
