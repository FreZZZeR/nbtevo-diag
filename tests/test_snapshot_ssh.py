import shlex
from threading import Event

from nbtevo_diag import snapshot_ssh


class FakeChannel:
    def __init__(self, commands):
        self.commands = commands
        self.closed = False
        self.eof_received = True

    def exec_command(self, command):
        _, _, path, _, _, script = shlex.split(command)
        self.commands.append((path, script))
        if script == "date -u" and path == "/net/hu-jacinto/":
            self.stdout, self.stderr, self.status = b"", b"date: not found\n", 126
        elif script == "sloginfo":
            self.stdout, self.stderr, self.status = b"x" * 33, b"", 0
        else:
            self.stdout, self.stderr, self.status = b"sample\n", b"", 0

    def shutdown_write(self):
        pass

    def recv_ready(self):
        return bool(self.stdout)

    def recv_stderr_ready(self):
        return bool(self.stderr)

    def recv(self, size):
        data, self.stdout = self.stdout[:size], self.stdout[size:]
        return data

    def recv_stderr(self, size):
        data, self.stderr = self.stderr[:size], self.stderr[size:]
        return data

    def exit_status_ready(self):
        return True

    def recv_exit_status(self):
        assert not self.stdout and not self.stderr
        return self.status

    def close(self):
        self.closed = True


class FakeSSH:
    def __init__(self):
        self.closed = False
        self.commands = []
        self.channels = []

    def get_transport(self):
        return self

    def open_session(self, *, timeout):
        channel = FakeChannel(self.commands)
        self.channels.append(channel)
        return channel

    def close(self):
        self.closed = True


def test_reads_both_qnx_nodes_and_retains_source_failures(monkeypatch):
    ssh = FakeSSH()
    monkeypatch.setattr(snapshot_ssh.fw, "connect", lambda host, **kwargs: ssh)
    monkeypatch.setitem(snapshot_ssh.SOURCES, "system_log", ("sloginfo", 32))

    nodes = snapshot_ssh.collect("head")

    assert ssh.closed and all(channel.closed for channel in ssh.channels)
    expected_commands = [(f"/net/{node}/", script)
                         for script, _ in snapshot_ssh.SOURCES.values()
                         for node in snapshot_ssh.NODES]
    jacinto_firmware = expected_commands.index(("/net/hu-jacinto/", "cat /opt/sys/etc/nbt_version.txt"))
    expected_commands[jacinto_firmware] = ("/net/hu-jacinto/", "cat /etc/nbt_version.txt")
    assert ssh.commands == expected_commands
    for node in nodes.values():
        assert node["processes"]["stdout"] == "sample\n"
        assert node["reset_history"]["available"]
        assert node["watchdog_logs"]["available"]
        assert not node["system_log"]["available"]
        assert node["system_log"]["stdout_truncated"]
        assert len(node["system_log"]["stdout"]) == 32
    jacinto_clock = nodes["hu-jacinto"]["clock_utc"]
    assert not jacinto_clock["available"] and jacinto_clock["returncode"] == 126
    assert jacinto_clock["stderr"] == "date: not found\n"
    assert nodes["hu-omap"]["clock_utc"]["available"]


def test_ssh_connection_failure_marks_every_source_unavailable(monkeypatch):
    def failed_connection(*args, **kwargs):
        raise TimeoutError("a connection exception may mention client credentials")

    monkeypatch.setattr(snapshot_ssh.fw, "connect", failed_connection)

    nodes = snapshot_ssh.collect("head")
    assert set(nodes) == set(snapshot_ssh.NODES)
    for node in nodes.values():
        assert set(node) == set(snapshot_ssh.SOURCES)
        assert all(not row["available"] and "TimeoutError" in row["error"] for row in node.values())


def test_timeout_closes_channel_while_remote_exec_is_waiting_for_ack(monkeypatch):
    ack = Event()
    channel = FakeChannel([])

    def stalled_exec(command):
        ack.wait(timeout=1)
        assert ack.is_set()
        raise OSError("closed before remote exec acknowledgment")

    monkeypatch.setattr(channel, "exec_command", stalled_exec)
    monkeypatch.setattr(channel, "close", ack.set)
    ssh = FakeSSH()
    monkeypatch.setattr(ssh, "open_session", lambda timeout: channel)

    row = snapshot_ssh._read(ssh, "hu-jacinto", "uname -a", 32, 0.01)

    assert not row["available"] and row["error"] == "command timed out"
