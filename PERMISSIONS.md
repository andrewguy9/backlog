# Permission models for a shared backlog

Input to a security review. The question is how `backlogd` should run tasks
on a machine several people share, and this frames it as a choice between
permission models: who the principals are, what each may do, where privilege
sits, and what a compromise of each component buys an attacker. Section 2 is
what `main` does today; sections 3 to 5 are the candidates; section 6
compares them; section 7 lists what we would like the reviewer to answer.

Vocabulary: a **submitter** is an account allowed to queue work; the
**service account** is `backlog`, which the daemon runs as; a **task** is a
process the daemon starts from a queued command line; the **queue** is the
sqlite database and the log files; **reserved** is the machine-wide hardware
ledger that grants the daemon's reservations.

## 1. Assets and principals

What backlog controls, in decreasing order of what it would cost to lose:

1. **Code execution with some identity on this host.** Every task is an
   arbitrary command line from the queue, run with whatever identity the model
   below assigns. This is the asset every model is really about.
2. **Hardware.** Tasks hold `reserved` leases. Whoever can queue work can
   occupy GPUs; whoever can set priority can occupy them first.
3. **The queue.** Who submitted what, when, with what result. Needed for
   accounting; also a record of what every user is doing.
4. **Task output.** Logs the daemon captures, and files tasks write into
   their working directories.

Principals:

| Principal | Identity | How it is authenticated |
| --- | --- | --- |
| Submitter | A login account in the `gpu-users` group | The kernel: `SO_PEERCRED` (Linux) or `LOCAL_PEERCRED` (macOS) on the Unix socket the CLI connects to |
| Non-member | Any other account | Cannot open the socket (`0660 backlog:gpu-users`) |
| Service account | `backlog`, system account, primary group `gpu-users` | systemd runs the daemon as it |
| Administrator | root, via systemd | Installs the unit, owns `/var/lib/backlog` and `/run/backlog` |
| reserved | Its own daemon and socket, group `gpu-users` | Out of scope; we are one of its clients |
| Task | A process the daemon started | Inherits whatever the model gives it |

Non-goals, stated so the review does not spend time on them: backlog does
not sandbox tasks, meter them, or inspect what they do. A task is the
submitter's program running on the submitter's behalf; what it may touch is
decided by the identity it runs as and the ordinary filesystem permissions.

## 2. Today: dedicated account, group as trust boundary

This is `main` as installed by the "Linux system service" recipe.

**Authentication.** The CLI never opens the database. It connects to
`/run/backlog/backlogd.sock`, mode `0660`, owned `backlog:gpu-users`. The
daemon reads the caller's uid from the kernel on each accepted connection and
records it, with the resolved name, on every submission. No message carries a
uid; the server method that creates a submission does not accept one. Being
in `gpu-users` is both the authentication (you can open the socket) and the
whole authorization (you may do everything).

**Storage.** `/var/lib/backlog` is `0700 backlog`, the database `0600`, logs
written with `UMask=0077`. Only the daemon reads or writes them. The CLI
reads logs by asking the daemon.

**Execution.** Every task runs as `backlog`, with the daemon's environment,
in the working directory the submitter named, with the `reserved` lease the
daemon obtained as a `gpu-users` member.

**Authorization matrix.** Rows are operations, columns are principals; a
cell says what the principal may do.

| Operation | Submitter | Non-member | Service account | root |
| --- | --- | --- | --- | --- |
| Create or replace a type, including its priority and script | Any type | No | n/a | Yes |
| Submit tasks of any type | Yes | No | n/a | Yes |
| See every submission and task, with submitter names | Yes | No | n/a | Yes |
| Read any task's log | Yes | No | Writes them | Yes |
| Cancel, clear, resubmit any task | Yes | No | n/a | Yes |
| Run code as `backlog` | Yes, by submitting | No | Is `backlog` | Yes |
| Run code as another submitter | No | No | No | Yes |
| Read or alter the database directly | No | No | Yes | Yes |

**What a malicious submitter can do today.** Run arbitrary code as
`backlog`, which is a member of `gpu-users` and can therefore make its own
`reserved` reservations and read any file that group can read. Read every
other submitter's logs. Cancel or clear everyone's work. Create a type at the
highest priority and starve everyone. Fill the queue. Submit a task whose
working directory is another submitter's project, if `backlog` can read it.
What they cannot do: become another user, become root, or touch the database
except through the daemon's methods.

**Known defects in this model, independent of the identity decision.**

- *Output ownership.* Files a task writes are owned by `backlog` and, with
  `UMask=0077`, mode `0600`. The submitter cannot read their own results
  unless the project directory is setgid and the umask is relaxed. The unit's
  umask is set for the daemon's own files; tasks need their own.
- *Shared environment.* Every task sees the daemon's environment. Anything
  an administrator puts there (a token, a path) is visible to every
  submitter's tasks.
- *No per-caller authorization.* The uid is recorded but not consulted.
  "Your own tasks only" and an administrator group are a few lines in
  `store.LocalStore` once we decide the rules; they are listed in
  BACKLOG.md.
