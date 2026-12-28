"""Build the offline development bundle from an allowlist and check its contents."""
from pathlib import Path
import json
import re
import zipfile

from core import imperia

BASE = Path(__file__).resolve().parent
BUNDLE = BASE.parent / ".imperia" / "vpn-imperia-local.zip"
COMPONENTS = ("api", "bot", "core", "frontend", "panel", "stores", "workers")
FIXED = {
    "frontend/public/humans.txt", "frontend/public/crown.svg", "frontend/public/seal.svg",
    "local.py", "requirements.txt", "scripts/__init__.py",
    "scripts/001_imperia.sql", "scripts/002_subscriptions.sql", "scripts/003_checkout.sql", "scripts/004_billing.sql", "scripts/005_devices.sql", "scripts/006_draws.sql", "scripts/007_admin_access.sql", "scripts/008_api.sql", "scripts/009_retire_billing.sql", "scripts/010_identity.sql", "scripts/011_admin.sql", "scripts/012_fleet.sql", "scripts/013_orchestration.sql",
    "scripts/migrate.py", "scripts/system_control.py", "core/email_rules.json",
}
# No token-bearing URLs or real device details in diagnostics.
FORBIDDEN = re.compile(
    r"(?i)sihavpn\.(?:site|ru)|siha\.(?:one|lat|site)\b|appaz\.xyz|hrump\.cfd"
    r"|siha(?:vpn|support)_?(?:news|bot)\b|t\.me/@?siha|github\.com/[^/\s]+/vpn-billing"
    r"|@sihasupport\b|193\.164\.155\.58|89\.124\.112\.97|31\.76\.24\.128"
    r"|vless://[a-f0-9-]{36}@(?!127\.0\.0\.1)|-----BEGIN (?:OPENSSH |RSA )?PRIVATE KEY-----"
)


def package_paths():
    for name in sorted(FIXED):
        yield BASE / name
    yield from sorted(BASE.glob("*.json.example"))
    for name in COMPONENTS:
        for path in sorted((BASE / name).rglob("*")):
            if (path.suffix in {".py", ".lua", ".js", ".css", ".html"}
                    or path.name.endswith(".json.example")
                    or path.is_relative_to(BASE / "frontend/files/brand")
                    and path.suffix in {".webp", ".png", ".ico", ".mp4"}):
                yield path


def check_text(name, text):
    # Only the literal, user-activated footer link is external. Never exempt asset URLs.
    if Path(name).as_posix() in {"frontend/public/shell.html", "siha-billing/frontend/public/shell.html"}:
        text = text.replace(
            '<a class="credit" href="https://t.me/MuhammadAmadi" target="_blank" '
            'rel="noopener noreferrer">Разработка: @MuhammadAmadi</a>', "", 1,
        )
    if name.endswith(".html") and re.search(
            r"""(?i)\b(?:src|href|action)\s*=\s*["'](?:https?:)?//""", text):
        raise ValueError(f"{name}: remote HTML destination")
    for line, value in enumerate(text.splitlines(), 1):
        if FORBIDDEN.search(value.replace("\\.", ".")):
            raise ValueError(f"{name}:{line}: legacy destination or credential")
    if name.endswith(".json.example"):
        imperia.validate_file(Path(name).name.removesuffix(".example"), json.loads(text))


def build():
    paths = list(package_paths())
    for path in paths:
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Unexpected package member: {path.name}")
        if path.suffix not in {".webp", ".png", ".ico", ".mp4"}:
            check_text(str(path.relative_to(BASE)), path.read_text(encoding="utf-8"))
    for name in (".env.example", ".env.audit.example"):
        check_text(name, (BASE / name).read_text(encoding="utf-8"))
    BUNDLE.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(BUNDLE, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in paths:
            archive.write(path, "siha-billing/" + path.relative_to(BASE).as_posix())
    with zipfile.ZipFile(BUNDLE) as archive:
        if archive.testzip() is not None:
            raise ValueError("Bundle failed integrity check")
        for name in archive.namelist():
            if Path(name).suffix not in {".webp", ".png", ".ico", ".mp4"}:
                check_text(name, archive.read(name).decode("utf-8"))
    print(f"VPN Imperia: verified {len(paths)} files in {BUNDLE.name}")


if __name__ == "__main__":
    build()
