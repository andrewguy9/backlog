"""The single-user policy: pure functions, no sockets, no database, no processes."""

import os
import pwd

from backlog import policy


def test_daemon_uid_is_the_effective_uid():
    assert policy.daemon_uid() == os.geteuid()


def test_username_resolves_or_falls_back_to_the_number():
    me = pwd.getpwuid(os.getuid())
    assert policy.username(me.pw_uid) == me.pw_name
    unused = max(p.pw_uid for p in pwd.getpwall()) + 1
    assert policy.username(unused) == str(unused)


def test_admits_only_the_daemons_own_uid():
    assert policy.admits(1000, 1000)
    assert not policy.admits(1001, 1000)
    assert not policy.admits(0, 1000)  # root is not special
    assert not policy.admits(-1, 1000)  # an unknown or legacy uid never passes
