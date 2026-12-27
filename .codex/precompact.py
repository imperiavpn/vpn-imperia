"""Local Codex PreCompact hook for VPN Imperia. No chat or server access."""

import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from textwrap import indent

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "SESSION_STATE.md"
MARKER = "<!-- checkpoint -->"


def git(*args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
         "-c", "core.quotePath=false", *args],
        cwd=ROOT, encoding="utf-8", timeout=5,
    ).rstrip("\n")


def checkpoint(trigger):
    if STATE.is_symlink():
        raise ValueError("SESSION_STATE.md must be a regular file")
    original = STATE.read_bytes()
    notes, marker, _ = original.decode("utf-8-sig").replace("\r\n", "\n").partition(MARKER)
    if not marker:
        raise ValueError("Missing checkpoint marker")
    sections = notes.split("\n## ")
    selected = []
    for title in ("Ключевые решения", "Текущие задачи", "Beget"):
        section, = [s for s in sections if s.startswith(title + "\n")]
        if not section[len(title):].strip():
            raise ValueError(f"Empty section: {title}")
        selected.append("### " + section.strip())

    head = git("rev-parse", "--short", "HEAD")
    status = git("status", "--short", "--branch", "--untracked-files=all",
                 "--ignore-submodules=all")
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    snapshot = "\n\n".join(selected)
    output = f"""{notes.rstrip()}

{MARKER}

## Последний снимок

{timestamp} · `{trigger}` · HEAD `{head}`

### Git на момент чтения

{indent(status, "    ")}

<details>
<summary>Решения, задачи и Beget на момент снимка</summary>

{snapshot}

</details>
"""
    with tempfile.NamedTemporaryFile(dir=ROOT, prefix=".session-", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        path.write_text(output, encoding="utf-8", newline="\n")
        if STATE.read_bytes() != original:
            raise RuntimeError("SESSION_STATE.md changed during checkpoint")
        path.replace(STATE)
    finally:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--checkpoint"]:
        checkpoint("checkpoint")
    else:
        try:
            event = json.load(sys.stdin.buffer)
            if event["hook_event_name"] != "PreCompact" or event["trigger"] not in ("manual", "auto"):
                raise ValueError("Unexpected hook event")
            checkpoint(event["trigger"])
        except Exception as exc:
            print(json.dumps({"continue": False, "stopReason":
                f"VPN Imperia: не удалось сохранить SESSION_STATE.md ({exc}). Проверьте файл и Git."}))
        else:
            print("{}")
