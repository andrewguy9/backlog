"""Print a launchd agent plist for backlogd using absolute paths, XML escaped.

    python deploy/launchd/render_agent.py --venv ~/.local/share/backlog/venv \
        [--socket /tmp/reserved-501.sock] [--env PATH=/opt/homebrew/bin:/usr/bin:/bin]
"""

import argparse
import plistlib
import sys
from pathlib import Path


def render(venv: Path, socket: str | None, env: list[str]) -> dict:
    venv = venv.expanduser().absolute()
    home = Path.home()
    variables = {}
    for item in env:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise SystemExit(f"--env expects KEY=VALUE, got {item!r}")
        variables[key] = value
    if socket:
        variables["RESERVED_SOCKET"] = socket
    agent = {
        "Label": "com.backlog.backlogd",
        "ProgramArguments": [str(venv / "bin" / "python"), "-m", "backlog.daemon"],
        "RunAtLoad": True,
        # Restart after the exit 1 that follows a reserved restart, but not
        # after a clean stop.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 5,
        # launchd signals only backlogd; backlogd terminates its children and
        # needs its --kill-grace (10 s) plus a margin before launchd gives up.
        "ExitTimeOut": 30,
        "StandardOutPath": str(home / "Library" / "Logs" / "backlogd.log"),
        "StandardErrorPath": str(home / "Library" / "Logs" / "backlogd.log"),
    }
    if variables:
        agent["EnvironmentVariables"] = variables
    return agent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--venv", type=Path, required=True, help="virtual environment where backlog is installed")
    parser.add_argument("--socket", help="reserved socket, if not the per-user macOS default")
    parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                        help="environment for backlogd and every task it runs; repeatable")
    args = parser.parse_args()
    plistlib.dump(render(args.venv, args.socket, args.env), sys.stdout.buffer)


if __name__ == "__main__":
    main()
