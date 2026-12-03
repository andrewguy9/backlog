"""The single-user policy: pure functions, no sockets, no database, no processes."""

import os
import pwd

from backlog import policy
from backlog.model import State, Task
from tests.conftest import make_type


def task(uid, rowid=1):
    return Task(rowid, f"{rowid:08x}-0000-0000-0000-000000000000", "s", "t", ["x"], "/", State.PENDING, 0,
                None, None, None, None, False, False, "", None, None, uid=uid)


def test_daemon_uid_is_the_effective_uid():
    assert policy.daemon_uid() == os.geteuid()


def test_username_resolves_or_falls_back_to_the_number():
    me = pwd.getpwuid(os.getuid())
    assert policy.username(me.pw_uid) == me.pw_name
    unused = max(p.pw_uid for p in pwd.getpwall()) + 1
    assert policy.username(unused) == str(unused)


def test_startup_refused_as_root_or_without_a_uid():
    assert policy.startup_refusal(1000) is None
    assert "must not run as root" in policy.startup_refusal(0)
    assert "no uid" in policy.startup_refusal(-1)


def test_admits_only_the_daemons_own_uid():
    assert policy.admits(1000, 1000)
    assert not policy.admits(1001, 1000)
    assert not policy.admits(0, 1000)  # root is not special
    assert not policy.admits(-1, 1000)  # an unknown or legacy uid never passes


def test_client_refuses_a_daemon_of_another_uid():
    assert policy.server_refusal(1000, 1000) is None
    assert "is uid 1001, expected uid 1000" in policy.server_refusal(1001, 1000)
    assert "is uid 0" in policy.server_refusal(0, 1000)  # root's daemon is still not ours


def test_launch_allowed_when_type_and_every_task_are_the_daemons():
    assert policy.launch_refusal((task(1000), task(1000, 2)), make_type(uid=1000), 1000) is None


def test_launch_refused_for_a_foreign_or_unowned_task():
    assert "submitted by uid 1001" in policy.launch_refusal((task(1000), task(1001, 2)), make_type(uid=1000), 1000)
    assert "submitted by uid -1" in policy.launch_refusal((task(-1),), make_type(uid=1000), 1000)


def test_launch_refused_for_a_foreign_or_unowned_type():
    assert "owned by uid 1001" in policy.launch_refusal((task(1000),), make_type(uid=1001), 1000)
    assert "owned by uid -1" in policy.launch_refusal((task(1000),), make_type(), 1000)


def test_launch_refused_when_the_daemon_has_no_uid():
    # a Machine whose uid was never set runs nothing, even rows that also say -1
    assert "daemon has no uid" in policy.launch_refusal((task(-1),), make_type(), -1)
