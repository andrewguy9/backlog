# Backlog for backlog

What is not done yet, in the order we mean to do it. PLAN.md says how the
tool works; this says what is still to build or check.

## 1. User mode, finished first

For someone who is the only user of a host, or who shares a machine but wants
a queue of their own. One `backlogd` runs as the user, tasks run as the user,
and the CLI reaches it over the per-user socket. This is what `main` does
today; what remains is making it a complete, supportable mode.

- [ ] Pin `reserved` (and `parsemonad`) to a commit or tag in `pyproject.toml`
      and say in INSTALL.md how to bump them. Reserved's protocol is expected
      to change in large steps; an unpinned git dependency means a reinstall
      can break the SDK/daemon pairing silently.
- [ ] Run the INSTALL.md verification on a real GPU machine against the
      machine-wide `reserved`: the `gpucheck` type (lease variables reach the
      child), capacity waits with real device sizes, a `reserved` restart
      while tasks run. Everything so far ran on macOS against a cpu-only
      `reserved`.
- [ ] Linux user-service pass: install the user unit, confirm the socket at
      `$XDG_RUNTIME_DIR/backlogd.sock`, confirm lingering keeps the queue
      draining after logout, confirm `PR_SET_PDEATHSIG` kills children if the
      daemon is SIGKILLed.
- [ ] `task status` and `watch` should say when the daemon is reachable but
      has no `reserved` (fatal loop in the service log) rather than showing
      tasks pending forever. Today the service log is the only clue.
- [ ] Log retention. One file per run, kept until `task clear`. Decide on a
      rule (age, count per task, total size) or document the clear habit.
- [ ] A `backlog daemon status` or similar: is `backlogd` up, which socket,
      which database, how many running, sentinel healthy.

## 2. Multi-user mode, for fleet admins and operations teams

One queue per machine, priority scheduled across every user, installed by
whoever owns the box. `main` already has the pieces that do not depend on
the open decision below: the system unit, a daemon-private database, the
socket as the only shared surface, and the submitter's uid recorded from the
kernel. What is missing is the execution identity story and the access rules
that follow from it.

- [ ] **Decide how tasks run under the submitter's identity.** Constraints we
      have settled: `backlogd` is never root and never holds `CAP_SETUID`; it
      execs whatever is in the queue, so any privilege it has belongs to every
      submitter. Candidates on the table (PLAN 10):
      - keep running every task as the `backlog` account (what `main` does),
        with the group as the trust boundary;
      - an unprivileged scheduler that execs nothing plus a per-user launcher
        agent running as each user, receiving claimed batches (and making or
        receiving the reservation) over the socket, authenticated by peer
        credentials. Costs each user a running agent and lingering; the CLI
        could start one on demand.
      Cron, at, PBS, SGE and slurmd all did root-and-setuid behind an
      authenticated spool; Slurm's controller and HTCondor's slot users are
      the unprivileged precedents.
- [ ] Access control on the socket: a caller may cancel, clear and resubmit
      only submissions carrying their uid; an admin group may touch anything;
      decide who may create and replace types.
- [ ] `submission list` and `task status` filters by user.
- [ ] Multi-user install pass on a shared Linux box: the system unit,
      `/run/backlog/backlogd.sock` at `0660 backlog:gpu-users`,
      `/var/lib/backlog` at `0700`, a second user in `gpu-users` submitting
      and reading logs through the daemon, a user outside the group getting
      the permission-denied message.
- [ ] Per-user launcher agent, if that is the decision: the agent, its user
      unit, the CLI's on-demand start, "waiting for launcher" in status, and
      the integration tests that run two users' tasks through one daemon.

## 3. Smaller items, any time

- [ ] `-I <str>` replacement string, GNU parallel style, so a script that
      needs a literal `{}` can pick another token. Not needed until someone
      hits it.
- [ ] Pass-two refinement of script parsing into `SingleScript | BatchScript`
      (PLAN 6.3), replacing the predicates in `script.validate` and the
      asserts in `hydrate`.
- [ ] Consider upstreaming `attempt` into parsemonad; `script.py` carries a
      local copy.
- [ ] `watch` as a streaming response over the socket instead of a
      one-second poll, once the protocol is otherwise settled.
