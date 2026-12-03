"""The wire format, peer credentials, and the server's dispatch."""

import os
import socket
import stat
import threading

import pytest

from backlog import client, db, policy, protocol, server, store
from backlog.model import BySubmission, ByType, State, Task, Type
from tests.conftest import make_type

UID = os.getuid()  # whose rows these tests create and read


def test_roundtrip_model_objects():
    t = make_type()
    task = Task(1, "id", "s", "t", ["a", "b"], "/", State.PENDING, 0, None, None, None, None, False, False, "", None, None)
    obj = {"t": t, "task": task, "sel": [ByType("x"), BySubmission("y")], "states": [State.SUCCESS], "tup": (1, 2)}
    back = protocol.loads(protocol.dumps(obj))
    assert back["t"] == t and back["task"] == task
    assert back["sel"] == [ByType("x"), BySubmission("y")]
    assert back["states"] == [State.SUCCESS] and isinstance(back["states"][0], State)
    assert back["tup"] == [1, 2]


def test_peer_uid_is_the_kernels_answer():
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert protocol.peer_uid(a) == os.getuid()
        assert protocol.peer_uid(b) == os.getuid()
    finally:
        a.close()
        b.close()


def test_server_injects_uid_and_ignores_anything_the_client_says(conn, dbpath):
    local = store.LocalStore(conn, dbpath, os.getuid())
    srv = server.Server(local)
    db.put_type(conn, make_type(), False, uid=4242)
    # a client cannot pass uid or user: the method does not take them
    resp = protocol.loads(srv.handle(protocol.request(1, "create_submission", [make_type(), "/", [["a"]]], {"uid": 0}), uid=4242))
    assert "error" in resp and "uid" in resp["error"]["message"]
    resp = protocol.loads(srv.handle(protocol.request(2, "create_submission", [make_type(), "/", [["a"]]], {}), uid=4242))
    sub = db.get_submission(conn, resp["result"], uid=4242)
    assert sub.uid == 4242 and sub.user == policy.username(4242)


def test_server_rejects_unknown_methods_and_bad_lines(conn, dbpath):
    srv = server.Server(store.LocalStore(conn, dbpath, os.getuid()))
    resp = protocol.loads(srv.handle(protocol.request(1, "finish", [], {}), uid=1))
    assert resp["error"]["type"] == "AttributeError"
    resp = protocol.loads(srv.handle(protocol.request(1, "__class__", [], {}), uid=1))
    assert "error" in resp
    resp = protocol.loads(srv.handle(b"not json", uid=1))
    assert resp["id"] is None and "error" in resp


def test_client_against_listener(served, conn):
    c = client.Client("b.sock")
    try:
        assert c.list_types() == []
        c.put_type(make_type(), False)
        assert c.require_type("t").name == "t"
        with pytest.raises(db.DbError):
            c.require_type("nope")
        sid = c.create_submission(make_type(), "/", [["a"], ["b"]])
        assert [t.args for t in c.tasks(BySubmission(sid))] == [["a"], ["b"]]
        assert db.get_submission(conn, sid, uid=UID).uid == os.getuid()
        cancelled, requested = c.cancel(ByType("t"), None)
        assert len(cancelled) == 2 and requested == []
    finally:
        c.close()


def test_socket_is_private_to_the_daemon(served):
    assert stat.S_IMODE(os.stat("b.sock").st_mode) == 0o600


def test_listener_rejects_public_socket_directory(tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    os.chmod(public, 0o755)
    with pytest.raises(PermissionError, match="mode 0700"):
        server.Listener(None, str(public / "backlogd.sock"))


def test_client_rejects_another_uid_before_sending(monkeypatch):
    class FakeSocket:
        closed = False

        def connect(self, path):
            assert path == "someone.sock"

        def close(self):
            self.closed = True

        def sendall(self, data):
            raise AssertionError("client sent a request to the wrong uid")

    sock = FakeSocket()
    monkeypatch.setattr(client.socket, "socket", lambda *args: sock)
    monkeypatch.setattr(client.protocol, "peer_uid", lambda _: os.geteuid() + 1)
    with pytest.raises(client.DaemonNotRunning, match="expected uid"):
        client.Client("someone.sock")
    assert sock.closed


def test_client_without_daemon(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(client.DaemonNotRunning):
        client.Client("nothing.sock")
