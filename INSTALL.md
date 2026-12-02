# Installing backlog

The current **single-user policy** uses a separate `backlogd` for each user
who submits jobs. Each daemon accepts only its own UID over the Unix socket,
and only launches jobs whose submission UID matches its own. Other admission
and execution policies may be added later; none are implemented yet. Hardware
can still be shared through a machine-wide `reserved` service. Backlog
priority applies within each user's
queue; it does not schedule priority across separate users' queues.

| Environment | Runs as | Who may submit | Starts | Installation |
| --- | --- | --- | --- | --- |
| [Linux system service](#linux-system-service-service-account-only) | Dedicated `backlog` account | `backlog` only | At boot | `/opt/backlog/venv`, state in `/var/lib/backlog` |
| [Linux user service](#linux-user-service) | Your account | You | At login, or at boot with lingering | `~/.local/share/backlog/venv` |
| [macOS user agent](#macos-user-agent) | Your account | You | At graphical login | `~/.local/share/backlog/venv` |

Per-user backlogd may connect to per-user or machine-wide `reserved`. Install
and verify `reserved` first, following
[its INSTALL.md](https://github.com/andrewguy9/Reserved/blob/main/INSTALL.md);
`reserve-status` must work before anything below will.

**Single-user policy.** The daemon checks the kernel's peer UID before reading
a request. Jobs run with the daemon's identity only when their recorded
submission UID matches. These are separate admission and launch decisions.
The database and logs should remain private to the account running backlogd;
database ownership is not an authentication method.
Do not run backlogd as root: its jobs inherit the daemon's privileges.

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

## Linux system service (service account only)

The system unit runs as a dedicated `backlog` account. Only that account can
submit jobs; membership in `gpu-users` grants access to the shared `reserved`
socket, not to backlogd. This is useful for workloads owned by that service
account. For Andrew and Jenny to run jobs under their own accounts, each must
run a per-user backlogd as described below. A shared `reserved` can still
coordinate their hardware reservations.

The system unit remains at `deploy/systemd/system/backlogd.service` for
service-owned workloads. If you previously submitted to its socket as another
user, those connections will now be refused. Start a per-user service and set
`BACKLOG_SOCKET` explicitly if the system socket directory also exists.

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

If the machine also has a system `backlogd`, add
`Environment=BACKLOG_HOME=%h/.local/share/backlog` and
`Environment=BACKLOG_SOCKET=%t/backlogd.sock` to the unit and export the same
`BACKLOG_SOCKET` in your shell; otherwise the CLI selects the service-account
socket first and is denied.

Uncomment `Environment=PATH=...` if your scripts need tools by bare name.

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

The CLI never opens the database. It finds the daemon's socket, first match
wins:

1. `--socket PATH` on the command line.
2. `BACKLOG_SOCKET`.
3. `/run/backlog/backlogd.sock` (`/usr/local/var/run/backlogd.sock` on macOS),
   if its directory exists: a service-account daemon, accessible only to its UID.
4. `$XDG_RUNTIME_DIR/backlogd.sock`, else `/tmp/backlogd-<uid>.sock`: a
   per-user daemon.

The daemon listens on the same path by the same rule (`--listen` instead of
`--socket`, which it uses for `reserved`), and keeps its state in:

1. `--db PATH`, or `BACKLOG_DB`, a database path.
2. `BACKLOG_HOME`, a directory holding `backlog.db`, its lock and `logs/`.
3. `/var/lib/backlog` (`/usr/local/var/backlog` on macOS), if that directory
   exists.
4. `$XDG_DATA_HOME/backlog`, normally `~/.local/share/backlog`.

The data directory and database are created `0700` and `0600`; only the
daemon reads them. The socket is `0600` and the daemon also verifies peer UID.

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
| `backlogd is not running (no daemon at ...)` | Exactly that, or the CLI is looking at a different socket than the daemon listens on. Check the service status; compare `BACKLOG_SOCKET` and `--socket` between the service and your shell. Exit code 3. |
| `cannot connect to backlogd at /run/backlog/backlogd.sock: permission denied` | That socket belongs to the dedicated service account. Use your per-user daemon and set `BACKLOG_SOCKET`. |
| `another backlogd holds .../backlog.db.lock` | A second daemon on the same database, often a foreground one left from testing. Stop it. |
| `reserved unavailable` or `reserved restarted` in the service log, repeating | `reserved` is down or its socket is elsewhere. Run `reserve-status` as the daemon's account with the unit's `RESERVED_SOCKET`. The unit retries every 5 s until it is back. |
| Every task fails with exit 126 at once | Check `backlog task logs <id>`: the working directory may be missing, requirements invalid, or the submission UID may not match the daemon's UID (including legacy unknown UIDs). |
| Tasks fail with exit 127 | The command is not on the daemon's `PATH`. Set `Environment=PATH=` (systemd) or `--env PATH=` (launchd), or use `--venv` or an absolute path in the script. |
| Tasks write files you cannot edit | Jobs run as the account that owns the daemon. Check which daemon and `BACKLOG_SOCKET` you are using. |
| Tasks sit pending while hardware is idle | The head of the queue does not fit the declared capacity at all (`reserve-status` versus the type's requirements). Scheduling is strict priority and does not skip the head. |
| `203/EXEC` or the agent exits repeatedly | The venv's interpreter moved or its base Python was removed. Recreate the venv at the same path and reinstall. |
| `database schema N is newer than this backlog` | The venv is older than the database. Upgrade it. |
