"""Master-only provider adapters. Never accept a base URL or proxy from a node."""
import re
import os
import logging
import httpx
from core import services, owner

CF = "https://api.cloudflare.com/client/v4"
# Telegram uses a secret in the request path. Suppress httpx's URL-bearing INFO records.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def profile(kind, probe=None):
    if kind not in ("cloudflare", "install-log", "install-proxy"):
        raise ValueError("Неизвестный сервис.")
    with owner.db() as c:
        row = c.execute("SELECT * FROM integrations WHERE kind=?", (kind,)).fetchone()
        if probe is None and (not row or not row["enabled"]):
            raise ValueError("Сервис выключен.")
        data = services.decode(row) if row else {}
    if probe is not None:
        for key in services.CATALOG[kind][1]:
            if isinstance(probe.get(key), str) and probe[key]:
                data[key] = probe[key].strip()
    validate(kind, data)
    return data


def validate(kind, data):
    if kind == "cloudflare":
        if not re.fullmatch("[a-fA-F0-9]{32}", data.get("CF_ACCOUNT_ID", "")):
            raise ValueError("Введите Account ID Cloudflare из 32 шестнадцатеричных символов.")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{20,512}", data.get("CF_INSTALL_TOKEN", "")):
            raise ValueError("Проверьте API-токен Cloudflare.")
    if kind == "install-log" and (
        not re.fullmatch(r"[0-9]+:[\w-]{25,}", data.get("INSTALL_BOT_TOKEN", ""), re.ASCII)
        or not re.fullmatch(r"-?[1-9]\d{0,18}", str(data.get("INSTALL_CHAT_ID", "")))
    ):
        raise ValueError("Проверьте токен и числовой chat_id.")
    if kind == "install-proxy" and (
        not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", data.get("PROXY_LOGIN", ""))
        or not re.fullmatch(r"[a-zA-Z0-9_!@%+=.,~-]{12,120}", data.get("PROXY_PASSWORD", ""))
    ):
        raise ValueError("3proxy — логин до 48 знаков, пароль 12–120 знаков. Разрешены латиница, цифры и _!@%+=.,~-")


