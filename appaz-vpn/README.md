# appaz-vpn

VPN-сервер замаскированный под легитимный HTTPS-сайт. Снаружи — лендинг закрытого бета-стартапа cloud gaming. Внутри секретные пути ведут к VLESS+WS и Hysteria2.

## Архитектура (TL;DR)

```
Клиенты в РФ
  ↓ HTTPS
  ↓ Серая тучка Cloudflare (DNS-only, не CF-диапазон)
nginx 1.30 на 443/tcp
├─ GET  /                     → сайт-заглушка appaz
├─ POST /api/auth/login       → 401 (ловушка)
├─ POST /api/apply/access     → CF Worker (форма заявок)
├─ WS   /api/render/stream    → 127.0.0.1:10000 (VLESS канал 1)
├─ WS   /ws-vpn-2             → 127.0.0.1:10005 (VLESS канал 2)
├─ gRPC /chri-grpc           → 127.0.0.1:2053  (VLESS канал 3)
└─ HTTP /api/sync/state/     → 127.0.0.1:10006 (VLESS xHTTP канал 4)

Параллельно на сервере:
├─ Hysteria2    на 443/udp    (donor SNI: www.cloudflare.com, основной)
├─ Hysteria2    на 1443/udp   (бэкап для мобильного интернета)
├─ VLESS Reality на 4443/tcp  (donor SNI: www.sony.com)
├─ VLESS gRPC   на 2053/tcp
├─ 3proxy       на 8888/tcp   (HTTP-релей для TG-бота, whitelist+пароль)
└─ 3x-ui панель на 2083/tcp   (+ подписка на 2096/tcp)
```

Подробнее см. [`docs/02-architecture.md`](docs/02-architecture.md).

## Структура репо

