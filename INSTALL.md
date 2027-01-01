# Installing backlog

One `backlogd` per user. It runs as you, it serves only you, and everything
it runs, runs as you. Install the package into a virtual environment and
start the daemon in a terminal. There are no systemd units or launchd agents
in this release; running `backlogd` as a managed service is deliberately left
until the security story around it is settled.

**Single-user policy.** The daemon reads the caller's uid from the kernel on
every connection and hangs up on anyone who is not the user it runs as. A
type or a task is owned by the uid that created it. The scheduler, startup
sweep and state changes use the daemon's uid, so another user's rows and
legacy rows with no owner stay untouched. Each launch also checks that the
type and all tasks belong to the daemon's uid. A database written by someone
else therefore supplies no runnable work for this daemon. The socket is
`0600`; newly created database and log directories are private and nothing
but the daemon opens them. Keep the database directory private: uid columns
cannot authenticate rows if another account can directly edit the SQLite
file. At startup, `backlogd` rejects state files or directories that are
symlinks, belong to another uid, or grant access to another account. It also
requires the listening socket's directory to be private. The CLI checks the
server's uid before sending a request. `backlogd` refuses to start as root:
its tasks inherit its privileges, and nothing here needs them. A task is
started with its log as standard output and the `reserved` lease as its only
other inherited descriptor: the listening socket, client connections, lock
and database are close-on-exec, so a task cannot answer the CLI, read a
submission in flight, or hold the lock after the daemon exits.

## Prerequisites and source

- Python **3.11 or later**, with `pip` and `venv` support.
- Git. The package depends on two other GitHub repositories and `pip` fetches
  them with it.