- *Priority is unguarded.* Any submitter may create a type with any priority.
  Priority is the one scheduling lever that takes hardware from others.

Everything in this section stays true under the per-user models below
except where they say otherwise.

## 3. Model A: dedicated account, with authorization

Keep execution as `backlog`; add the missing rules.

- Per-caller authorization in the daemon: cancel, clear and resubmit only
  submissions whose recorded uid matches the caller; an administrator group
  (`backlog-admins`) may touch anything.
- Type ownership: a type records its creator; only the creator or an
  administrator may replace or delete it. Priority above zero requires the
  administrator group, or a per-user cap.
- Task umask and environment set explicitly per task rather than inherited.
- Optional: `submission list` and `task status` default to your own, with
  `--all` for everyone's.

**Where privilege sits.** Nowhere. No component holds more than its own
account.

**Residual risk.** The identity boundary between submitters does not exist
at execution time. Any submitter can run code as `backlog`, so anything
`backlog` can read, every submitter can read; anything one task writes,
another submitter's task can alter. Authorization in the daemon cannot change
that, because the daemon is not in the path once a task is running. Secrets
in a submitter's working directory are readable by every other submitter's
tasks if they are readable by `backlog` at all.

**Blast radius.** Compromise of the daemon buys `backlog`, which is what
every submitter already has. Compromise of a task buys the same. There is no
escalation path above `backlog` inside backlog; the review should check
whether `backlog`'s group membership gives it anything beyond `reserved`.

**Operational cost.** None beyond today. This is HTCondor's slot-user
configuration and the CI-runner model.

## 4. Model B: traditional Unix, a privileged launcher

Tasks run as the submitter. Something with the right to change uid does
`initgroups`, `setgid`, `setuid` to the authenticated submitter and `exec`s.
This is cron, at, PBS, Grid Engine and `slurmd`.

Two shapes:

- **B1, the daemon is root.** `backlogd` runs as root and performs the switch
  in the forked child. Smallest change; largest root surface, since the
  scheduler, the socket parser, sqlite and the reserved client all run as
  root.
- **B2, privilege separation.** `backlogd` stays unprivileged. A separate
  launcher runs as root with one job: given `(uid, argv, cwd, env, fds)`,
  verify, switch, exec, report the pid and later the exit status. The
  scheduler talks to it over a private socket or pipe. This is OpenSSH's
  monitor and Slurm's `slurmd`/`slurmstepd`.

**What the launcher must enforce, in either shape.** These are the review's
main checklist for B.

1. The uid it switches to is one the daemon recorded from the kernel for
   that submission. In B2 the launcher cannot verify this itself; it trusts
   the scheduler, so it must also bound what the scheduler can ask for:
2. Refuse uids below the distribution's `UID_MIN`, refuse root, refuse
   service accounts, refuse any uid not in `gpu-users`. An allow or deny
   file in the cron tradition (`backlog.allow`, `backlog.deny`).
3. Supplementary groups from `getgrouplist`, not inherited from the launcher.
4. Environment built from passwd (`HOME`, `USER`, `LOGNAME`, `SHELL`) and a
   fixed `PATH`; nothing from the launcher's own environment.
5. `umask` set explicitly before exec; the launcher's own umask is not the
   user's.
6. Working directory entered after the switch, so an unreadable directory
   fails as the user and never grants a root-opened handle.
7. `PR_SET_NO_NEW_PRIVS` on the child so a setuid binary in the task cannot
   regain privilege; `PR_SET_PDEATHSIG` as today.
8. The lease fd and the log fd are the only inherited descriptors.
9. Every switch is logged with the uid, the submission, and the argv, to a
   place the submitter cannot alter.

**Authorization matrix, changes from section 2.**

| Operation | Submitter | Service account | Launcher |
| --- | --- | --- | --- |
| Run code as `backlog` | No | Is `backlog` | n/a |
| Run code as themselves | Yes, by submitting | No | Performs it |
| Run code as another submitter | No, if the launcher enforces the recorded uid | Only by compromising the scheduler, then bounded by rule 2 | Yes, it is root |
| Read another submitter's output files | Only as filesystem permissions allow | As `backlog` | Yes |

**Blast radius.** B1: any bug in `backlogd` is root. B2: a bug in the
scheduler lets an attacker ask the launcher to run code as any submitter in
`gpu-users`, but not as root or as system accounts if rules 1 and 2 hold; a
bug in the launcher's own parsing is root. The launcher is small enough to
read in one sitting and should be reviewed like a setuid helper, because that
is what it is. Historical note: cron, at, Torque's `pbs_iff`, and Grid
Engine's remote-uid handling all had root escalations in exactly this
component.

**Operational cost.** None for submitters. Tasks run whether or not the user
has logged in since boot. The administrator owns one more privileged service.
Works as a root LaunchDaemon on macOS; `setuid` is available there.

