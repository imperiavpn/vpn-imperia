# 11 — SSH-оркестрация нод: раскатка и боевой прогон (M4)

Как включить авто-провижн мульти-exit (кнопки в админке биллинга) и прогнать его
боевым порядком. Фича за флагом `NODE_SSH_ENABLED` — **без него бэкенд на ноды не
ходит и ничего не меняет** (инвариант).

> Каждый шаг подписан ХОСТОМ. Три роли:
> - **Биллинг** — `/opt/vpn_billing/backend` (Python: `siha-billing/`, юниты `siha*`).
> - **Раздача** (master-serve) — `/opt/vpn_billing/appaz-deploy` (отдельный клон
>   монорепо; из него `publish.sh` пакует тарбол `appaz-vpn/` в `/var/www/appaz-deploy/<TOKEN>/`).
> - **Нода** — `/opt/appaz-vpn/deploy/node-agent.sh` (forced-command агент; ключ
>   бэкенда привязан к нему). Ноды монорепо **не клонируют** — тянут тарбол по HTTPS.
>
> Биллинг и раздача — один монорепо в двух папках, могут быть на РАЗНЫХ коммитах
> (безопасность). **Для этого прогона обе должны нести M4-rework-коммит.**

---

## Часть 1 — обновить код (биллинг + раздача + ноды)

### 1.1 Раздача (`/opt/vpn_billing/appaz-deploy`) → перепубликовать тарбол
Новый `node-agent.sh` (глагол `dump-config`, сокет-фикс) должен попасть в тарбол:

```bash
cd /opt/vpn_billing/appaz-deploy
git fetch origin
git checkout claude/yandex-cdn-xhttp-bypass-2z34ro   # или нужный merge-коммит
git pull --ff-only

# TOKEN/BASE_URL — ТОТ ЖЕ, под которым ноды уже подняты (ls /var/www/appaz-deploy/).
REPO_DIR=/opt/vpn_billing/appaz-deploy \
PUBLISH_DIR=/var/www/appaz-deploy/<TOKEN> \
BASE_URL=https://<host>/appaz-deploy/<TOKEN> \
PULL=0 \
bash appaz-vpn/deploy/master/publish.sh
```
`PULL=0` — мы уже сделали checkout сами (контроль коммита). В конце `publish.sh`
печатает команду для ноды — сверь `BASE_URL`.

### 1.2 Ноды (origin + целевые exits) → обновить агент
`node-agent.sh` — не демон, рестарт не нужен. **Git на ноде НЕ нужен** — только тарбол.

- **Первый раз** (кладёт и сам `update-agent.sh`):
  ```bash
  curl -fsSL https://<host>/appaz-deploy/<TOKEN>/appaz-vpn.tar.gz -o /tmp/av.tgz \
    && tar xzf /tmp/av.tgz -C /opt appaz-vpn/deploy \
    && chmod +x /opt/appaz-vpn/deploy/*.sh /opt/appaz-vpn/deploy/lib/*.sh \
    && rm -f /tmp/av.tgz && echo "agent updated"
  ```
- **В дальнейшем** (после первого раза скрипт уже на ноде):
  ```bash
  bash /opt/appaz-vpn/deploy/update-agent.sh https://<host>/appaz-deploy/<TOKEN>
  ```
  Он сам качает тарбол, проверяет sha256 и обновляет только `deploy/`.

> На «сотни нод» — тот же `update-agent.sh` в fleet-цикле (ansible / цикл по
> хостам). Первичный энроллмент новых нод (агент + ключ одной командой) — отдельный
> этап M7.

### 1.3 Биллинг (`/opt/vpn_billing/backend`) → подтянуть оркестратор
```bash
cd /opt/vpn_billing/backend
git fetch origin
git checkout claude/yandex-cdn-xhttp-bypass-2z34ro
git pull --ff-only
systemctl restart sihaadmin          # + sihaweb, если будешь проверять /sub
```
Миграций НЕТ (схема БД не менялась). `asyncssh`, credstore (`NODE_SSH_KEY`,
`NODE_BRIDGE_UUID`) и `NODE_SSH_ENABLED=true` уже стоят с прошлой раскатки —
если нет, см. Часть 3.

---

## Часть 2 — боевой прогон

### 2.1 Проверка, что новый агент на месте
С биллинга (ключ бэкенда) на origin-ноду:
```bash
ssh -i /root/backend_node_key -p <SSH_PORT> root@<origin-host> dump-config
```
Ждём JSON `{"ok":true,…,"from_cdn":{…},"vision":…,"to_exit":{…}}`. Если
`неизвестный глагол` — агент старый, вернись к 1.2. `<host>/<SSH_PORT>` обязаны
совпадать с полем `host` сервера в админке и `NODE_SSH_PORT`.

