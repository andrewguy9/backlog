"""The launchd renderer and the systemd unit are the only deploy artefacts."""

import os
import plistlib
import shutil
import subprocess
import sys

RENDER = os.path.join(os.path.dirname(__file__), "..", "deploy", "launchd", "render_agent.py")
UNIT = os.path.join(os.path.dirname(__file__), "..", "deploy", "systemd", "user", "backlogd.service")
SYSTEM_UNIT = os.path.join(os.path.dirname(__file__), "..", "deploy", "systemd", "system", "backlogd.service")


def render(*args):
    r = subprocess.run([sys.executable, RENDER, *args], capture_output=True, check=True)
    return plistlib.loads(r.stdout), r.stdout


def test_render_uses_absolute_paths_and_escapes(tmp_path):
    venv = tmp_path / "odd & <name>"
    agent, raw = render("--venv", str(venv))
    assert agent["Label"] == "com.backlog.backlogd"
    assert agent["ProgramArguments"] == [str(venv / "bin" / "python"), "-m", "backlog.daemon"]
    assert agent["KeepAlive"] == {"SuccessfulExit": False}
    assert agent["ExitTimeOut"] > 10  # more than --kill-grace
    assert b"&amp;" in raw and b"&lt;name&gt;" in raw
    assert "EnvironmentVariables" not in agent
    if shutil.which("plutil"):
        p = tmp_path / "a.plist"
        p.write_bytes(raw)
        subprocess.run(["plutil", "-lint", str(p)], check=True, capture_output=True)


def test_render_socket_and_env(tmp_path):
    agent, _ = render("--venv", str(tmp_path), "--socket", "/var/run/reserved.sock", "--env", "PATH=/a:/b", "--env", "X=1=2")
    assert agent["EnvironmentVariables"] == {"PATH": "/a:/b", "X": "1=2", "RESERVED_SOCKET": "/var/run/reserved.sock"}


def test_render_rejects_bad_env(tmp_path):
    r = subprocess.run([sys.executable, RENDER, "--venv", str(tmp_path), "--env", "NOEQUALS"], capture_output=True, text=True)
    assert r.returncode != 0 and "KEY=VALUE" in r.stderr


import pytest


@pytest.mark.parametrize("path", [UNIT, SYSTEM_UNIT])
def test_units_survive_a_slow_reserved_restart(path):
    unit = open(path).read()
    assert "StartLimitIntervalSec=0" in unit
    assert "Restart=on-failure" in unit
    assert "KillMode=mixed" in unit
    assert "-m backlog.daemon" in unit
    assert "Wants=reserved.socket" in unit and "Requires=reserved.service" not in unit


def test_system_unit_shares_the_queue_with_submitters():
    unit = open(SYSTEM_UNIT).read()
    assert "User=backlog" in unit and "Group=gpu-users" in unit
    assert "UMask=0077" in unit
    assert "StateDirectory=backlog" in unit and "StateDirectoryMode=0700" in unit
    assert "RuntimeDirectory=backlog" in unit and "RuntimeDirectoryMode=0750" in unit
    assert "Environment=BACKLOG_HOME=/var/lib/backlog" in unit
    assert "Environment=BACKLOG_SOCKET=/run/backlog/backlogd.sock" in unit
    assert "Environment=RESERVED_SOCKET=/var/run/reserved.sock" in unit
