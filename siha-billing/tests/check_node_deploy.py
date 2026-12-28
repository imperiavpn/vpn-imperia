"""Check the self-contained node setup step against temporary panel settings only."""
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "appaz-vpn" / "deploy" / "deploy.sh"
SETTINGS = {"subEnable": "true", "subJsonEnable": "true",
            "subJsonAlwaysArray": "true", "subJsonPath": "/json/"}


def settings_sql():
    content = SCRIPT.read_bytes()
    assert sha256(content).hexdigest() == SCRIPT.with_suffix(".sh.sha256").read_text().strip()
    return content.decode().split("cat <<'SQL'\n", 1)[1].split("\nSQL\n", 1)[0]


async def check_postgres(owner):
    # The application database has no panel. Restrict all unqualified names to pg_temp.
    async with owner.transaction():
        await owner.execute("SET LOCAL search_path TO pg_temp")
        await owner.execute("""CREATE TEMP TABLE settings (id serial PRIMARY KEY, key text, value text)
                              ON COMMIT DROP""")
        await owner.execute("INSERT INTO settings (key,value) VALUES ('custom','keep'),('subEnable','false')")
        for _ in range(2):
            await owner.execute(settings_sql())
            rows = await owner.fetch("SELECT key,value FROM pg_temp.settings")
            assert len(rows) == 5 and dict(rows) == dict(SETTINGS, custom="keep")
    print("3x-ui settings: PostgreSQL temporary table passed")


def main():
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    settings_sql()
    bash = "bash"
    if sys.platform == "win32":
        bash = str(Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe")
    subprocess.run([bash, "-n", str(SCRIPT)], check=True, timeout=10)
    # Parse the new agent without running privileged code, pin checks or network requests.
    folder = ROOT / "node-agent" / "deploy"
    scripts = sorted(folder.rglob("*.sh")) + [folder.parent / "bootstrap.sh"]
    assert len(scripts) >= 12
    for script in scripts:
        subprocess.run([bash, "-n", str(script)], check=True, timeout=10)
    print(f"Agent: {len(scripts)} shell scripts parsed")
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "panel fixture.db"
        db_arg = path.as_posix()
        if sys.platform == "win32":
            db_arg = "/" + db_arg[0].lower() + db_arg[2:]
        command = [bash, str(SCRIPT), "--configure-3x-ui", "sqlite", db_arg]
        for invalid in ([bash, str(SCRIPT)], command):
            assert subprocess.run(invalid, capture_output=True, timeout=10).returncode
        assert not path.exists()
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT);
                INSERT INTO settings (key,value) VALUES ('custom','keep'),('subEnable','false'),
                    ('subJsonPath','/old/');
            """)
            for _ in range(2):
                subprocess.run(command, check=True, timeout=10)
                rows = db.execute("SELECT key,value FROM settings").fetchall()
                assert len(rows) == 5 and dict(rows) == dict(SETTINGS, custom="keep")
            db.executescript("""
                UPDATE settings SET value='false' WHERE key='subEnable';
                INSERT INTO settings(key,value) VALUES ('subPath','/json/');
            """)
            assert subprocess.run(command, capture_output=True, timeout=10).returncode
            assert db.execute("SELECT value FROM settings WHERE key='subEnable'").fetchone() == ("false",)
    print("3x-ui settings: SQLite, idempotency, disabled legacy entry and rollback passed")


if __name__ == "__main__":
    main()
