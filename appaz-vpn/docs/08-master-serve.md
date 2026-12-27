# 08 — Раздача деплоя со своего мастера (master serve)

Схема для тех, кто часто поднимает ноды и не хочет каждый раз возиться с
GitHub (PAT/публичность). **Мастер** (например прод-сервер VDSina-Moscow)
держит актуальный монорепо и раздаёт нодам тарбол **только `appaz-vpn/`**
по HTTPS. На ноду едет ~60 KB, без git, без единого байта бэкенда биллинга.

```
Мастер (/opt/vpn-billing, git pull)
   └─ publish.sh ──▶ appaz-vpn.tar.gz + bootstrap.sh  в  /var/www/appaz-deploy/<TOKEN>/
                                   │ (nginx, HTTPS)
Новая нода (root):                 ▼
   curl -sSL https://МАСТЕР/appaz-deploy/<TOKEN>/bootstrap.sh | bash
        └─ качает тарбол → проверяет SHA256 → распаковывает в /opt/appaz-vpn → deploy.sh
```

Что едет на ноду: **только `appaz-vpn/`** (тарбол ~60 KB). `siha-billing/`,
`HANDOFF.md` и прочий монорепо — нет.

---

## 1. Настройка мастера (один раз)

### 1.1 Клон монорепы

```bash
apt update && apt install -y git
git clone https://<PAT>@github.com/MuhammadAmadi/vpn-billing.git /opt/vpn-billing
#   <PAT> — Personal Access Token (github.com/settings/tokens, scope repo)
```

> Если на мастере уже есть клон монорепы (напр. прод-биллинг в
> `/opt/vpn_billing/backend`) — можно указать его через `REPO_DIR=...`, но
> отдельный клон в `/opt/vpn-billing` безопаснее (не трогает рантайм биллинга).

### 1.2 Каталог публикации с «токеном»

«Токен» — это просто неугадываемое имя подкаталога. Сгенерируй:

```bash
TOKEN=$(openssl rand -hex 12)          # напр. 8f3c1a9e0b2d4f6a1c2e3d4f
mkdir -p /var/www/appaz-deploy/$TOKEN
echo "TOKEN=$TOKEN"                     # запиши — он в URL для нод
```

### 1.3 nginx-локейшн

Возьми `deploy/master/nginx-appaz-deploy.conf.example`, вставь `location`
в server-блок с валидным TLS (например тот, что обслуживает `sihavpn.site`):

```nginx
location /appaz-deploy/ {
    alias /var/www/appaz-deploy/;
    autoindex off;
    limit_except GET HEAD { deny all; }
    # allow <IP_ноды>; deny all;   # опц. allowlist
    add_header Cache-Control "no-store";
}
```

```bash
nginx -t && systemctl reload nginx
```

### 1.4 Первая публикация

```bash
cd /opt/vpn-billing/appaz-vpn
PUBLISH_DIR=/var/www/appaz-deploy/$TOKEN \
BASE_URL=https://sihavpn.site/appaz-deploy/$TOKEN \
bash deploy/master/publish.sh
```

`publish.sh` сам сделает `git pull`, упакует `appaz-vpn/`, посчитает
SHA256 и положит `appaz-vpn.tar.gz`, `.sha256` и готовый `bootstrap.sh`
(с зашитым `BASE_URL`) в `PUBLISH_DIR`. В конце распечатает команду для ноды.

---

## 2. Поднятие новой ноды

На чистом сервере под `root` — одна фиксированная команда (отличается
только адрес мастера/токен):

```bash
curl -sSL https://sihavpn.site/appaz-deploy/<TOKEN>/bootstrap.sh | bash
```

Дальше — обычный интерактивный wizard `deploy.sh` (домен, CF-токен,
3proxy и т.д.), как в `docs/01-quickstart.md`. Для авто-режима:

```bash
curl -sSL https://sihavpn.site/appaz-deploy/<TOKEN>/bootstrap.sh | bash -s -- --auto
```
(предварительно передав нужные env — см. `docs/01-quickstart.md`).

### 2.1 Удобно: генератор команды с кешем токенов (`node-cmd.sh`)

Чтобы не вводить CF-токен, email и TG-креды на каждой ноде — запусти на
мастере генератор. Он хранит секреты в root-only файле
(`/etc/appaz/node-deploy-secrets.env`, **не в git и не в раздаче**),
кеширует CF-токен **по зонам** и печатает готовую команду:

```bash
cd /opt/vpn-billing/appaz-vpn      # (или свой клон, напр. /opt/vpn_billing/appaz-deploy)
bash deploy/master/node-cmd.sh
```