- A working `reserved` reachable from your account. Install and verify it
  first, following
  [its INSTALL.md](https://github.com/andrewguy9/Reserved/blob/main/INSTALL.md);
  `reserve-status` must work before anything below will.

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

## Install

```sh
install -d -m 0700 "$HOME/.backlog"
python3 -m venv "$HOME/.local/share/backlog/venv"
"$HOME/.local/share/backlog/venv/bin/python" -m pip install .
export PATH="$HOME/.local/share/backlog/venv/bin:$PATH"
backlog --version
backlogd --version
```

Persist the `PATH` export in your shell startup file.

## Run the daemon

In a terminal of its own:

```sh
backlogd -t
```

`-t` echoes each command line as it starts, which is what you want while
getting acquainted. The daemon listens on `~/.backlog/backlogd.sock` and
keeps its database and logs in that same private directory. It needs `reserved`: if yours is not at the SDK's
default socket, pass `--socket PATH` or set `RESERVED_SOCKET` in that shell.

Tasks inherit the daemon's environment, so start it from a shell whose `PATH`
finds the tools your scripts call by bare name. Types created with `--venv`
get that venv's `bin` prepended regardless.

The daemon lives as long as the terminal does. `Ctrl-C` (or `SIGTERM`) stops
it in order: running tasks get `SIGTERM`, then `SIGKILL` after `--kill-grace`
seconds, and are recorded as failed; pending tasks are untouched and run on
the next start. To keep a queue draining after you close the terminal, run
`backlogd` under `tmux`, `screen` or `nohup`; a login session that ends takes
its processes with it on most systems.

## Verify

In another shell with the same `PATH`:

```sh
backlog type create smoke ram=1 -- sh -c 'echo hello {} from $(id -un)'
backlog task create smoke world
backlog task logs "$(backlog task status smoke | awk '{print $1}')"
backlog submission list
```

`task create` should print one progress line and `1 succeeded, 0 failed`.
The log should read the command line, then `hello world from <you>`.
`reserve-status` shows one entry named `backlogd` (the daemon's sentinel,
zero-size on whichever device `reserved` has) and nothing else from backlog
while idle. The smoke type asks for `ram=1` with no device type so it runs on
a GPU-only host as well as a laptop; real types name `type=cuda` or similar.

On a GPU machine, also confirm the lease reaches the child:

```sh
backlog type create gpucheck type=cuda,ram=256 -- sh -c 'env | grep -i -E "cuda|reserved"'
backlog task create gpucheck x
backlog task logs "$(backlog task status gpucheck | awk '{print $1}')"
```

## Paths and discovery

The CLI never opens the database. It finds the daemon's socket, first match
wins:

1. `--socket PATH` on the command line.
2. `BACKLOG_SOCKET`.
3. `<data dir>/backlogd.sock` (normally `~/.backlog/backlogd.sock`).

The daemon listens on the same path by the same rule (`--listen` instead of
`--socket`, which it uses for `reserved`), and keeps its state in:

1. `--db PATH`, or `BACKLOG_DB`, a database path.
2. `BACKLOG_HOME`, a directory holding `backlog.db`, its lock and `logs/`.
3. `~/.backlog`.

The state lives directly under the home directory, beside `~/.ssh`, and not
under `~/.local/share`, for the reason given next: every directory above it
must be unwritable by other accounts, and the home directory is the one place
distributions keep that way, because `sshd` refuses a group-writable home
too. `~/.local/share` is not kept that way. On Ubuntu and Debian each account
has a private group of its own name and a login umask of 002, so everything
the user creates, `~/.local` and `~/.local/share` included, is `0775`. The
group has one member, but the daemon judges by mode and ownership alone and
would refuse it.

The daemon creates missing state directories with mode `0700` and the database
and lock with mode `0600`. Existing state directories must be owned by the
daemon's uid and have no group or other access; existing database, lock, and
SQLite journal files must be regular files owned by that uid with no group or
other access. Every parent directory and intermediate symlink must be owned by
root or the daemon's uid. Writable parents also fail unless they use the sticky
bit and belong to root or the daemon's uid. Root and processes running under
the daemon's uid are trusted by this policy. The socket directory has the same
directory requirement, even for an explicit `BACKLOG_SOCKET` or `--listen`.
Correct permissions before starting (`chmod 700 <data-dir> <data-dir>/logs`
and `chmod 600` on state files). Use a separate private socket directory if
the database is elsewhere.

**Network home directories.** On shared machines the home directory is often
NFS or another network filesystem, and the defaults above put the database,
the lock and the socket in it. SQLite's locking and `flock` are unreliable
over NFS, some servers refuse to create a socket node at all, and a socket
that does bind is reachable only from the host that bound it, so a second
`backlogd` on another host sharing that home would see a stale socket and
replace it. On such a machine export, in both the daemon's shell and yours:

```sh
export BACKLOG_HOME=/local/disk/$USER/backlog      # any private local directory
export BACKLOG_SOCKET=$BACKLOG_HOME/backlogd.sock
```

and create `BACKLOG_HOME` with `install -d -m 0700` as in the install step.
`backlogd` cannot tell a network filesystem from a local one and does not try;
it only checks the permissions.

A second queue beside the first, for example to test scripts, is a second
daemon with its own `BACKLOG_HOME` and `BACKLOG_SOCKET`, and a shell that
exports the same `BACKLOG_SOCKET` to submit to it; the two never see each
other.

## Restarting, upgrading, and removing

**Restarting `reserved` fails every running task.** `backlogd` notices,
terminates its children, records them as failed with signal 15, and exits 1.
Pending tasks are untouched. Start it again and
`backlog task resubmit --failure <type>` puts the interrupted ones back.
Restarting `backlogd` itself does the same to running tasks, so drain or
accept the resubmit before maintenance.

Upgrade, from the checkout at the revision you want, with the daemon stopped:

```sh
"$HOME/.local/share/backlog/venv/bin/python" -m pip install --upgrade .
```

Upgrading `reserved` means reinstalling it into this venv too (see
"Prerequisites and source"). The database schema is versioned and migrated
forward on open by whichever command opens it first; a daemon or CLI older
than the database refuses to open it, so upgrade the venv once for both
commands rather than mixing versions.

Remove: stop the daemon and delete the venv, `~/.local/share/backlog/venv`.
Keep `~/.backlog` if you plan to reinstall; it is the queue and its history.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `backlogd is not running (no daemon at ...)` | Exactly that, or the CLI is looking at a different socket than the daemon listens on. Compare `BACKLOG_SOCKET` and `--socket` between the daemon's shell and yours. Exit code 3. |
| `cannot connect to backlogd at ...: permission denied`, or `backlogd closed the connection` | The daemon at that socket is another user's. Its socket is `0600`, and it hangs up on any other uid that gets through and says so in its own output. Check which socket you are talking to. |
| `backlogd is uid ..., expected uid ... (at ...)` | The socket belongs to another user's process. The CLI refused to send a request. Check `BACKLOG_SOCKET` and `--socket`. |
| `socket path is ... bytes; this system allows ...` | Unix socket paths are limited to about 100 bytes and the default lives under your home directory. Export a short `BACKLOG_SOCKET` in both the daemon's shell and yours, in a directory only you can access. |
| `... must be a directory ... mode 0700` or `... must be a regular file ... mode 0600` | State or socket permissions are unsafe. Check ownership with `ls -ld`, correct modes on files you own, and use a private socket directory. |
| `... has an untrusted parent <dir>: mode 0775 lets group <g> write it` | A directory above the state is group- or world-writable, typically from Ubuntu's 002 umask. Run the `chmod` the message gives on that directory (harmless for your own directories), or set `BACKLOG_HOME` to a directory whose parents are private. The same directory would make `sshd` refuse your keys. |
| `... has an untrusted parent <dir>: owned by uid ...` | A directory or symlink on the way belongs to neither root nor you. Its owner could replace it. Set `BACKLOG_HOME` to a directory under parents owned by root or you. |
| `another backlogd holds .../backlog.db.lock` | A second daemon on the same database, often one left in another terminal. Stop it. |
| `reserved unavailable` or `reserved restarted`, then exit 1 | `reserved` is down or its socket is elsewhere. Run `reserve-status` with the same `RESERVED_SOCKET` the daemon had, then start `backlogd` again. |
| Tasks fail with exit 126 | `backlog task logs <id>` names which: the working directory is missing, the requirements no longer parse against the current `reserved`, or an owned task references a missing or foreign type. Foreign and legacy tasks remain untouched and invisible. |
| Tasks fail with exit 127 | The command is not on the daemon's `PATH`. Start `backlogd` from a shell that has it, or use `--venv` or an absolute path in the script. |
| Tasks sit pending while hardware is idle | The head of the queue does not fit the declared capacity at all (`reserve-status` versus the type's requirements). Scheduling is strict priority and does not skip the head. |
| `database schema N is newer than this backlog` | The venv is older than the database. Upgrade it. |