```
.
├── deploy/
│   ├── deploy.sh                 # Универсальный установщик (интерактив + --auto)
│   ├── deploy.sh.sha256          # Хеш deploy.sh (bootstrap проверяет целостность)
│   ├── bootstrap.sh              # Вход (клон монорепы): tmux → init-server → deploy
│   ├── init-server.sh            # Pre-flight: имя/промпт, nano+UTF-8, apt, SSH-хардненинг
│   ├── finalize-node.sh          # ⭐ Пост-настройка ОДНОЙ командой (multi-IP): гоняет 5 шагов ниже
│   ├── net-tune.sh               #   1) BBR + авто-MTU (стабильность/видео)
│   ├── bind-nginx-ip.sh          #   2) nginx на один HTTP-IP (освобождает REALITY/HY IP)
│   ├── fix-hysteria-hopping.sh   #   3) DNAT вместо REDIRECT (хоппинг на multi-IP)
│   ├── mask-hysteria-ip.sh       #   4) TCP:443-заглушка на Hysteria-IP (камуфляж)
│   ├── set-egress-ip.sh          #   5) единый выходной IP (src у default-route)
│   ├── node-doctor.sh            # Диагностика каналов (сверка nginx↔xray), read-only
│   ├── node-stability.sh         # Диагностика тормозов (conntrack/MTU/loss/egress), read-only
│   ├── patch-nginx-node.sh       # Разовый патч nginx-конфига живой ноды
│   ├── node-agent.sh             # ⭐ M4: forced-command SSH-агент (глаголы оркестрации с мастера: origin-add-exit, make-lifeline, sync-from-cdn, set-sub-proxy, …)
│   ├── migrate-unix-sockets.sh   # Перевод локальных хопов nginx↔xray на unix-сокеты
│   ├── enable-exit-relay.sh      # Fast-путь тоннеля origin→exit (VLESS+TCP+Vision+DNAT)
│   ├── install-backend-key.sh    # Установка forced-command ключа бэкенда на ноду
│   ├── update-agent.sh           # Обновить node-agent на уже поднятой ноде (с мастера)
│   ├── hide-behind-nginx.sh      # Изоляция панели 3x-ui за nginx
│   ├── hold-session.sh           # Держит tmux-сессию установки живой при обрыве SSH
│   ├── lib/
│   │   ├── notify.sh             #   Telegram-уведомления
│   │   ├── report.sh             #   отчёт по панели 3x-ui в Telegram
│   │   └── xui-db.sh             #   доступ к БД 3x-ui (SQLite/Postgres), create-inbound
│   ├── tests/                    # Офлайн-тесты node-agent (фейки в PATH, без нод):
│   │   ├── test-set-sub-proxy.sh #   set-sub-proxy (dry/live/идемпотентность/откат)
│   │   ├── test-sync-from-cdn.sh #   sync-from-cdn (подстановка path в stream_settings)
│   │   └── test-xui-db.sh        #   xui-db (детект типа БД, user_id, orphan-drop)
│   └── master/                   # Раздача нодам со своего мастера:
│       ├── publish.sh                      #   пакует appaz-vpn/ + рендерит node-bootstrap
│       ├── node-cmd.sh                     #   генератор команды ноды (кеш токенов по зонам)
│       ├── update-agent-all.sh             #   раскатать node-agent на ВСЕ ноды из nodes.list
│       ├── nodes.list.example              #   пример списка нод для update-agent-all
│       ├── bootstrap-node.sh.template      #   шаблон bootstrap для нод (@BASE_URL@)
│       └── nginx-appaz-deploy.conf.example #   nginx-локейшн раздачи
├── nginx/
│   ├── nginx.conf                # Главный конфиг с зонами rate-limit
│   ├── appaz.conf                # Сайт + WS-каналы + CF-прокси
│   └── appaz-sub-proxy.conf.example # Часть 2: location /<SUB_PATH>/ → мастер (CDN-подписка)
├── website/
│   ├── index.html                # Сайт-заглушка appaz (~1346 строк)
│   └── siha/                     # siha-вариант заглушки (SITE=siha): index.html + worker/
├── security/
│   ├── 99-appaz-hardening.conf   # sysctl: SYN-cookies, rp_filter, буферы
│   ├── fail2ban-jail.local       # 4 jail (sshd + 3 nginx)
│   ├── nginx-badbots.conf        # фильтр: сканеры PHP/CGI/wp-admin
│   ├── nginx-tlsjunk.conf        # фильтр: \x16 мусор (raw TLS на HTTP)
│   ├── nginx-authabuse.conf      # фильтр: GET/HEAD на /api/auth/login
│   ├── logrotate-x-ui            # ротация логов x-ui
│   └── logrotate-xray            # ротация логов xray
├── proxy/
│   ├── 3proxy.cfg.template       # Шаблон с PROXY_USER/PASSWORD/ALLOWED_IP
│   └── 3proxy.service            # systemd-юнит с ReadWritePaths
├── docs/
│   ├── 01-quickstart.md          # Развёртывание с нуля
│   ├── 02-architecture.md        # Как и почему всё устроено
│   ├── 03-troubleshooting.md     # Известные грабли
│   ├── 04-recovery.md            # Что делать если упало
│   ├── 05-secrets-template.md    # Шаблон для записи кредов
│   ├── 06-master-integration.md  # Привязка ноды к биллингу
│   ├── 07-rollover.md            # Смена IP / переезд ноды
│   ├── 08-master-serve.md        # Раздача деплоя со своего мастера
│   ├── 09-unix-sockets-and-fastpath.md # Unix-сокеты nginx↔xray + fast-путь тоннеля
│   ├── 10-firewall-hardening.md  # Хардненинг файрвола ноды
│   └── 11-node-ssh-orchestration-deploy.md # M4: деплой SSH-оркестрации нод
├── notes/
│   └── CHANGELOG.md              # История значимых изменений
├── .gitignore
├── CLAUDE.md                     # Правила компонента для AI-агента
└── README.md
```

## Что подготовить заранее

Перед запуском убедись, что всё это готово — иначе установка споткнётся на шаге nginx/SSL:

1. **VPS на Ubuntu 22.04 или 24.04**, доступ под `root`.
2. **Домен на Cloudflare** с **серой тучкой** (DNS-only). Жёлтую тучку для основного домена РКН режет — см. `docs/03-troubleshooting.md`.
3. **Cloudflare API Token** со scope `Zone:DNS:Edit` для нужной зоны (для DNS-01 валидации сертификата).
4. **DNS-записи** заранее на IP сервера:
   - `A` — основной домен (напр. `usa.appaz.xyz`) → IPv4 сервера.
   - `AAAA` — тот же домен → IPv6 сервера (если у сервера есть IPv6; узнать: `curl -s https://api6.ipify.org`).
5. **SSH-порт**: если ты уже перевесил sshd на нестандартный порт (напр. 1922) — держи его под рукой, установщик спросит (по умолчанию подставит порт из `/etc/ssh/sshd_config`, иначе 22). Это критично: ufw откроет **только** указанный порт, чтобы не отрезать тебе доступ.

## Развёртывание на новом сервере

