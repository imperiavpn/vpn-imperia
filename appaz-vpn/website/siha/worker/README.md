# Siha contact-form worker (Cloudflare Email Worker)

Обрабатывает форму заявки заглушки `siha.one` и шлёт письмо на
`sihaclaude@gmail.com` через нативный `send_email`-биндинг Cloudflare — без
внешних почтовых сервисов. Honeypot-поле `company` отсекает ботов.

## 1. Email Routing на siha.one (в дашборде Cloudflare)
1. Cloudflare → зона **siha.one** → **Email** → **Email Routing** → **Enable**
   (Cloudflare сам добавит MX/SPF-записи в siha.one — это нормально).
2. **Destination addresses** → добавить `sihaclaude@gmail.com` → прийдёт письмо
   с подтверждением → **verify** (обязательно, иначе `send()` не сработает).
3. **Custom addresses** → добавить `support@siha.one` → **forward to**
   `sihaclaude@gmail.com`. Тогда и `mailto:support@siha.one` в заглушке работает.

## 2. Деплой воркера
```bash
npm i -g wrangler        # если не установлен
wrangler login           # авторизация в твой Cloudflare-аккаунт
cd appaz-vpn/website/siha/worker
wrangler deploy
```
После деплоя wrangler напечатает URL вида
`https://siha-contact.<account>.workers.dev`.

## 3. Подключить форму (поток: браузер → нода → CF Worker → почта)
Форма заглушки шлёт POST **same-origin** на саму ноду (`/api/apply/access`), а
nginx ноды проксирует это на воркер (server-side). Так у браузера нет CORS и
запрос выглядит «родным» сайту. Локация `/api/apply/access` уже в nginx-конфиге
ноды (`nginx/appaz.conf`) и ставится `deploy.sh` автоматически.

Нужно лишь **указать ноде хост воркера** через env при деплое:
```bash
sudo SITE=siha CONTACT_HOST=<хост-воркера> DOMAIN=... CF_TOKEN=... bash deploy.sh --auto
```
`<хост-воркера>` — один из:
- **`api.siha.one`** (аккуратно): в Cloudflare заведи запись `api` (A/AAAA/CNAME,
  **оранжевая тучка**) + Workers **Route** `api.siha.one/*` → `siha-contact`.
- **`siha-contact.<account>.workers.dev`** (просто): без DNS, воркер доступен сразу.

Воркер отвечает на POST по любому пути (nginx шлёт на `/access`).

## 4. Проверка
- Открой заглушку на ноде, заполни форму → письмо на gmail.
- Напрямую воркер:
  `curl -X POST https://<хост-воркера>/access -H 'Content-Type: application/json' \
    -d '{"name":"Test","email":"a@b.com","message":"hi"}'` → `{"ok":true}` + письмо.
- Через ноду (как браузер):
  `curl -X POST https://<домен-ноды>/api/apply/access -H 'Content-Type: application/json' \
    -d '{"name":"Test","email":"a@b.com","message":"hi"}'` → `{"ok":true}` + письмо.

## Заметки
- `CONTACT_FROM` (`noreply@siha.one`) — адрес-отправитель на зоне siha.one;
  менять в `wrangler.toml` (`[vars]`) и там же `destination_address`.
- Origin-allowlist для CORS — в `worker.js` (`ALLOW_ORIGINS`); добавляй домены
  нод, где висит заглушка.
- Хочешь свой домен вместо workers.dev — Workers Routes на проксируемый
  (оранжевая тучка) хост, напр. `forms.siha.one/*`. Для нод с DNS-only это не
  нужно — workers.dev работает всегда.