### 2.2 Dry-run link-origin (origin #5) — СВЕРИТЬ ФОРМАТ
Админка → карточка origin-сервера → «три точки» → «Связать с exit'ами» (Dry-run).
В ответе смотрим спеки шагов `origin-add-exit`:
- **outbound** — ПЛОСКИЙ (`settings.address`/`id`, не `vnext`), `fingerprint:firefox`,
  форк-поля `testseed`/`finalmask` перенесены из живого эталона;
- **inbound** — `listen` = `/run/xray/from-cdn-<id>.sock,0666` (сокет), `tag`
  `in-<port>-tcp`, форк-поля xhttp (`xPaddingBytes`/`scMaxBufferedPosts`), клиентов нет;
- **`skipped`** содержит `4` — рабочий #4 уже размечен, дубль не создаётся;
- `cloned: true` — спека взята клонированием (не фолбэк-генератор).

Совпало с живым конфигом → идём дальше. Не совпало → **стоп**, разбираемся (не
раскатываем).

### 2.3 Live провижн
1. **Exit'ы #1/#2/#3** (у которых ещё нет Vision-инбаунда): «три точки» →
   «Сделать exit». Проверка на ноде: `:10443` слушает, DNAT от origin-IP есть,
   клиент `flow=xtls-rprx-vision`.
2. **origin #5**: «Связать с exit'ами» (live). Проверка: на origin появились
   from-cdn инбаунды с remark `<имя> | #<id>` (на сокетах), в `xrayTemplateConfig`
   — `to-exit-<id>` + routing, nginx-локейшн `/exit-<id>` → `unix:…sock`.
3. **Клиентом**: bypass-тариф → `/sub` отдаёт корректные origin-входы (АВТО-дубли
   на совпавшие exit'ы + СВОБОДА), выходной IP не прыгает при failover.

Порядок «сначала один exit, потом раскатка» — как в `docs/09` §Часть 2.

---

## Часть 3 — если фича ещё не включена на биллинге (разово)

```bash
cd /opt/vpn_billing/backend
venv/bin/pip install -r siha-billing/requirements.txt        # asyncssh
# Ключ бэкенда для нод в credstore + раскладка публичного (переезд = «минимум телодвижений»):
sudo bash siha-billing/scripts/setup_node_ssh_key.sh
#   • есть ключ  → refresh: pubkey → /root/backend_node_key.pub + node-deploy-secrets.env
#   • нет ключа  → ввести существующий (старые ноды живы) / сгенерировать ed25519,
#                  зашифровать в credstore NODE_SSH_KEY, разложить pubkey.
# Ещё в credstore (чек-лист корневого CLAUDE.md): NODE_BRIDGE_UUID (= уже используемый
# bridge-UUID) + LoadCredentialEncrypted (NODE_SSH_KEY/NODE_BRIDGE_UUID) в sihaadmin.
# Флаг: NODE_SSH_ENABLED=true (drop-in sihaadmin) → systemctl daemon-reload + restart sihaadmin.
```
Публичный ключ (`/root/backend_node_key.pub`) ставится на ноды forced-command'ом
(`deploy/install-backend-key.sh`, agent-only least-privilege — НЕ личный ключ входа
на мастер). При поднятии ноды **`deploy.sh` делает это сам**, если ему передан env
`BACKEND_NODE_PUBKEY`: `master/node-cmd.sh` инжектит pubkey в команду ноды (сидит из
`/root/backend_node_key.pub` / `node-deploy-secrets.env`), `deploy.sh` в конце зовёт
`install-backend-key.sh`. Проверка с биллинга: `ssh -i /root/backend_node_key -p
<NODE_SSH_PORT> root@<нода> ping` → `{"ok":true,…pong}`.

---

## Откат
- Биллинг: `NODE_SSH_ENABLED=false` (drop-in) → `systemctl restart sihaadmin` —
  бэкенд перестаёт ходить на ноды.
- Нода (fast-путь/сокеты, если надо): `bash /opt/appaz-vpn/deploy/enable-exit-relay.sh --disable`;
  `bash /opt/appaz-vpn/deploy/migrate-unix-sockets.sh --revert`.

Детали архитектуры — корневой `HANDOFF.md` (блок «M4 — SSH-оркестрация нод»),
клон-подход и форк-формат — там же в подблоке «Клонирование живого конфига».