**What it buys that A does not.** Real isolation between submitters at
execution time, enforced by the kernel. Output files owned by the right
person. Each task's view of the filesystem is the user's own. Accounting is
also enforcement: the uid on the submission is the uid the task ran as.

## 5. Model C: modern runner, a per-user agent

Tasks run as the submitter, with no privileged code. The daemon stays as
today and execs nothing. Each submitter runs a `backlog-launcher` under their
own account, as a systemd user service. It connects to the daemon's socket,
is authenticated by peer credentials like any client, and waits. When the
daemon selects a batch whose recorded uid matches a connected launcher, it
sends the launch request to that launcher, which does what `runner.launch`
does today: enters the `reserved` reservation, opens the log, spawns the
task, and reports back launch, refusal, spawn failure and exit.

**Where identity is enforced.** At the socket, twice: the submission's uid
came from the kernel, and the launcher's uid comes from the kernel, and the
daemon hands a task only to a launcher whose uid equals the task's. No
component ever changes uid.

**Authorization matrix, changes from section 2.**

| Operation | Submitter | Service account | Launcher (as user U) |
| --- | --- | --- | --- |
| Run code as `backlog` | No | Is `backlog`; execs nothing | No |
| Run code as themselves | Yes, if their launcher is running | No | Runs U's tasks only |
| Run code as another submitter | No | No, even if compromised | No |
| Make `reserved` reservations | Via their launcher, which must be in `gpu-users` | For the sentinel only | Yes, as U |

**Blast radius.** Compromise of the daemon lets an attacker reorder, cancel
or forge queue entries, and send a user's launcher any argv it likes, but
only to that user's launcher: the uid match is checked against the kernel's
answer for the launcher's connection, and the forged submission still runs
as the user it was addressed to. Compromise of a launcher buys that user's
account, which the launcher already had. There is no privileged component.

**Operational cost.** Each submitter runs an agent, and if they want their
queue to drain while logged out, `loginctl enable-linger`, which on some
sites needs an administrator. The CLI can start a launcher on demand so
casual use needs no setup, but that launcher dies at logout on
distributions that kill user processes. A task whose submitter has no
launcher connected waits, and `task status` must say so; this will be the
first support question. Each launcher makes its own `reserved` reservation,
so `reserved`'s group is the gate for both submitting and running, which is
consistent. Logs live in the user's own directory, written by the launcher,
so `task logs` for someone else's task needs the daemon to mediate or the
files to be group-readable.

**What it buys.** The same execution-time isolation as B, with no root code
and no setuid review. Accounting is enforcement here too. Works as a
LaunchAgent on macOS without a privileged daemon.

## 6. Comparison

| | A. Dedicated account | B. Privileged launcher | C. Per-user agent |
| --- | --- | --- | --- |
| Privileged code we own | None | B1: all of `backlogd`. B2: a launcher of a few hundred lines | None |
| Isolation between submitters at run time | None | Kernel-enforced | Kernel-enforced |
| Output file ownership | `backlog` | The submitter | The submitter |
| Per-user setup | None | None | Enable an agent; lingering for durability |
| Tasks run while the user is logged out | Yes | Yes | Only with lingering |
| Daemon compromise buys | `backlog` | B1: root. B2: code as any submitter | Forged queue entries; code only as the addressed user |
| Launcher compromise buys | n/a | root | That user |
| Submitter malice buys | Everything `backlog` can read; everyone's work | Their own account | Their own account |
| Accounting equals enforcement | No | Yes | Yes |
| macOS | LaunchAgent | Root LaunchDaemon | LaunchAgent per user |
| Precedent | HTCondor slot users, CI runners, CUPS filters as `lp` | cron, at, PBS, SGE, slurmd | Slurm controller split; HTCondor personal pools |
| Review burden | Authorization rules in the daemon | A setuid helper, forever | The uid-match in dispatch; the protocol |

The two per-user models give the same guarantee by opposite means: B
concentrates privilege in one audited place and asks every user for nothing;
C spreads nothing and asks every user for a running agent.

## 7. Questions for the reviewer

1. Is the authentication story sufficient as it stands: Unix socket with
   group mode, peer credentials read per connection, no uid in any message?
   Anything about `LOCAL_PEERCRED` on macOS or `SO_PEERCRED` semantics on
   Linux we should be worried about?
2. For model A, is `backlog`'s membership of `gpu-users` acceptable, given
   that every submitter can run code as `backlog`? Should the daemon run in
   its own group and reach `reserved` another way?
3. For model B2, is the enforcement list in section 4 complete? What would
   you add before you would sign off on a root launcher, and would you
   require it to be written in something other than Python?
4. For model C, does trusting the daemon to match task uid to launcher uid
   leave a gap we have not seen? Does the on-demand launcher started by the
   CLI change the analysis?
5. Across all models: priority and type creation are unguarded. Is
   "administrator group may set priority above zero" enough, or do you want
   per-user caps?
6. Are there properties you would want logged for audit that the submission
   row does not already carry (uid, user name, type, cwd, argv, timestamps,
   pid, exit status)?