class Cloudflare:
    def __init__(self, account, transport=None, *, route=None, connection=None):
        self.connection = connection
        self.route = route
        self.account = account["CF_ACCOUNT_ID"].lower()
        self.headers = {"Authorization": "Bearer " + account["CF_INSTALL_TOKEN"]}
        self.transport = transport

    def client(self, address, timeout):
        from core.http_client import RoutedClient
        return RoutedClient("cloudflare", override=self.route, direct_address=address, connection=self.connection,
                            transport=self.transport, follow_redirects=False, timeout=timeout)

    async def request(self, path, *, params=None, payload=None, method=None):
        try:
            async with self.client(os.environ.get("IMPERIA_MASTER_IP"), 12) as client:
                res = await client.request(method or ("GET" if payload is None else "POST"), CF + path,
                                           headers=self.headers, params=params, json=payload)
                if res.status_code == 403:
                    raise PermissionError
                data = res.json()
        except PermissionError:
            right = "Zone:Zone:Read" if path == "/zones" else "Zone:DNS:Edit" if payload else "Zone:DNS:Read или Edit"
            raise ValueError(f"Cloudflare HTTP 403. Проверьте {right} и IP-фильтр токена для выбранного маршрута.") from None
        except httpx.ProxyError:
            raise ValueError("Нет доступных прокси для Cloudflare. Проверьте пул мастера.") from None
        except (httpx.HTTPError, ValueError):
            raise ValueError("Нет корректного ответа Cloudflare. Проверьте сеть и IP-фильтр токена.") from None
        if not isinstance(data, dict):
            raise ValueError("Нет корректного ответа Cloudflare.")
        if not res.is_success or not data.get("success"):
            if res.status_code == 429:
                raise ValueError("Лимит Cloudflare. Повторите позднее.")
            permission = ("Zone:Zone:Read" if path == "/zones" else
                          "Zone:DNS:Edit" if payload else "Zone:DNS:Read или Edit")
            raise ValueError(f"Cloudflare HTTP {res.status_code}. Проверьте {permission}, Account ID, "
                             "токен, доступ к зоне и исходящий IP выбранного маршрута.")
        return data

    async def zones(self):
        found = {}
        for page in range(1, 101):
            data = await self.request("/zones", params={"account.id": self.account, "status": "active",
                                                         "page": page, "per_page": 50})
            for z in data["result"]:
                if z.get("account", {}).get("id") != self.account or z.get("status") != "active":
                    continue
                found[z["name"].lower()] = z
            if page >= data.get("result_info", {}).get("total_pages", 1):
                break
        if not found:
            raise ValueError("Нет доступных активных зон. Проверьте Zone:Zone:Read, Account ID и область токена.")
        return found

    async def _list_records(self, zone, filters):
        records = []
        for page in range(1, 101):
            data = await self.request(f"/zones/{zone}/dns_records", params={
                **filters, "page": page, "per_page": 100,
            })
            records.extend(data["result"])
            if page >= data.get("result_info", {}).get("total_pages", 1):
                return records
        raise ValueError("DNS не проверен: слишком много страниц записей.")

    async def records(self, zone, name):
        return await self._list_records(zone, {"name": name})

    async def addresses(self, zone, ip):
        rows = await self._list_records(zone, {"type": "A", "content.exact": ip})
        return [r for r in rows if r.get("type") == "A" and r.get("content") == ip]

    async def dns_only(self, zone, record_id):
        if not re.fullmatch("[a-fA-F0-9]{32}", record_id):
            raise ValueError("DNS не подтверждён: неверный идентификатор записи.")
        await self.request(f"/zones/{zone}/dns_records/{record_id}", method="PATCH", payload={"proxied": False})

    async def create(self, zone, name, ip, tag):
        data = await self.request(f"/zones/{zone}/dns_records",
                                  payload={"type": "A", "name": name, "content": ip,
                                           "proxied": False, "ttl": 1, "comment": tag})
        return data["result"]

    async def probe(self):
        zones = await self.zones()
        warning = []
        read_missing = []
        for name, zone in zones.items():
            rights = zone.get("permissions") or []
            if rights and not any(p in ("#zone:read", "#zone:edit") for p in rights):
                read_missing.append(name)
            if rights and not any("dns_records:edit" in p or "dns_records:write" in p for p in rights):
                warning.append(name)
        if read_missing:
            raise ValueError("Cloudflare не показывает Zone:Zone:Read для " + ", ".join(read_missing)
                             + ". Добавьте Zone → Zone → Read для нужных зон.")
        first = next(iter(zones))
        try:
            await self.records(zones[first]["id"], first)
        except ValueError as exc:
            raise ValueError(f"Зоны читаются ({len(zones)}). Проверка DNS {first} — {exc}") from None
        msg = f"Zone:Zone:Read — список доступен, активных зон {len(zones)}. DNS читается для {first}. "
        if warning:
            msg += "В списке прав не видно Zone:DNS:Edit для " + ", ".join(warning) + ". "
        return msg + "Запись без изменений DNS не подтверждается. Для создания A нужен Zone:DNS:Edit.", sorted(zones)


async def notify(data, text, *, route=None):
    try:
        from core.http_client import RoutedClient
        async with RoutedClient("install-log", override=route, timeout=6, follow_redirects=False) as client:
            resp = await client.post("https://api.telegram.org/bot" + data["INSTALL_BOT_TOKEN"] + "/sendMessage",
                                     json={"chat_id": data["INSTALL_CHAT_ID"], "text": text})
            if resp.is_success and resp.json().get("ok"):
                return
    except (httpx.HTTPError, ValueError):
        pass
    raise ValueError("Telegram недоступен. Проверьте токен, chat_id и разрешение отправлять сообщения.")
