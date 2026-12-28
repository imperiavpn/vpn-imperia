"""Build a signed VPN Imperia node release or verify a release before extraction."""

from io import BytesIO
from pathlib import Path
import argparse
import os
import re
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

MAGIC = b"VPN-IMPERIA-AGENT-1\0"


def build(folder, signer):
    if not isinstance(signer, Ed25519PrivateKey):
        raise ValueError("An operator Ed25519 signing key is required")
    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as z:
        for path in sorted(folder.rglob("*")):
            if path.is_file() and (path.suffix == ".sh" or path.name == "release.py"):
                if path.resolve() != path:
                    raise ValueError("No symlinks in release")
                z.writestr(path.relative_to(folder).as_posix(), path.read_bytes())
    payload = MAGIC + buf.getvalue()
    return signer.sign(payload) + payload


def verify(blob, public):
    if (
        not isinstance(public, Ed25519PublicKey)
        or not blob[64:].startswith(MAGIC)
        or len(blob) > 3000000
    ):
        raise ValueError("Expected signed release")
    public.verify(blob[:64], blob[64:])
    with ZipFile(BytesIO(blob[64 + len(MAGIC) :])) as z:
        names = z.namelist()
        if not {"node-agent.sh", "update-agent.sh", "release.py", "lib/xui-db.sh"} <= set(names):
            raise ValueError("Incomplete package")
        if len(set(names)) != len(names) or sum(i.file_size for i in z.infolist()) > 8000000:
            raise ValueError("Invalid archive")
        if not all(re.fullmatch(r"(?:lib/)?[a-z0-9-]+\.sh|release\.py", n) for n in names):
            raise ValueError("Unexpected filename")
        return {name: z.read(name) for name in names}


def install(blob, public, root):
    files = verify(blob, public)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "deploy"
        for name, data in files.items():
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            dest.chmod(0o750)
        (Path(tmp) / "release.bin").write_bytes(blob)
        # Switch the full directory, restore the previous one on incomplete installation.
        previous = Path(tmp) / "previous"
        active = root / "deploy"
        active.rename(previous)
        try:
            stage.rename(active)
            os.replace(Path(tmp) / "release.bin", root / "release.bin")
        except OSError:
            if active.exists():
                active.rename(stage)
            previous.rename(active)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["build", "verify", "install"])
    parser.add_argument("bundle", type=Path)
    parser.add_argument("key", type=Path)
    args = parser.parse_args()
    if args.action == "build":
        priv = serialization.load_pem_private_key(args.key.read_bytes(), password=None)
        release = build(Path(__file__).resolve().parent, priv)
        verify(release, priv.public_key())
        args.bundle.write_bytes(release)
    else:
        pub = serialization.load_pem_public_key(args.key.read_bytes())
        payload = args.bundle.read_bytes()
        if args.action == "verify":
            verify(payload, pub)
        else:
            install(payload, pub, Path("/opt/vpn-imperia"))
