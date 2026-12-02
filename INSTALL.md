# Installing backlog

`backlogd` runs your commands, in your working directories, with your
environment, so it is a **per-user** daemon. Install one per account that
submits work. It can talk to either a per-user `reserved` or the machine-wide
one; the only difference is which socket it is pointed at.

| Environment | Runs as | Starts | Installation |
| --- | --- | --- | --- |
| [Linux user service](#linux-user-service) | Your account | At login, or at boot with lingering | `~/.local/share/backlog/venv` |
| [macOS user agent](#macos-user-agent) | Your account | At graphical login | `~/.local/share/backlog/venv` |

Install and verify `reserved` first, following
[its INSTALL.md](https://github.com/andrewguy9/Reserved/blob/main/INSTALL.md).
`reserve-status` must work in your shell before anything below will.

## Prerequisites and source

- Python **3.11 or later**, with `pip` and `venv` support.
- Git. The package depends on two other GitHub repositories and `pip` fetches
  them with it.
- A working `reserved` reachable from your account.
- Linux: systemd and a working `systemctl --user` session.
- macOS: a graphical login session and `launchctl`.

```sh
python3 --version
git clone https://github.com/andrewguy9/backlog.git
cd backlog
```

All commands below run from the checkout root. Use a reviewed revision and
record `git rev-parse HEAD` for upgrades or rollback.

## Install the package

The same for both platforms. `pip install .` pulls `docopt-ng` from PyPI and
`reserved` and `parsemonad` from their GitHub repositories at their current
`main`.

```sh
python3 -m venv "$HOME/.local/share/backlog/venv"
"$HOME/.local/share/backlog/venv/bin/python" -m pip install .
```

The SDK inside this venv must speak the same protocol as the `reserved` you
are running. If that daemon was installed from a specific checkout, install the
same checkout here afterwards so the two cannot drift:

```sh
"$HOME/.local/share/backlog/venv/bin/python" -m pip install --no-deps --force-reinstall /path/to/Reserved
```

Put the CLI on your path and check it:

```sh
export PATH="$HOME/.local/share/backlog/venv/bin:$PATH"
backlog --version
backlogd --version
```

Persist the `PATH` export in your shell startup file (`~/.bashrc`, `~/.zshrc`).

The daemon and the CLI share `~/.local/share/backlog/` (the sqlite database,
its lock, and one log file per task run). `BACKLOG_HOME` moves that directory;
`BACKLOG_DB` or `--db` on either command moves just the database. Set them for
the service and the shell alike, or leave all of them unset.

## Linux user service

Run this in a login session where `XDG_RUNTIME_DIR` is set and
`systemctl --user` can connect to the user manager.

### 1. Install the unit

```sh
mkdir -p "$HOME/.config/systemd/user"
cp deploy/systemd/user/backlogd.service "$HOME/.config/systemd/user/"
```

Then choose which `reserved` it uses, by editing the copied unit:

- **Per-user reserved** (the `reserved.socket` user unit is enabled): nothing
  to change. `Wants=reserved.socket` starts the socket with `backlogd`, and the
  SDK finds `$XDG_RUNTIME_DIR/reserved.sock` on its own.
- **Machine-wide reserved** (`/var/run/reserved.sock`): uncomment
  `Environment=RESERVED_SOCKET=/var/run/reserved.sock` and delete the two
  `reserved.socket` lines. Your account must be in the `gpu-users` group.

Tasks inherit the daemon's environment, which under systemd is minimal. If
your scripts call tools by bare name (`ffmpeg`, `python`), uncomment and edit
the `Environment=PATH=...` line. Types created with `--venv` get that venv's
`bin` prepended regardless.

### 2. Enable and start

```sh
systemctl --user daemon-reload
systemctl --user enable --now backlogd.service
systemctl --user status backlogd.service --no-pager
```

### 3. Verify

```sh
backlog type create smoke type=cpu,ram=1 -- sh -c 'echo hello {}'
backlog task create smoke world
backlog task logs "$(backlog task status smoke | awk '{print $1}')"
journalctl --user -u backlogd.service -n 20 --no-pager
```

`task create` should print one progress line and `1 succeeded, 0 failed`,
the log should read `sh -c 'echo hello {}' world` then `hello world`, and
`reserve-status` should show one entry named `backlogd` (the daemon's
sentinel reservation) and nothing else from backlog while idle. If
`task create` sits there printing nothing, the daemon is not running or is
looking at a different database; check `status` and `journalctl` above.

On a GPU machine, also confirm the lease reaches the child:

```sh
backlog type create gpucheck type=cuda,ram=256 -- sh -c 'env | grep -i -E "cuda|reserved"'
backlog task create gpucheck x
backlog task logs "$(backlog task status gpucheck | awk '{print $1}')"
```

### 4. Choose lifetime

By default the user manager follows your login session: `backlogd` stops when
you log out and running tasks are terminated with it. To keep it, and the
queue draining, across logouts and reboots, enable lingering:

```sh
loginctl enable-linger "$(id -un)"
loginctl show-user "$(id -un)" -p Linger
```

If `reserved` is a per-user service, it needs lingering for the same reason;
one call covers both.

## macOS user agent

The agent runs while you are logged into the graphical session and starts on
later graphical logins. launchd signals only `backlogd`; the daemon's own
shutdown is what terminates its children, which is why the rendered plist
gives it 30 seconds.

### 1. Render and load the agent

```sh
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
"$HOME/.local/share/backlog/venv/bin/python" deploy/launchd/render_agent.py \
  --venv "$HOME/.local/share/backlog/venv" \
  > "$HOME/Library/LaunchAgents/com.backlog.backlogd.plist"
plutil -lint "$HOME/Library/LaunchAgents/com.backlog.backlogd.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.backlog.backlogd.plist"
```

The renderer writes absolute paths and escapes them as XML. Two options cover
the usual adjustments:

- `--socket PATH` when `reserved` is not at the per-user macOS default
  (`/tmp/reserved-<uid>.sock`). It is written as `RESERVED_SOCKET`.
- `--env KEY=VALUE`, repeatable, for anything tasks need from the environment.
  launchd gives agents a minimal `PATH`, so
  `--env PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin` is the common one.

If the agent is already loaded, use the restart or upgrade steps below rather
than bootstrapping twice.

### 2. Verify

```sh
launchctl print "gui/$(id -u)/com.backlog.backlogd" | head -20
backlog type create smoke type=cpu,ram=1 -- sh -c 'echo hello {}'
backlog task create smoke world
tail -n 20 "$HOME/Library/Logs/backlogd.log"
```

Expect the same output as the Linux verification above. Repeat a
`task create` after a logout and login to confirm automatic start.

## Restarting, upgrading, and removing

**Restarting `reserved` fails every running task.** `backlogd` notices,
terminates its children, records them as failed with signal 15, exits 1, and
is restarted by the service manager. Pending tasks are untouched. Afterwards
`backlog task resubmit --failure <type>` puts the interrupted ones back.
Restarting `backlogd` itself does the same to running tasks, so drain or
accept the resubmit before maintenance.

Restart:

```sh
# Linux
systemctl --user restart backlogd.service
# macOS
launchctl kickstart -k "gui/$(id -u)/com.backlog.backlogd"
```

Upgrade, from the checkout at the revision you want:

```sh
# Linux
systemctl --user stop backlogd.service
"$HOME/.local/share/backlog/venv/bin/python" -m pip install --upgrade .
systemctl --user start backlogd.service

# macOS
launchctl bootout "gui/$(id -u)/com.backlog.backlogd"
"$HOME/.local/share/backlog/venv/bin/python" -m pip install --upgrade .
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.backlog.backlogd.plist"
```

If the unit or renderer changed, copy or render it again first; on Linux run
`daemon-reload` before starting. Upgrading `reserved` means reinstalling it
into this venv too (see "Install the package"). The database schema is
versioned; a daemon or CLI that is older than the database refuses to open
it, so upgrade the venv once for both commands rather than mixing versions.

Remove:

```sh
# Linux
systemctl --user disable --now backlogd.service
rm "$HOME/.config/systemd/user/backlogd.service"
systemctl --user daemon-reload

# macOS
launchctl bootout "gui/$(id -u)/com.backlog.backlogd"
rm "$HOME/Library/LaunchAgents/com.backlog.backlogd.plist"
```

Then delete `~/.local/share/backlog/venv`. Keep `~/.local/share/backlog/backlog.db`
and `logs/` if you plan to reinstall; they are the queue and its history.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `task create` prints nothing and never returns | `backlogd` is not running, or runs against another database. `systemctl --user status backlogd` / `launchctl print`; compare `BACKLOG_HOME` and `--db` between the service and your shell. Ctrl-C detaches; the task stays queued. |
| `another backlogd holds .../backlog.db.lock` | A second daemon on the same database, often a foreground one left from testing. Stop it. |
| `reserved unavailable` or `reserved restarted` in the service log, repeating | `reserved` is down or its socket is elsewhere. Run `reserve-status` with the same `RESERVED_SOCKET` the unit has. The unit keeps retrying every 5 s until it is back. |
| Every task fails with exit 126 at once | The type's working directory no longer exists or its requirements no longer parse against the current `reserved`. `backlog task logs <id>` names which. |
| Tasks fail with exit 127 | The command is not on the daemon's `PATH`. Set `Environment=PATH=` (systemd) or `--env PATH=` (launchd), or use `--venv` or an absolute path in the script. |
| Tasks sit pending while hardware is idle | The head of the queue does not fit the declared capacity at all (`reserve-status` versus the type's requirements). Scheduling is strict priority and does not skip the head. |
| `203/EXEC` or the agent exits repeatedly | The venv's interpreter moved or its base Python was removed. Recreate the venv at the same path and reinstall. |
| `database schema N is newer than this backlog` | The venv is older than the database. Upgrade it. |
