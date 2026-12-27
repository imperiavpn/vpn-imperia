# Runbook: bootstrap гео-файлов (geoip/geosite) для клиентских конфигов

## Проблема («замкнутый круг»)

Клиент (Happ / Karing / v2rayTun) на чистой ОС при первом подключении:

1. **Без VPN** не может скачать `geoip.dat` / `geosite.dat` с `github.com`
   (блок в РФ / нет корневых сертификатов).
2. **С VPN** конфиг тоже ломается: правила `Bypass RU` внутри опираются на
   `geoip:ru` / `geosite:*`, которых нет на устройстве → routing и DNS-резолв
   github падают («узел github.com не найден») → гео-файлы не скачать.

Круг: чтобы скачать гео — нужен рабочий routing, а для routing нужны гео.

Где это в нашем коде: подписку отдаёт `api/web.get_subscription`
(`/sub/{id}`). **Только Happ** (UA содержит `happ`) дополнительно получает
`happ://routing/onadd/<base64(routing.json)>` — Happ-формат из
`core/routing.json` (правится через админку «Файлы», горячо перечитывается).
Именно там раньше `Geoipurl`/`Geositeurl` вели на github.

## Решение

1. **Раздаём гео со своего домена подписки** — `GET /geo/geoip.dat`,
   `/geo/geosite.dat` (роут `api/web.geo_file`, публичный, как `/sub`). Клиент
   этот домен и так достаёт без VPN (он же качает с него подписку), поэтому
   зависимость от github исчезает.
   - Файлы лежат в `GEO_FILES_DIR`, обновляются `scripts/update_geo_files.sh`
     по systemd-timer.
   - Если файла ещё нет — sihaweb сам подтянет его с `GEO_MIRROR_BASE`
     (fastly/jsdelivr; сервер до него достаёт) и закеширует. Если и это не
     удалось — отдаёт `307` на зеркало (последний шанс).
2. **Статические правила** для критичных узлов в `routing.json` — литеральные
   `domain:github.com` / `domain:githubusercontent.com` / наш домен в
   `ProxySites`. Они **не зависят** от geosite/geoip и работают при полностью
   отсутствующих гео-файлах.
3. **Bootstrap DNS** — DoH с уже статическими IP (`RemoteDNSIP: 1.1.1.1`,
   `DomesticDNSIP: 77.88.8.8`), не зависит от geosite. Опционально пиним наш
   домен в `DnsHosts` (см. ниже), чтобы резолв гео-хоста был мгновенным.

## Деплой

### 1. Код (sihaweb): роут `/geo` + конфиг

```bash
cd /opt/vpn_billing/backend
git checkout main && git pull origin main
# (опционально) выделенная папка под гео вместо дефолтной siha-billing/geo:
#   echo 'GEO_FILES_DIR=/var/lib/sihavpn-geo' >> siha-billing/.env
sudo systemctl restart sihaweb        # поднимет роут /geo и прочитает GEO_* из .env
```

### 2. Проверить, откуда мастер вообще достаёт гео (мастер в РФ!)

Мастер-сервер физически в РФ и до `github.com` **не дотянется**. До зеркала
`fastly.jsdelivr.net` — может дотянуться, а может и нет. Проверь ПЕРЕД тем как
трогать `routing.json` — смотри `%{size_download}`, **не только** `%{http_code}`:

```bash
# что реально доступно с мастера (ВАЖЕН размер, не только код):
curl -sS -o /dev/null -w "fastly:  %{http_code}  %{size_download} bytes  %{time_total}s\n" \
  https://fastly.jsdelivr.net/gh/Loyalsoldier/v2ray-rules-dat@release/geoip.dat
curl -sS -o /dev/null -w "github:  %{http_code}  %{size_download} bytes  %{time_total}s\n" \
  https://github.com/Loyalsoldier/v2ray-rules-dat/releases/latest/download/geoip.dat
# через наш заграничный узел (подставь свой proxy — формат как PROXY_URL):
curl -sS --proxy 'http://user:pass@node:port' -o /dev/null -w "via-node: %{http_code}  %{size_download} bytes  %{time_total}s\n" \
  https://github.com/Loyalsoldier/v2ray-rules-dat/releases/latest/download/geoip.dat
```

