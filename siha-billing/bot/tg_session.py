"""No external Telegram transport in local or test."""
async def make_bot(token: str, *, label: str = "bot"):
    raise PermissionError("Live Telegram is disabled in this profile")