> ℹ️ `appaz-vpn` теперь часть монорепы **`vpn-billing`** (подкаталог `appaz-vpn/`).
> Установщик клонирует монорепу и через sparse-checkout берёт **только** `appaz-vpn/` —
> Python-бэкенд биллинга и внутренние доки на VPN-ноду не попадают.

### Рекомендуемый путь: приватный клон с токеном

Монорепа `vpn-billing` содержит бэкенд биллинга — **держи её приватной**. На чистом
сервере под `root`, с [Personal Access Token](https://github.com/settings/tokens)
(scope `repo`) вместо `<PAT>`:

```bash
apt update && apt install -y git
# Клонируем ТОЛЬКО appaz-vpn/ (partial + sparse) — без бэкенда биллинга:
git clone --filter=blob:none --no-checkout \
  https://<PAT>@github.com/MuhammadAmadi/vpn-billing.git /opt/vpn-billing
cd /opt/vpn-billing
git sparse-checkout set --no-cone appaz-vpn
git checkout
cd appaz-vpn
bash deploy/deploy.sh
```

### Быстрый путь: one-liner (требует ВРЕМЕННО публичной монорепы)

> ⚠️ One-liner тянет `bootstrap.sh` без токена — значит на время установки публичной
> становится **вся монорепа `vpn-billing`**, включая бэкенд биллинга (раньше публичным
> был лишь маленький отдельный репо `appaz-vpn`). Для приватного репо GitHub отдаёт
> `404` и команда молча не сработает. По возможности используй путь с токеном выше.
> Если всё же идёшь сюда: **Settings → Danger Zone → Change visibility → Public**,
> установить, затем **вернуть Private** (серверу репо больше не нужен — сертификат
> продлевает acme.sh, не git).

На чистом сервере под `root`:

```bash
curl -sSL https://raw.githubusercontent.com/MuhammadAmadi/vpn-billing/main/appaz-vpn/deploy/bootstrap.sh | bash
```

`bootstrap.sh` сам поставит git/curl, склонирует монорепу в `/opt/vpn-billing`
(sparse: только `appaz-vpn/`), проверит SHA256-целостность `deploy.sh` и запустит
интерактивный wizard.

Wizard спросит: какие из 7 компонентов ставить (каждый `Y/n`), SSH-порт, домен, email, Cloudflare API Token, логин/пароль/whitelist для 3proxy, и Telegram-бота для уведомлений. В конце покажет summary и **сгенерированные логин/пароль/порт/путь панели 3x-ui — их нужно сразу сохранить** (они также лежат в `/etc/x-ui/install-result.env`, mode 600).

После установки останется вручную создать инбаунды в 3x-ui — точные параметры печатает финальный экран.

### Масштабно: раздача со своего мастера (без GitHub на ноде)

Часто поднимаешь ноды? Пусть **мастер** (свой сервер с актуальным монорепо)
раздаёт нодам тарбол только `appaz-vpn/` по HTTPS — на ноду едет ~60 KB, git и
PAT не нужны, бэкенд биллинга не светится. Команда ноды фиксированная,
отличается лишь адрес мастера:

```bash
curl -sSL https://МАСТЕР/appaz-deploy/<TOKEN>/bootstrap.sh | bash
```

Настройка мастера и детали — [`docs/08-master-serve.md`](docs/08-master-serve.md).

#### Забыл команду для новой ноды? Как найти

Всё делается **на мастере** (в клоне монорепы, напр. `/opt/vpn_billing/appaz-deploy`).
Команду держать в голове не надо — её всегда можно перегенерировать:

- **Проще всего — `node-cmd.sh`** (печатает готовую команду с подставленными
  токенами; если что-то не сохранено — спросит и запомнит):
  ```bash
  cd /opt/vpn_billing/appaz-deploy/appaz-vpn
  bash deploy/master/node-cmd.sh
  ```
- **Или `publish.sh`** — в самом конце вывода печатает плоскую команду
  `curl -sSL …/bootstrap.sh | bash` (см. блок «Команда для НОВОЙ ноды»).

Если забыл только **токен** (сегмент в URL) — это просто имя подкаталога в
каталоге раздачи nginx:
```bash
ls /var/www/appaz-deploy/         # покажет <TOKEN>
```
А полный URL (`BASE_URL`), если пользовался `node-cmd.sh`, лежит в его файле
секретов:
```bash
grep BASE_URL /etc/appaz/node-deploy-secrets.env
```
Тогда команда ноды: `curl -sSL <BASE_URL>/bootstrap.sh | bash`.

Для полностью неинтерактивной установки (`--auto` + env-переменные) — см. [`docs/01-quickstart.md`](docs/01-quickstart.md).

## Полный цикл multi-IP ноды: bootstrap → инбаунды → finalize

Нода поднимается в **два запуска** (между ними — ручная настройка инбаундов в
3x-ui). `<TOKEN>` и `МАСТЕР` — те же, что и для обычной раздачи (как найти —
ниже).

**Шаг 1. Базовая установка** (nginx/xray/3x-ui/cert/3proxy/панель):
```bash
curl -sSL https://МАСТЕР/appaz-deploy/<TOKEN>/bootstrap.sh | bash
```

**Шаг 2. В 3x-ui создать инбаунды** (WS/gRPC/xHTTP/REALITY/Hysteria) и **назначить
им IP** (REALITY → свой IP, Hysteria → свой), а в админке биллинга выставить
`port_hop` у Hysteria-инбаунда. *Это единственное, что руками — раскладка IP под
каждую ноду.*

**Шаг 3. Пост-настройка ОДНОЙ командой** — `finalize-node.sh` прогоняет по
порядку `net-tune → bind-nginx-ip → fix-hysteria-hopping → mask-hysteria-ip →
set-egress-ip` (BBR+MTU, nginx на один IP, DNAT-хоппинг, маскировка Hysteria-IP,
единый выходной IP). Запускать **после** шага 2 (скрипты читают xray-конфиг):
```bash
curl -sSL https://МАСТЕР/appaz-deploy/<TOKEN>/finalize-node.sh -o /root/finalize-node.sh
BASE=https://МАСТЕР/appaz-deploy/<TOKEN> bash /root/finalize-node.sh
```
`BASE=…` обязателен — по нему `finalize` докачивает остальные 4 скрипта с мастера.
Каждый шаг делает бэкап и умеет откат. Запускать **один раз** (повторный прогон
`bind-nginx-ip` затрёт маскировку — см. `CLAUDE.md`).

> **Single-IP нода** (один IP на все каналы): шаги `bind-nginx-ip`/`fix-hopping`/
> `mask` сами определят это и ничего не тронут; полезен только `net-tune` +
> `set-egress-ip`. Можно гнать тот же `finalize-node.sh` — лишнего не сделает.

### При смене IP ноды (ДЦ переназначил адрес)

**Смена A-записи в DNS — НЕ достаточно.** На multi-IP ноде конкретные IP
зашиты в конфигах на сервере, и `finalize-node.sh` их проставил. Если IP
поменялся, а конфиг указывает на старый — в лучшем случае канал молчит, в
худшем **nginx не стартует** (`listen <старый-IP>:443` → «cannot assign
requested address») и **кладёт всю ноду** (nginx держит 443 → xray не
поднимает REALITY/Hysteria).

**Шаг 0. Понять, какой IP сменился:**
```bash
ip -brief addr show ens3     # какие IP сейчас на интерфейсе
ip route show default        # есть ли src (единый выход) и на каком IP
```
Сверь с раскладкой ноды: какой IP был HTTP (nginx), какой REALITY, какой
Hysteria, какой был выходным (IP1). Дальше — по тому, **что именно** уехало:

| Сменился IP… | Что чинить |
|---|---|
| **HTTP-IP** (nginx, туда же A-запись сайта) | DNS A-запись сайта → новый IP; `bind-nginx-ip` → новый IP; если IP1 был этим IP — `set-egress-ip` → новый IP. Панель 3x-ui **не трогать** (WS/gRPC/xHTTP слушают `127.0.0.1`, nginx проксирует). |
| **REALITY-IP** | В 3x-ui у REALITY-инбаунда сменить listen-IP; DNS, если на этот IP указывал поддомен. |
| **Hysteria-IP** | В 3x-ui у Hysteria-инбаунда сменить listen-IP; `fix-hysteria-hopping` (DNAT на новый IP); `mask-hysteria-ip` (заглушка на новый IP); DNS поддомена (напр. `stream.*`) → новый IP. |
| **Выходной IP (IP1)** отвалился (`ip route` без `src`) | `set-egress-ip` → выбрать новый IP1. |

**Порядок правки на сервере** — тот же, что в `finalize` (важно: `bind-nginx-ip`
затирает маскировку, поэтому `mask` — только после него). Если менялся один
HTTP-IP и REALITY/Hysteria целы — панель не нужна, достаточно:
```bash
BASE=https://МАСТЕР/appaz-deploy/<TOKEN> bash /root/finalize-node.sh
#   bind-nginx-ip  → новый HTTP-IP
#   set-egress-ip  → новый IP1 (обычно = HTTP-IP)
#   fix-hopping / mask — если Hysteria-IP не менялся, оставят как есть
```
Если менялись REALITY/Hysteria-IP — **сначала** поправь listen-IP этих
инбаундов в 3x-ui (finalize читает IP из живого xray-конфига), **потом**
`finalize-node.sh`.

**Проверка после:**
```bash
ss -tlnp | grep ':443'          # nginx слушает НОВЫЙ HTTP-IP:443
systemctl status nginx x-ui --no-pager | head
curl -s https://api.ipify.org    # единый выход = новый IP1
# + скан портов на Hysteria-IP, пинг по каналам в HAPP
```
Сертификат **не трогать** — wildcard на домен через CF DNS-01, к IP не
привязан. После DNS-правки дождись протухания старой записи (TTL).

### Где взять `<TOKEN>` / `<BASE_URL>` (команды для новой и уже поднятой ноды)

Всё **на мастере** (клон монорепы, напр. `/opt/vpn_billing/appaz-deploy`):

| Что нужно | Как получить |
|---|---|
| Токен (сегмент URL) | `ls /var/www/appaz-deploy/` — имя подкаталога |
| Полный `BASE_URL` | `grep BASE_URL /etc/appaz/node-deploy-secrets.env` |
| Готовая команда bootstrap | `bash deploy/master/node-cmd.sh` (подставит токены) |
| Разложить/обновить все скрипты в раздаче | `git pull` + `cp appaz-vpn/deploy/*.sh /var/www/appaz-deploy/<TOKEN>/` |

После **любой** правки в `appaz-vpn/` на мастере: `git pull origin main` и
пере-`cp` скриптов (или `publish.sh` для тарбола) — иначе ноды тянут старое.

## CDN-мост (`ROLE=bridge`)

`deploy.sh` умеет поднимать не только обычную загран-ноду (`ROLE=exit`,
по умолчанию), но и **CDN-мост (origin)** — фронт в РФ за Yandex/Selectel/
Timeweb CDN для обхода блокировок (XHTTP+padding, `OPTIONS→POST`). Мост
принимает клиентов через CDN и релеит их на **существующий WS-канал**
обычной exit-ноды (по отдельному bridge-UUID) — на exit'е инфра не меняется.

```bash
sudo ROLE=bridge \
     DOMAIN=origin.siha.one CF_TOKEN=... EMAIL=you@mail \
     SITE=siha CONTACT_HOST=<worker-host> \
     EXIT_HOST=nl.appaz.xyz EXIT_UUID=<bridge-uuid-на-WS-инбаунде-exit> \
     bash deploy/deploy.sh
```
Что делает `ROLE=bridge`: ufw только 80/443; nginx `OPTIONS→POST` + буферы под
padding + `/cdn-check` + xHTTP-локейшн `${BRIDGE_PATH}` (по умолч. `/api-test`)
→ `127.0.0.1:${BRIDGE_PORT}`; standalone xray (xHTTP packet-up+padding →
VLESS+WS+TLS на `EXIT_HOST${EXIT_WS_PATH}`). Заглушка по умолчанию — Siha.
Полный список env — `bash deploy/deploy.sh --help`. Перед запуском на exit'е
добавь **bridge-UUID** (`EXIT_UUID`) клиентом в его WS-инбаунд, а в CDN укажи
источником `DOMAIN` (Host-override), кеш off, методы GET/HEAD/OPTIONS.

## Защита

- TLS 1.2 + 1.3, server_tokens off, HSTS, CSP
- limit_conn 100/IP + limit_req 30 req/s на /
- fail2ban (4 jail) с auto-ban сканеров
- sysctl-hardening (SYN-flood, ICMP, rp_filter)
- ufw: открыты только нужные порты, SSH с rate-limit
- 3proxy с whitelist по IP + Basic auth

## Обновление сертификата

Автоматически через cron (acme.sh). Принудительно:
```bash
export CF_Token="..."
/root/.acme.sh/acme.sh --renew -d appaz.xyz --force
```

## Безопасность

- **Никогда** не коммить файлы с реальными секретами. См. [`docs/05-secrets-template.md`](docs/05-secrets-template.md).
- Файлы с расширениями `*.key`, `*.pem`, `*.crt`, `*.db`, `*.env` уже в `.gitignore`.
- После установки **закрой SSH-вход по паролю** (используй ключи). Подробнее в `docs/01-quickstart.md`.

## Лицензия

Приватный проект. Все права защищены.