Он спросит домен ноды (напр. `fn2.appaz.xyz`), определит зону (`appaz.xyz`)
и:
- если для зоны уже есть сохранённый CF-токен — предложит использовать его
  или ввести новый; если нет — спросит и **сохранит** под эту зону;
- то же для общих `EMAIL` / `TG_BOT_TOKEN` / `TG_CHAT_ID`;
- на выходе даст команду `curl … | DOMAIN=… CF_TOKEN=… … bash` — скопируй её
  на ноду. `deploy.sh` прочитает эти переменные из окружения и не будет
  спрашивать домен/токены (останутся только 7 Y/n и вопросы 3x-ui).

Секреты едут на ноду только через твою SSH-сессию (внутри команды), а не
через публичную раздачу. Команда содержит секреты — не свети её и помни,
что на ноде она попадёт в shell history.

---

## 3. Обновление после правок в монорепо

Внёс изменения в `appaz-vpn/` (и запушил/смержил в ту ветку, что тянет
мастер) — просто перепубликуй:

```bash
cd /opt/vpn-billing/appaz-vpn
PUBLISH_DIR=/var/www/appaz-deploy/$TOKEN \
BASE_URL=https://sihavpn.site/appaz-deploy/$TOKEN \
bash deploy/master/publish.sh
```

Ноды подхватят новую версию при следующем запуске той же команды. Уже
поднятым нодам git не нужен — сертификат продлевает acme.sh.

> Правил `deploy/deploy.sh`? Не забудь пересчитать хеш **до** публикации,
> иначе `publish.sh` откажется публиковать (тот же контроль, что и на ноде):
> ```bash
> sha256sum deploy/deploy.sh | awk '{print $1}' > deploy/deploy.sh.sha256
> ```

---

## 4. Безопасность

- **Целостность.** Нода проверяет `appaz-vpn.tar.gz.sha256`, затем ещё раз
  `deploy/deploy.sh.sha256` внутри. HTTPS закрывает транспорт.
- **Токен-путь** прячет эндпоинт от перебора, но это не полноценный
  контроль доступа. Для паранойи — раскомментируй allowlist IP нод в nginx
  (или закрой firewall'ом). Ротация токена = переименовать подкаталог и
  заново `publish.sh` (URL для нод сменится).
- **Только appaz-vpn/.** В тарболе нет бэкенда биллинга — эндпоинт, даже
  утёкший, не раскрывает `siha-billing/`.

---

## 5. Реле TG-уведомлений для нод (bridge в РФ)

Bridge-нода (CDN-origin в РФ) НЕ ходит в `api.telegram.org` напрямую (РКН-блок),
поэтому не могла слать логин/пароль панели и статус в TG владельца. Решение:
нода шлёт на **мастер** (он же билинг-хост `sihavpn.site` — reachable из РФ), а
мастер форвардит в Telegram своим прокси.

- **Авторизация = тот же токен-путь раздачи.** node-bootstrap (`bootstrap-node.sh`,
  зашитый `BASE_URL`) сам выводит `NOTIFY_RELAY_URL=https://МАСТЕР/api/node-notify`
  и `NOTIFY_RELAY_TOKEN=<TOKEN>` и экспортит их → `deploy.sh`/`notify.sh` шлют TG
  через реле (фолбэк на прямой/`NOTIFY_PROXY`, если реле недоступно). Отдельно
  настраивать на ноде не нужно.
- **Мастер-гейт.** На билинге включи `APPAZ_NOTIFY_RELAY_ENABLED=true` (Админка →
  Файлы → business_settings). Эндпоинт форвардит только если на мастере
  существует директория раздачи этого токена (`/var/www/appaz-deploy/<TOKEN>`) и
  в пределах рейт-лимита (`APPAZ_NOTIFY_RATE_PER_HOUR`/час на токен).
- **Revoke (отзыв у друга/временной ноды).** `rm -rf /var/www/appaz-deploy/<TOKEN>`
  — одним движением убивает И bootstrap (нода больше не скачается), И реле (мастер
  вернёт 403, нода перестанет слать TG через мастер). Это тот же каталог из §1.2.
- **Домен vs IP.** Используй домен с валидным сертификатом (тогда `curl`
  проверяет TLS). По голому IP валидного TLS нет: первый хоп `curl | bash`
  окажется неаутентифицированным (риск MITM) — годится только в доверенной
  сети. Если очень надо по IP — подними отдельный сертификат или используй
  домен, указывающий на мастер.