- `geoip.dat` должен быть ~16 МБ, `geosite.dat` ~11 МБ. **HTTP 200 c крошечным
  телом = битый файл, не успех.**
- ⚠️ **Боевой режим отказа (окт-2026):** `fastly`/jsdelivr отдаёт `geoip.dat`
  как `200`, но **199 байт** (битьё на их стороне, `x-cache: HIT` надолго);
  `geosite.dat` при этом нормальный (~11 МБ). Настоящий 16 МБ `geoip.dat` есть
  **только на github**, а он из РФ заблокирован. Скрипт `update_geo_files.sh`
  проверяет размер **каждого источника по очереди** и при битом ответе зеркала
  сам пробует github — но github из РФ-мастера достаётся только через
  `GEO_FETCH_PROXY`. Поэтому для geoip на РФ-мастере прокси **обязателен**, пока
  jsdelivr отдаёт битьё (одного зеркала мало).
- Если `fastly` отдаёт оба файла нормального размера — оставляем прямой fetch,
  ничего не задаём.
- Если fastly битый/не отвечает, а `via-node` (github через узел) даёт `200` и
  ~16 МБ — тянем **через наш узел**: задай `GEO_FETCH_PROXY` (в `.env` для
  sihaweb и в `Environment=` юнита `sihageo-update.service`). Это и есть решение
  для РФ-мастера — качаем гео там, где заграница доступна (через собственный
  VPN-узел / 3proxy на ноде).

```bash
# пример: включить proxy для фетча
echo 'GEO_FETCH_PROXY=http://user:pass@node:port' >> /opt/vpn_billing/backend/siha-billing/.env
# и раскомментировать ту же строку в sihageo-update.service (Environment=...)
```

### 3. Наполнить и держать гео-файлы свежими (systemd-timer)

```bash
cd /opt/vpn_billing/backend
sudo cp scripts/systemd/sihageo-update.service scripts/systemd/sihageo-update.timer /etc/systemd/system/
# если менял GEO_FILES_DIR — поправь Environment= в sihageo-update.service
sudo systemctl daemon-reload
sudo systemctl enable --now sihageo-update.timer   # ежедневно ~04:30
sudo systemctl start sihageo-update.service        # первый прогон сразу
journalctl -u sihageo-update --since "1 min ago" --no-pager
```

Проверка раздачи:
```bash
curl -sSI https://<домен-подписки>/geo/geoip.dat | head -5      # 200 + application/octet-stream
curl -sSI https://<домен-подписки>/geo/geosite.dat | head -5
```

> Примечание: серверный fetch в sihaweb — это запасной путь. Основной
> «наполнитель» — таймер, он не зависит от прав записи процесса sihaweb.

### 4. Обновить живой `routing.json` (Happ) через админку

Живой `core/routing.json` **не в git** (правится через админку → «Файлы»).
Открой его там и замени содержимое на версию ниже (подставь свой домен; при
желании — реальный IP сервера в `DnsHosts` для мгновенного bootstrap). Файл
подхватывается сразу, рестарт не нужен.

```json
{
  "Name": "SihaVPN-RU-Bypass",
  "GlobalProxy": "true",
  "RemoteDNSType": "DoH",
  "RemoteDNSDomain": "https://cloudflare-dns.com/dns-query",
  "RemoteDNSIP": "1.1.1.1",
  "DomesticDNSType": "DoH",
  "DomesticDNSDomain": "https://common.dot.dns.yandex.net/dns-query",
  "DomesticDNSIP": "77.88.8.8",
  "Geoipurl": "https://sihavpn.site/geo/geoip.dat",
  "Geositeurl": "https://sihavpn.site/geo/geosite.dat",
  "DnsHosts": {
    "cloudflare-dns.com": "1.1.1.1",
    "common.dot.dns.yandex.net": "77.88.8.8",
    "sihavpn.site": "СЮДА_IP_СЕРВЕРА_ПОДПИСКИ"
  },
  "ProxySites": [
    "domain:github.com",
    "domain:githubusercontent.com",
    "domain:sihavpn.site",
    "domain:seasonvar.ru",
    "domain:rutracker.org",
    "domain:rezka.ag",
    "domain:nnmclub.to"
  ],
  "DirectSites": [
    "domain:gosuslugi.ru", "domain:mos.ru", "domain:sberbank.ru", "domain:sber.ru",
    "domain:tbank.ru", "domain:tinkoff.ru", "domain:alfabank.ru", "domain:vtb.ru",
    "domain:yandex.ru", "domain:ya.ru", "domain:vk.com", "domain:mail.ru", "domain:avito.ru"
  ],
  "BlockSites": [
    "domain:pornhub.com", "domain:xvideos.com", "domain:xnxx.com", "domain:xhamster.com"
  ],
  "DirectIp": [
    "geoip:ru", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"
  ],
  "BlockIp": [],
  "ProxyIp": [],
  "DomainStrategy": "IPIfNonMatch",
  "FakeDNS": "false"
}
```

