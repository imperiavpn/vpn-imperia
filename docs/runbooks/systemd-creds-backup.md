# Runbook: бэкап и восстановление systemd-creds host-key

## TL;DR

`systemd-creds` шифрует `/etc/credstore.encrypted/*` **host-специфичным
ключом**, который живёт в TPM или (fallback) в `/var/lib/systemd/credential.secret`.
**Если хост умрёт и этот ключ не сохранён — все зашифрованные секреты
потеряны навсегда.** Расшифровать `credstore.encrypted/*` можно только
на исходном хосте или на хосте с идентичным ключом.

Этот runbook описывает: (a) как забэкапить ключ и зашифрованные
секреты, (b) как восстановить их на новом хосте.

## Модель угроз

Что защищает бэкап:
- Смерть VDS (ssd отказал, провайдер закрыл аккаунт, ошибка `rm -rf`).
- Плановый переезд на новый хост (миграция инфраструктуры).

Что бэкап **не** защищает:
- Компрометацию исходного хоста (утечка host-key = утечка всех секретов).
- Кражу самого бэкапа при плохой офлайн-практике (см. правила ниже).

## Что бэкапим

Три компонента (в разных местах — не смешивать):

| Что                                        | Путь на хосте                          | Куда бэкапить                             |
|--------------------------------------------|-----------------------------------------|-------------------------------------------|
| Host-key (расшифровщик)                    | `/var/lib/systemd/credential.secret`    | **Offline** носитель (шифрованный USB / password manager). НЕ в облако. |
| Зашифрованные секреты                      | `/etc/credstore.encrypted/*`            | Тот же offline носитель + опционально S3 (они уже зашифрованы host-key'ом, но всё равно чувствительны). |
| Список секретов (для сверки)               | `ls -la /etc/credstore.encrypted/`      | Тот же offline носитель (текстом).        |

**Почему host-key офлайн:** сам key — plaintext-мастер-ключ ко всему.
Держать его в облачном object-storage рядом с `credstore.encrypted/*`
= то же самое, что хранить пароль от сейфа приклеенным к нему.
Оптимально: зашифрованный `age` или `gpg`-контейнер, unlock-пароль
хранится отдельно (например, в парольном менеджере админа).

## Полный бэкап (перед первой раскаткой прода и раз в квартал)

Выполнять от `root` на прод-хосте:

```bash
# 1. Создать директорию для бэкапа
BACKUP_DIR="/tmp/creds-backup-$(hostname -s)-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

# 2. Скопировать host-key и зашифрованные секреты
cp /var/lib/systemd/credential.secret "$BACKUP_DIR/credential.secret"
cp -r /etc/credstore.encrypted "$BACKUP_DIR/credstore.encrypted"

# 3. Снять список секретов для сверки при восстановлении
ls -la /etc/credstore.encrypted/ > "$BACKUP_DIR/manifest.txt"
sha256sum /etc/credstore.encrypted/* > "$BACKUP_DIR/sha256sums.txt"

# 4. Проверить что host-key читается и файлы бьются
systemd-creds decrypt \
  "$BACKUP_DIR/credstore.encrypted/SESSION_SECRET" - \
  > /dev/null && echo "smoke decrypt OK"

# 5. Собрать в tar.gz и зашифровать через age (или gpg)
#    (age проще, но требует установленного пакета: apt install age)
tar czf "$BACKUP_DIR.tar.gz" -C /tmp "$(basename $BACKUP_DIR)"
age -p -o "$BACKUP_DIR.tar.gz.age" "$BACKUP_DIR.tar.gz"
# → введи passphrase для age. Запиши её в парольный менеджер СРАЗУ.
# Без неё .age-контейнер потом не расшифровать.

# 6. Убрать промежуточные файлы (важно — они содержат plaintext key)
shred -u "$BACKUP_DIR.tar.gz"
rm -rf "$BACKUP_DIR"

# 7. Переслать .age-файл на офлайн-носитель.
#    Например:
#      scp "$BACKUP_DIR.tar.gz.age" admin-laptop:~/backups/sihavpn/
#      или physical: rsync на зашифрованный USB
```

Файл `<host>-<timestamp>.tar.gz.age` — единственное, что нужно хранить.
Все остальные промежуточные файлы удалены `shred -u`.

## Восстановление на новом хосте

Предположение: новый хост — свежий Ubuntu 24.04, установлен `systemd`
253+, задеплоен код sihavpn, но `/etc/credstore.encrypted/` пуст и
сервисы падают с «BOT_TOKEN: не задана».

```bash
# 1. Расшифровать бэкап на защищённой машине (не в /tmp)
mkdir -p ~/restore-siha
chmod 700 ~/restore-siha
cd ~/restore-siha
age -d -o backup.tar.gz backup.tar.gz.age
tar xzf backup.tar.gz
cd creds-backup-<hostname>-<timestamp>

# 2. Проверить манифест на соответствие ожиданиям
cat manifest.txt        # список секретов
sha256sum -c sha256sums.txt   # целостность

# 3. Перебросить на прод-хост (только root, только SSH)
scp credential.secret prod:/tmp/creds-restore-key
scp -r credstore.encrypted prod:/tmp/creds-restore-store

# 4. На прод-хосте (root):
sudo systemctl stop sihaweb sihabot sihaadmin \
  'sihaworker@*.service' 'sihabilling.timer' \
  'sihanotify-balance.timer'

# 4a. Положить host-key на место
sudo install -o root -g root -m 0600 \
  /tmp/creds-restore-key /var/lib/systemd/credential.secret

# 4b. Положить зашифрованные секреты
sudo mkdir -p /etc/credstore.encrypted
sudo cp /tmp/creds-restore-store/* /etc/credstore.encrypted/
sudo chown root:root /etc/credstore.encrypted/*
sudo chmod 0400 /etc/credstore.encrypted/*

# 4c. Smoke-check: расшифровать SESSION_SECRET через host-key
sudo systemd-creds decrypt \
  /etc/credstore.encrypted/SESSION_SECRET - | head -c 8
# → должны увидеть первые 8 символов реального секрета (не «Failed to»).

# 5. Убрать промежуточные файлы (не забудь!)
sudo shred -u /tmp/creds-restore-key
sudo rm -rf /tmp/creds-restore-store

# 6. Стартануть сервисы
sudo systemctl start sihaweb sihabot sihaadmin \
  sihaworker@1 sihaworker@2
sudo systemctl start sihabilling.timer sihanotify-balance.timer

# 7. Проверить логи
sudo journalctl -u sihaweb --since "1 min ago" --no-pager | tail -30
# ошибок валидации быть не должно
```

## Ротация ключа (раз в год)

`credential.secret` — симметричный host-key. Ротация:

```bash
# 1. Расшифровать все секреты старым ключом → plaintext временно
sudo mkdir -p /root/creds-rotation
sudo chmod 700 /root/creds-rotation
for f in /etc/credstore.encrypted/*; do
  name=$(basename "$f")
  sudo systemd-creds decrypt "$f" "/root/creds-rotation/$name"
done

# 2. Забэкапить старый host-key (на случай отката)
sudo cp /var/lib/systemd/credential.secret /root/creds-rotation/OLD.credential.secret

# 3. Удалить старый host-key — systemd-creds сгенерит новый при
#    следующем encrypt
sudo rm /var/lib/systemd/credential.secret

# 4. Зашифровать всё новым ключом
cd /root/creds-rotation
for f in *; do
  [[ "$f" == OLD.* ]] && continue
  sudo systemd-creds encrypt --name="$f" "$f" "/etc/credstore.encrypted/$f"
done

# 5. Проверить: сервисы должны продолжать работать (перечитают на
#    следующем рестарте — новый ключ уже на месте).
sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# 6. Обновить бэкап (см. секцию «Полный бэкап»).

# 7. Уничтожить plaintext-копии
sudo shred -u /root/creds-rotation/*
sudo rm -rf /root/creds-rotation
```

## Правила офлайн-хранения

- `.age`-контейнер — минимум **2 копии** на разных физических носителях
  (USB + внешний SSD).
- Оба носителя — в разных физических локациях.
- Passphrase от `.age` — **не** на том же носителе. Например, в
  парольном менеджере админа (Bitwarden / 1Password / KeePassXC).
- **Никогда** не отправлять `.age` через незашифрованные каналы
  (email, Telegram, обычный S3). Файл _зашифрован_, но лучше не давать
  атакующему возможность offline-брутить passphrase.
- Раз в квартал — тестовое восстановление на dev-хосте (проверка что
  бэкап живой). Расшифровку сразу удалить `shred -u`.

## Что делать если бэкап потерян и хост умер

Если умер и хост, и бэкап host-key'а — **credstore.encrypted невосстановим**.
Единственный путь:

1. Заново развернуть сервер + задеплоить sihavpn.
2. Для каждого секрета из manifest.txt (если его копия есть в
   парольном менеджере/памяти) — прогнать шаг «добавить секрет в
   credstore» из `CLAUDE.md`.
3. Если `SESSION_SECRET` не восстановлен из памяти — сгенерировать
   новый; все user-сессии инвалидируются, юзеры перелогинятся.
4. Если `SERVERS_FERNET_KEY` не восстановлен — записи в БД
   `servers.password` / `api_token` расшифровать нельзя;
   переустановить панели, пересгенерить пароли, обновить строки в БД.

Именно поэтому бэкап host-key на офлайн-носителе — **обязательный шаг**
при первой раскатке прода. Не «когда-нибудь потом», а до того как
первый юзер зарегистрировался.

## Смежные документы

- `CLAUDE.md` → «Секреты и креды» — добавление нового секрета в credstore.
- `README.md` → «Секреты: добавление нового ключа в credstore» —
  чек-лист для админа.
