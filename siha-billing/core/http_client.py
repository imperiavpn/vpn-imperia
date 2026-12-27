"""External adapters are disabled in the isolated profiles."""
def _external_proxied_hosts(proxy: str, telegram: bool) -> list[str]:
    """Список заблокированных в РФ хостов, которые надо гнать через PROXY_URL.
    Чистая функция (тест `tests/test_external_proxied_hosts.py`): без прокси —
    пусто (все external ходят напрямую); с прокси — cloudflare-челлендж и,
    при `telegram`, api.telegram.org (иначе notify_user → _send_telegram
    падает в ConnectTimeout и молча уходит в email-fallback)."""
    if not proxy:
        return []
    hosts = ["challenges.cloudflare.com"]
    if telegram:
        hosts.append("api.telegram.org")
    return hosts


async def get_external_client():
    raise PermissionError("External integrations are disabled in this profile")
