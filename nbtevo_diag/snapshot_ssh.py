"""Read existing QNX diagnostic sources over the head unit's dev SSH."""
from __future__ import annotations

import shlex
from threading import Timer
from time import monotonic, sleep

from .deploy import fw


NODES = ("hu-omap", "hu-jacinto")
SMALL_LIMIT = 64 * 1024
LOG_LIMIT = 16 * 1024 * 1024
COLLECTION_SECONDS = 180

# Sources from the verified QNX log and application inventories. Query each
# separately because one node may lack a utility or hold no copy of a file.
SOURCES = {
    "system_version": ("uname -a", SMALL_LIMIT),
    "firmware_version": ("cat /opt/sys/etc/nbt_version.txt", SMALL_LIMIT),
    "processes": ("pidin -F '%a %W %A'", LOG_LIMIT),
    "boot_info": ("pidin info", SMALL_LIMIT),
    "clock_utc": ("date -u", SMALL_LIMIT),
    "reset_history": ("cat /var/dump/save/dumperResetHist.txt", SMALL_LIMIT),
    "lifecycle": ("cat /var/dump/save/Lifecycle.log", SMALL_LIMIT),
    "applications_id5": ("ls -lanR /var/opt/hmi/data/ID5/Plugins", LOG_LIMIT),
    "applications_rw": ("ls -lanR /var/opt/hmi/data/rw/Plugins", LOG_LIMIT),
    "applications_ro": ("ls -lanR /opt/hmi/data/ro/Plugins", LOG_LIMIT),
    "application_backups": ("ls -lan /var/opt/hmi/data/ID5/PluginBackups", SMALL_LIMIT),
    "hmi_mappings": ("pidin -p HmiMain3D mem", LOG_LIMIT),
    "starter_config": ("cat /opt/sys/etc/starter.cfg", LOG_LIMIT),
    "dump_inventory": ("ls -lan /var/dump", LOG_LIMIT),
    "dump_archive_index": ("cat /var/dump/fileArchive.log", LOG_LIMIT),
    "watchdog_logs": (
        'cd /var/dump || exit; for file in wd_err_*.log; do '
        '[ -f "$file" ] || continue; echo "=== $file ==="; cat "./$file" || exit; done',
        LOG_LIMIT,
    ),
    "system_log": ("sloginfo", LOG_LIMIT),
}


def _unavailable(error: str) -> dict:
    return dict(available=False, returncode=None, stdout="", stderr="", error=error,
                stdout_truncated=False, stderr_truncated=False)


def _read(cli, node: str, command: str, limit: int, timeout: float) -> dict:
    row = _unavailable("command timed out")
    if timeout <= 0:
        return _unavailable("SSH collection deadline exceeded")

    deadline = monotonic() + timeout
    command = "on -f /net/%s/ /bin/sh -c %s" % (node, shlex.quote(command))
    channel = None
    buffers = (bytearray(), bytearray())
    try:
        channel = cli.get_transport().open_session(timeout=timeout)
        # Paramiko's exec acknowledgment has no built-in timeout, even with a channel timeout.
        timer = Timer(max(0, deadline - monotonic()), channel.close)
        timer.daemon = True
        timer.start()
        try:
            channel.exec_command(command)
        finally:
            timer.cancel()
        channel.shutdown_write()
        streams = (
            (channel.recv_ready, channel.recv, limit, "stdout_truncated"),
            (channel.recv_stderr_ready, channel.recv_stderr, SMALL_LIMIT, "stderr_truncated"),
        )
        # Drain both streams before requesting the exit status to avoid filling the SSH window.
        while monotonic() < deadline:
            progress = False
            for buf, (ready, receive, cap, flag) in zip(buffers, streams):
                if ready():
                    remaining = cap - len(buf)
                    chunk = receive(min(SMALL_LIMIT, remaining + 1))
                    buf.extend(chunk[:remaining])
                    row[flag] = len(chunk) > remaining
                    progress = progress or bool(chunk)
            if row["stdout_truncated"] or row["stderr_truncated"]:
                row["error"] = "SSH output limit exceeded"
                break
            if ((channel.closed or channel.eof_received) and channel.exit_status_ready()
                    and not channel.recv_ready() and not channel.recv_stderr_ready()):
                rc = channel.recv_exit_status()
                row.update(returncode=rc if rc != -1 else None, available=rc == 0,
                           error=None if rc == 0 else "remote command exited with status %d" % rc)
                if rc == -1:
                    row["error"] = "SSH exit status unavailable"
                break
            if not progress:
                sleep(min(0.01, max(0, deadline - monotonic())))
    except Exception as exc:
        if monotonic() < deadline:
            row["error"] = type(exc).__name__
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception as exc:
                row["available"] = False
                row["error"] = row["error"] or type(exc).__name__
    row["stdout"], row["stderr"] = (buf.decode("latin-1") for buf in buffers)
    return row


def collect(host: str, *, timeout: float = 15.0, **conn) -> dict:
    """Collect per-node sources over one SSH connection, with partial results on failures."""
    deadline = monotonic() + COLLECTION_SECONDS
    try:
        cli = fw.connect(host, timeout=timeout, **conn)
    except Exception as exc:
        error = ("SSH requires the deploy extra (nbtevo-diag[deploy])" if isinstance(exc, ImportError)
                 else "SSH connection failed (%s)" % type(exc).__name__)
        return {node: {name: _unavailable(error) for name in SOURCES} for node in NODES}

    nodes = {node: {} for node in NODES}
    try:
        for name, (command, limit) in SOURCES.items():
            for node in NODES:
                node_command = command
                if node == "hu-jacinto" and name == "firmware_version":
                    node_command = "cat /etc/nbt_version.txt"
                nodes[node][name] = _read(cli, node, node_command, limit, min(timeout, deadline - monotonic()))
        return nodes
    finally:
        cli.close()