> `СЮДА_IP_СЕРВЕРА_ПОДПИСКИ` необязателен: без него домен резолвится через DoH
> (1.1.1.1) — тоже без geosite. Пин делает первый резолв мгновенным и
> независимым даже от DoH. Если IP сервера меняется — не пинуй, полагайся на DoH.

## Эталонный `dns` + `routing` для голого Xray/sing-box

Если/когда начнём эмитить полный конфиг (не только список ссылок) — блок,
работающий при **полностью отсутствующих** гео-файлах:

```jsonc
"dns": {
  "hosts": {                                     // bootstrap без geosite/geoip
    "sihavpn.site": "IP_СЕРВЕРА",
    "cloudflare-dns.com": "1.1.1.1",
    "dns.google": "8.8.8.8"
  },
  "servers": ["https://1.1.1.1/dns-query", "1.1.1.1"],
  "queryStrategy": "UseIP"
},
"routing": {
  "domainStrategy": "IPIfNonMatch",
  "rules": [
    { "type": "field", "outboundTag": "proxy",
      "domain": ["domain:github.com", "domain:githubusercontent.com", "domain:sihavpn.site"] },
    { "type": "field", "outboundTag": "direct", "ip": ["geoip:private"] },
    { "type": "field", "outboundTag": "direct", "domain": ["regexp:.*\\.ru$", "geosite:category-ru"] },
    { "type": "field", "outboundTag": "direct", "ip": ["geoip:ru"] },
    { "type": "field", "outboundTag": "proxy", "network": "tcp,udp" }
  ]
}
```
Первое правило и `dns.hosts` — литеральные, `.dat` не нужны. `regexp:.*\.ru$`
даёт RU-bypass ещё до загрузки geosite; `geoip:ru`/`geosite:*` активируются,
когда `.dat` уже скачаны с нашего `/geo`.

## Альтернатива: раздача через nginx (вместо FastAPI-роута)

Если хочешь снять раздачу с приложения — отдавай статикой на vhost домена
подписки (тогда `/geo/` до sihaweb не долетит):

```nginx
location /geo/ {
    alias /var/lib/sihavpn-geo/;          # = GEO_FILES_DIR
    default_type application/octet-stream;
    add_header Cache-Control "public, max-age=86400";
}
```
Таймер `sihageo-update` тот же. FastAPI-роут можно оставить как fallback.

## Заметки по приложениям

- **Happ** — чиним полностью через `routing.json` (см. выше).
- **Karing / v2rayTun / Hiddify** — получают только список `vless://`; их
  geo/routing внутренний, через подписку-список мы его не переопределяем.
  Митигейшн: (а) vless-ссылки коннектятся без гео (тоннель поднимается), (б)
  `Geoipurl` в их UI можно указать на наш `https://<домен>/geo/geoip.dat`.
  Полное решение для них — эмитить готовый конфиг под приложение (отдельная
  задача).

## Проверка «на чистую»

1. `curl -I https://<домен>/geo/geoip.dat` → `200`.
2. Happ на чистом устройстве (сбросить кэш/переустановить) → импорт подписки →
   включить VPN → убедиться, что гео скачались и Bypass RU работает (рос. сайты
   идут напрямую, зарубежные — через прокси).

## Откат

- Роут `/geo` безвреден: если не нужен — просто не указывай его в `routing.json`
  и не ставь таймер.
- Вернуть старый `routing.json` — через админку (там же есть `.bak`, см.
  `config_files.save_file`).
- Код: `git revert` merge-коммита ветки `claude/geo-bootstrap-fix` + рестарт
  sihaweb.
