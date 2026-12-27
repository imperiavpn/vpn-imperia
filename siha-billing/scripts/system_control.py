"""The offline VPN Imperia package never controls system services."""


def service_status(name: str) -> str:
    return "disabled"


def restart_service(name: str) -> tuple[bool, str]:
    return False, "Управление системными службами отключено в локальном профиле."
