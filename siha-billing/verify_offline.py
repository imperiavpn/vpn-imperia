"""Run the same offline verification in a local checkout and CI."""
import os
from pathlib import Path
import subprocess
import sys

BASE = Path(__file__).resolve().parent


def main():
    # Keep only OS paths needed by Python, git, Node and the local Chromium runtime.
    keep = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "LANG", "LC_ALL", "CHROME_BIN", "PLAYWRIGHT_BROWSERS_PATH",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(IMPERIA_PROFILE="test", PYTHONUTF8="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    python = [sys.executable, "-s", "-B"]
    for args in [
        [*python, "-m", "ruff", "check", ".", "--no-cache"],
        [*python, "check_package.py"],
        [*python, "tests/check_node_deploy.py"],
        [*python, "local.py", "simulate"],
        [*python, "-m", "pytest", "-p", "pytest_asyncio.plugin", "-o", "asyncio_default_fixture_loop_scope=function",
         "tests", "-q", "--tb=short", "-ra"],
    ]:
        subprocess.run(args, cwd=BASE, env=env, check=True)
    env["NODE_PATH"] = str(BASE.parent / ".venv/browser/node_modules")
    subprocess.run(["node", "tests/browser_offline.cjs", sys.executable],
                   cwd=BASE, env=env, check=True, timeout=90)


if __name__ == "__main__":
    main()
