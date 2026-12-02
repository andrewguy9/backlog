# Installing backlog

Install `backlogd` so that it is reachable by every user and service that
needs to coordinate to share the hardware. Its ability to use the machine
well depends on its scope: priority is only scheduled across the tasks one
daemon can see. On a box several people use, that means one machine-wide
daemon and one queue. On a single-user box a per-user daemon sees everything
anyway, and the per-user recipes below are simpler.

| Environment | Runs as | Who may submit | Starts | Installation |
| --- | --- | --- | --- | --- |
| [Linux system service](#linux-system-service) | Dedicated `backlog` account | Members of `gpu-users` | At boot | `/opt/backlog/venv`, state in `/var/lib/backlog` |
| [Linux user service](#linux-user-service) | Your account | You | At login, or at boot with lingering | `~/.local/share/backlog/venv` |
| [macOS user agent](#macos-user-agent) | Your account | You | At graphical login | `~/.local/share/backlog/venv` |

Match the scope of `reserved`: a machine-wide `reserved` with a machine-wide
`backlogd`, or per-user with per-user. Install and verify `reserved` first,
following [its INSTALL.md](https://github.com/andrewguy9/Reserved/blob/main/INSTALL.md);
`reserve-status` must work before anything below will.

**Trust model of the shared queue.** The CLI writes straight to a shared
sqlite file, so every member of `gpu-users` can see, cancel, clear and
resubmit everyone's tasks, and every task runs as the `backlog` account. This
is the same model as the `gpu-users` group for `reserved` or the `docker`
group: membership is the trust boundary. Task working directories and
`--venv` directories must be readable by `backlog`, and the files a task
writes belong to `backlog` (group `gpu-users`). `backlogd` runs without
privileges and must stay that way: it executes whatever is in the queue, so
any power it held, root or a setuid capability, would belong to every
submitter. That is why there is no run-as-the-submitter mode. Per-user
execution identity would need a separate unprivileged worker per user, not a
privileged daemon.

## Prerequisites and source

- Python **3.11 or later**, with `pip` and `venv` support.
- Git. The package depends on two other GitHub repositories and `pip` fetches
  them with it.
- A working `reserved` reachable from the account `backlogd` will run as.
- Linux: systemd and, for a user service, a working `systemctl --user` session.
- macOS: a graphical login session and `launchctl`.

```sh
python3 --version
git clone https://github.com/andrewguy9/backlog.git
cd backlog
```

All commands below run from the checkout root. Use a reviewed revision and
record `git rev-parse HEAD` for upgrades or rollback.

`pip install .` pulls `docopt-ng` from PyPI and `reserved` and `parsemonad`
from their GitHub repositories at their current `main`. The SDK inside the
venv must speak the same protocol as the `reserved` you run. If that daemon
was installed from a specific checkout, install the same checkout into the
backlog venv afterwards so the two cannot drift:

```sh
<venv>/bin/python -m pip install --no-deps --force-reinstall /path/to/Reserved
```

## Linux system service

This recipe requires sudo. It creates a service account; the daemon itself
runs without privileges. It assumes the machine-wide `reserved` from its own
INSTALL.md, which provides the `gpu-users` group and
`/var/run/reserved.sock`.

### 1. Install the package

```sh
sudo install -d -m 0755 /opt/backlog
sudo "$(command -v python3)" -m venv /opt/backlog/venv
sudo /opt/backlog/venv/bin/python -m pip install .
sudo chmod -R a+rX /opt/backlog/venv

getent group gpu-users >/dev/null || sudo groupadd gpu-users
id backlog >/dev/null 2>&1 || sudo useradd --system --home-dir /var/lib/backlog --no-create-home --gid gpu-users backlog
sudo -u backlog /opt/backlog/venv/bin/python -I -c 'import backlog, reserved'
```

Use a machine-wide Python the service account can execute; a Python inside a
private home directory may not be. The `backlog` account's primary group is
`gpu-users` so that what it creates is shared with submitters, and so that it
may connect to the `reserved` socket.

### 2. Install and enable the unit

```sh
sudo install -m 0644 deploy/systemd/system/backlogd.service /etc/systemd/system/backlogd.service
sudo systemctl daemon-reload
sudo systemctl enable --now backlogd.service
sudo systemctl status backlogd.service --no-pager
```

systemd creates `/var/lib/backlog` as `backlog:gpu-users` mode `2770`
(`StateDirectory`). The database, its lock, and `logs/` live there. The unit
sets `BACKLOG_HOME` and `RESERVED_SOCKET` explicitly and runs the daemon with
`UMask=0007`, so logs are `0660` and readable by every submitter.

Tasks inherit the daemon's environment, which under systemd is minimal. If
your scripts call tools by bare name (`ffmpeg`, `python`), uncomment and edit
the `Environment=PATH=...` line and `daemon-reload` and restart. Types
created with `--venv` get that venv's `bin` prepended regardless.

### 3. Configure submitters and verify

Every submitter must be in `gpu-users` (log out and in after `usermod`) and
have the CLI on their path. No socket or database variables are needed: the
CLI uses `/var/lib/backlog` whenever that directory exists.

```sh
sudo usermod -aG gpu-users "$(id -un)"
# new login shell
id -nG | tr ' ' '\n' | grep -x gpu-users
export PATH="/opt/backlog/venv/bin:$PATH"
backlog --version

backlog type create smoke type=cpu,ram=1 -- sh -c 'echo hello {} from $(id -un)'
backlog task create smoke world
backlog task logs "$(backlog task status smoke | awk '{print $1}')"
backlog submission list
sudo journalctl -u backlogd.service -n 20 --no-pager
```

`task create` should print one progress line and `1 succeeded, 0 failed`.
The log should read the command line, then `hello world from backlog`. The
submission list shows your user name in the third column; on a shared queue
that is how you tell whose work is whose. `reserve-status` shows one entry
named `backlogd` (the daemon's sentinel) and nothing else from backlog while
idle.

On a GPU machine, also confirm the lease reaches the child:

```sh
backlog type create gpucheck type=cuda,ram=256 -- sh -c 'env | grep -i -E "cuda|reserved"'
backlog task create gpucheck x
backlog task logs "$(backlog task status gpucheck | awk '{print $1}')"
```

Add the `PATH` export to your shell startup file. A user who wants a private
queue beside the shared one, for example to test scripts, sets
`BACKLOG_HOME=~/.local/share/backlog` and runs their own `backlogd` with the
same variable; the two never see each other.

## Linux user service

This recipe needs no sudo. Run it in a login session where `XDG_RUNTIME_DIR`
is set and `systemctl --user` can connect to the user manager.

### 1. Install the package

```sh
python3 -m venv "$HOME/.local/share/backlog/venv"
"$HOME/.local/share/backlog/venv/bin/python" -m pip install .
export PATH="$HOME/.local/share/backlog/venv/bin:$PATH"
backlog --version
```

Persist the `PATH` export in your shell startup file.

### 2. Install the unit

```sh
mkdir -p "$HOME/.config/systemd/user"
cp deploy/systemd/user/backlogd.service "$HOME/.config/systemd/user/"
```

Then point it at your `reserved`, by editing the copied unit:

- **Per-user reserved** (the `reserved.socket` user unit is enabled): nothing
  to change. `Wants=reserved.socket` starts the socket with `backlogd`, and the
  SDK finds `$XDG_RUNTIME_DIR/reserved.sock` on its own.
- **Machine-wide reserved** (`/var/run/reserved.sock`): uncomment
  `Environment=RESERVED_SOCKET=/var/run/reserved.sock` and delete the two
  `reserved.socket` lines. Your account must be in `gpu-users`.

If the machine also has a system `backlogd` and you want a private queue
anyway, add `Environment=BACKLOG_HOME=%h/.local/share/backlog` and export the
same in your shell; otherwise the CLI will use the shared one.

As above, uncomment `Environment=PATH=...` if your scripts need tools by bare
name.

### 3. Enable, start, verify

```sh
systemctl --user daemon-reload
systemctl --user enable --now backlogd.service
systemctl --user status backlogd.service --no-pager

backlog type create smoke type=cpu,ram=1 -- sh -c 'echo hello {}'
backlog task create smoke world
backlog task logs "$(backlog task status smoke | awk '{print $1}')"
journalctl --user -u backlogd.service -n 20 --no-pager
```

Expect one progress line, `1 succeeded, 0 failed`, and a log of the command
line followed by `hello world`. If `task create` sits there printing nothing,
the daemon is not running or is looking at a different database; check
`status` and `journalctl`.

### 4. Choose lifetime

By default the user manager follows your login session: `backlogd` stops when
you log out and running tasks are terminated with it. To keep it, and the
queue draining, across logouts and reboots, enable lingering:

```sh
loginctl enable-linger "$(id -un)"
loginctl show-user "$(id -un)" -p Linger
```

A per-user `reserved` needs lingering for the same reason; one call covers both.

## macOS user agent

The agent runs while you are logged into the graphical session and starts on
later graphical logins. launchd signals only `backlogd`; the daemon's own
shutdown is what terminates its children, which is why the rendered plist
gives it 30 seconds.

### 1. Install the package

```sh
python3 -m venv "$HOME/.local/share/backlog/venv"
"$HOME/.local/share/backlog/venv/bin/python" -m pip install .
export PATH="$HOME/.local/share/backlog/venv/bin:$PATH"
backlog --version
```

### 2. Render and load the agent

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

### 3. Verify

```sh
launchctl print "gui/$(id -u)/com.backlog.backlogd" | head -20
backlog type create smoke type=cpu,ram=1 -- sh -c 'echo hello {}'
backlog task create smoke world
tail -n 20 "$HOME/Library/Logs/backlogd.log"
```

Expect the same output as the Linux verification. Repeat a `task create`
after a logout and login to confirm automatic start.

## Paths and discovery

The CLI and the daemon must agree on one database. Both resolve it the same
way, first match wins:

1. `--db PATH` on the command line.
2. `BACKLOG_DB`, a database path, or `BACKLOG_HOME`, a directory holding
   `backlog.db` and `logs/`.
3. `/var/lib/backlog` (`/usr/local/var/backlog` on macOS), if that directory
   exists: the machine-wide queue.
4. `$XDG_DATA_HOME/backlog`, normally `~/.local/share/backlog`: a per-user queue.

A private install is created `0700` with a `0600` database. Inside a shared,
group-writable directory, whichever account first creates the database or the
logs directory makes them group-writable too, so no submitter can lock the
others out by running first.

## Restarting, upgrading, and removing

**Restarting `reserved` fails every running task.** `backlogd` notices,
terminates its children, records them as failed with signal 15, exits 1, and
is restarted by the service manager. Pending tasks are untouched. Afterwards
`backlog task resubmit --failure <type>` puts the interrupted ones back.
Restarting `backlogd` itself does the same to running tasks, so drain or
accept the resubmit before maintenance.

Restart:

```sh
# Linux system service
sudo systemctl restart backlogd.service
# Linux user service
systemctl --user restart backlogd.service
# macOS
launchctl kickstart -k "gui/$(id -u)/com.backlog.backlogd"
```

Upgrade, from the checkout at the revision you want:

```sh
# Linux system service
sudo systemctl stop backlogd.service
sudo /opt/backlog/venv/bin/python -m pip install --upgrade .
sudo chmod -R a+rX /opt/backlog/venv
sudo systemctl start backlogd.service

# Linux user service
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
into this venv too (see "Prerequisites and source"). The database schema is
versioned and migrated forward on open by whichever command opens it first; a
daemon or CLI older than the database refuses to open it, so upgrade the venv
once for both commands rather than mixing versions.

Remove:

```sh
# Linux system service
sudo systemctl disable --now backlogd.service
sudo rm /etc/systemd/system/backlogd.service
sudo systemctl daemon-reload

# Linux user service
systemctl --user disable --now backlogd.service
rm "$HOME/.config/systemd/user/backlogd.service"
systemctl --user daemon-reload

# macOS
launchctl bootout "gui/$(id -u)/com.backlog.backlogd"
rm "$HOME/Library/LaunchAgents/com.backlog.backlogd.plist"
```

Then delete the venv (`/opt/backlog/venv` or `~/.local/share/backlog/venv`).
Keep the data directory (`/var/lib/backlog` or `~/.local/share/backlog`) if
you plan to reinstall; it is the queue and its history. Service removal does
not delete the `backlog` account.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `task create` prints nothing and never returns | `backlogd` is not running, or runs against another database. Check the service status; compare `BACKLOG_HOME`, `BACKLOG_DB` and `--db` between the service and your shell. Ctrl-C detaches; the task stays queued. |
| `cannot open /var/lib/backlog/backlog.db: Permission denied` | You are not in `gpu-users`, or have not logged in again since being added. `id -nG`. |
| `another backlogd holds .../backlog.db.lock` | A second daemon on the same database, often a foreground one left from testing. Stop it. |
| `reserved unavailable` or `reserved restarted` in the service log, repeating | `reserved` is down or its socket is elsewhere. Run `reserve-status` as the daemon's account with the unit's `RESERVED_SOCKET`. The unit retries every 5 s until it is back. |
| Every task fails with exit 126 at once | The type's working directory does not exist or is not readable by the daemon's account, or its requirements no longer parse against the current `reserved`. `backlog task logs <id>` names which. |
| Tasks fail with exit 127 | The command is not on the daemon's `PATH`. Set `Environment=PATH=` (systemd) or `--env PATH=` (launchd), or use `--venv` or an absolute path in the script. |
| Tasks write files you cannot edit | On the shared install they belong to `backlog:gpu-users`, mode `0660`. Use a setgid project directory, or `chmod g+w`. |
| Tasks sit pending while hardware is idle | The head of the queue does not fit the declared capacity at all (`reserve-status` versus the type's requirements). Scheduling is strict priority and does not skip the head. |
| `203/EXEC` or the agent exits repeatedly | The venv's interpreter moved or its base Python was removed. Recreate the venv at the same path and reinstall. |
| `database schema N is newer than this backlog` | The venv is older than the database. Upgrade it. |
