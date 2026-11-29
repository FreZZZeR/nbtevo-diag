import json
from stat import S_IMODE

from nbtevo_diag import cli, snapshot_ssh, transport


def _source(stdout):
    return {"available": True, "stdout": stdout, "stderr": "", "returncode": 0, "error": None}


class _HeadUnit:
    def __init__(self, status):
        self.status = status
        self.closed = False

    def request(self, target, uds, **kwargs):
        assert (target, uds) == (0x63, b"\x19\x02\xff")
        return bytes.fromhex("59 02 FF AB CD EF") + bytes([self.status])

    def close(self):
        self.closed = True


def test_snapshot_and_offline_diff_commands(monkeypatch, tmp_path, capsys):
    requests = []
    outputs = iter(("PluginA.so\n", "PluginB.so\n"))

    def hsfz_connect(host, timeout):
        h = _HeadUnit(0x09 if host is None else 0x08)
        requests.append((host, timeout, h))
        return h

    def collect_ssh(host, **conn):
        assert host == "head" and conn == {"user": "root", "port": 2222, "modern": True,
                                           "key_filename": "sample.key", "timeout": 0.2}
        return {"hu-omap": {"applications_rw": _source(next(outputs))},
                "hu-jacinto": {"reset_history": {"available": False, "error": "missing"}}}

    monkeypatch.setattr(transport, "connect", hsfz_connect)
    monkeypatch.setattr(snapshot_ssh, "collect", collect_ssh)
    args = ["snapshot", "--ssh-host", "head", "--key", "sample.key",
            "--timeout", "0.2", "--port", "2222", "--modern"]
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    assert cli.main([*args, "-o", str(before)]) == 0
    assert cli.main([*args, "--host", "fem", "-o", str(after)]) == 0
    assert [(host, timeout) for host, timeout, h in requests if h.closed] == [(None, 0.2), ("fem", 0.2)]
    assert S_IMODE(before.stat().st_mode) == 0o600

    def unexpected_network(*args, **kwargs):
        raise AssertionError("unexpected network access")

    monkeypatch.setattr(transport, "connect", unexpected_network)
    monkeypatch.setattr(snapshot_ssh, "collect", unexpected_network)
    assert cli.main(["snapshot-diff", str(before), str(after)]) == 0
    diff = json.loads(capsys.readouterr().out)
    fault = diff["dtc"]["changes"]["ABCDEF"]
    assert fault["before"]["current_failure"] and not fault["after"]["current_failure"]
    assert fault["before"]["confirmed"] and fault["after"]["confirmed"]
    app_diff = diff["ssh"]["hu-omap"]["applications_rw"]["stdout"]["lines"]
    assert "-PluginA.so" in app_diff and "+PluginB.so" in app_diff
    assert not diff["ssh"]["hu-jacinto"]["reset_history"]["after"]["available"]

    assert cli.main([*args, "-o", str(before)]) == 1
    assert "output already exists" in capsys.readouterr().err


def test_snapshot_keeps_ssh_when_dtc_unavailable(monkeypatch, tmp_path, capsys):
    def offline(*args, **kwargs):
        raise transport.DiagError("no unique FEM/ZGW")

    monkeypatch.setattr(transport, "connect", offline)
    monkeypatch.setattr(snapshot_ssh, "collect", lambda *a, **kw: {
        "hu-omap": {"processes": {"available": False, "error": "timed out"}},
        "hu-jacinto": {"watchdog_logs": _source("WD ERROR\n")},
    })
    assert cli.main(["snapshot", "--ssh-host", "head"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert not report["dtc"]["available"] and "no unique FEM" in report["dtc"]["error"]
    assert report["ssh"]["hu-jacinto"]["watchdog_logs"]["available"]

    before, after = tmp_path / "before.json", tmp_path / "after.json"
    after.write_text(json.dumps(report), encoding="utf-8")
    report["dtc"] = {"available": True, "entries": [{"code": "ABCDEF"}]}
    report["ssh"]["hu-omap"]["processes"] = _source("HmiMain3D\n")
    before.write_text(json.dumps(report), encoding="utf-8")
    assert cli.main(["snapshot-diff", str(before), str(after)]) == 0
    diff = json.loads(capsys.readouterr().out)
    assert diff["dtc"]["changes"] is None
    processes = diff["ssh"]["hu-omap"]["processes"]
    assert processes["before"]["available"] and not processes["after"]["available"]
    assert "stdout" not in processes
