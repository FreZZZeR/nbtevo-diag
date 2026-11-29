"""Offline ENET discovery and polling through the CLI."""

import socket
import struct
from types import SimpleNamespace

import pytest

from fake_gateway import FakeHsfz
from nbtevo_diag import cli, dtc, transport


class Gateway(FakeHsfz):
    def __init__(self):
        super().__init__()
        self.timeout = 15
        self.sock = SimpleNamespace(gettimeout=lambda: self.timeout, settimeout=self.settimeout)
        self.closed = False
        self.polled = []
        self.on_did(0x18, 0xDA12, b"\x00\x83")
        self.on_did(0x50, 0xF197, b"Named ECU\0")
        self.on_dtcs(0x18, [(0x123456, 0x01)])

    def settimeout(self, timeout):
        self.timeout = timeout

    def send_only(self, target, uds):
        assert uds == b"\x3e\x00"
        self.polled.append(target)
        self.frames = iter({
            0xDF: [(2, b"\x77\xf4\x7e\x00"), (1, b"\x78\x00\x7e\x00"),
                   (1, b"\x63\xf4\x7e\x00"), (1, b"\x50\xf4\x7e\x00")],
            0x12: [(1, b"\x18\xf4\x7e\x00")],  # A late, unrelated reply cannot be DDE.
            0x18: [(1, b"\x18\xf4\x7e\x00")],
            0x29: [(1, b"\x29\xf4\x7f\x3e\x11")],
        }.get(target, ()))

    def recv_frame(self, timeout):
        self.settimeout(timeout)
        frame = next(self.frames, None)
        if frame is None:
            raise socket.timeout()
        return frame

    def request(self, ecu, uds, p2_star=6.0):
        if ecu == 0x12:
            raise transport.HsfzError("no UDS response from 0x12")
        if ecu == 0x18 and uds == b"\x22\xda\x11":
            raise TimeoutError()
        return super().request(ecu, uds, p2_star)

    def close(self):
        self.closed = True


@pytest.fixture
def gateway(monkeypatch):
    h = Gateway()
    connections = []

    def connect(ip, timeout):
        connections.append((ip, timeout))
        return h

    monkeypatch.setattr(transport, "Hsfz", connect)
    return h, connections


def test_modules_selects_fem_and_polls_all_known_ecus(monkeypatch, capsys, gateway):
    h, connections = gateway
    sources = ["169.254.6.7", "169.254.6.8"]
    calls = []

    def discover(source, timeout):
        calls.append((source, timeout))
        return [SimpleNamespace(ip="169.254.8.9", diag_addr=0x63),
                SimpleNamespace(ip="169.254.8.10", diag_addr=0x10)]

    monkeypatch.setattr(transport, "_link_local_ips", lambda: sources)
    monkeypatch.setattr(transport, "discover", discover)
    assert cli.main(["modules", "--timeout", "2"]) == 0
    out = capsys.readouterr().out
    assert all(text in out for text in ("0x63", "NBT EVO", "0x18", "EGS", "0x50", "Named ECU"))
    assert "no TesterPresent response" in next(line for line in out.splitlines() if "0x12" in line)
    assert "NRC 0x11" in next(line for line in out.splitlines() if "0x29" in line)
    assert "0x77" not in out
    assert calls == [(source, 2) for source in sources]
    assert connections == [("169.254.8.10", 2)]
    assert h.polled == [0xDF, *transport.KNOWN_MODULES]
    assert h.timeout == 15 and h.closed


@pytest.mark.parametrize("addrs", [(), (0x63,), (0x10, 0x10)])
def test_modules_requires_unique_fem(monkeypatch, capsys, gateway, addrs):
    _, connections = gateway
    monkeypatch.setattr(transport, "_link_local_ips", lambda: [])
    monkeypatch.setattr(transport, "discover", lambda *_args, **_kw: [
        SimpleNamespace(ip=f"169.254.9.{i}", diag_addr=addr) for i, addr in enumerate(addrs, 6)
    ])
    assert cli.main(["modules"]) != 0
    assert not connections
    err = capsys.readouterr().err
    assert "--host" in err
    assert all(f"DIAGADR 0x{addr:02X}" in err for addr in addrs)


def test_polling_explicit_host_continues_after_timeouts(monkeypatch, capsys, gateway):
    h, connections = gateway

    def no_discovery(*args, **kwargs):
        pytest.fail("--host must bypass ENET discovery")

    monkeypatch.setattr(transport, "discover", no_discovery)
    assert cli.main(["live", "--host", "192.0.2.1", "coolant", "trans_temp"]) == 0
    out = capsys.readouterr().out
    assert "n/a (no UDS response from 0x12)" in out
    assert "83.00" in out
    assert connections == [("192.0.2.1", 15)] and h.closed


def test_dtc_includes_ecu_errors_and_later_results(capsys, gateway):
    assert cli.main(["dtc", "--host", "192.0.2.1"]) == 0
    out = capsys.readouterr().out
    assert "no UDS response from 0x12" in out
    assert "123456" in out


def test_probe_and_scan_report_failures_and_later_results(capsys, gateway):
    assert cli.main(["probe", "--host", "192.0.2.1"]) == 0
    out = capsys.readouterr().out
    assert "no UDS response from 0x12" in out
    assert "83.000" in out

    assert cli.main(["scan", "--host", "192.0.2.1", "--ecu", "0x18", "--band", "DA11-DA12"]) == 0
    out = capsys.readouterr().out
    assert "DID DA11  (TimeoutError)" in out
    assert "DID DA12  raw=0083" in out


def _frame(ctrl, source, target, uds):
    body = bytes([source, target]) + uds
    return struct.pack(">IH", len(body), ctrl) + body


class Wire:
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.buffer = b""

    def recv(self, length):
        if not self.buffer:
            chunk = next(self.chunks)
            if isinstance(chunk, Exception):
                raise chunk
            self.buffer = chunk
        data, self.buffer = self.buffer[:length], self.buffer[length:]
        return data

    def sendall(self, data):
        assert data[6] == 0xF5

    def settimeout(self, timeout):
        assert timeout == 2


def _open_wire(monkeypatch, chunks):
    monkeypatch.setattr(socket, "create_connection", lambda *_args, **_kw: Wire(chunks))
    return transport.Hsfz("192.0.2.1", source=0xF5, timeout=2)


def test_late_partial_dtc_reply_cannot_be_assigned_to_next_ecu(monkeypatch):
    late_dde = _frame(1, 0x12, 0xF5, bytes.fromhex("5902ff11223301"))
    wrong_tester = _frame(1, 0x18, 0xF4, bytes.fromhex("5902ff44556601"))
    late_tester_present = _frame(1, 0x18, 0xF5, bytes.fromhex("7e00"))
    pending = _frame(1, 0x18, 0xF5, bytes.fromhex("7f1978"))
    egs_reply = _frame(1, 0x18, 0xF5, bytes.fromhex("5902ff77889908"))

    h = _open_wire(monkeypatch, [late_dde[:9], socket.timeout(), late_dde[9:],
                                wrong_tester, late_tester_present, pending, egs_reply])
    records = dtc.scan_all(h, [(0x12, "DDE"), (0x18, "EGS")])
    assert "no UDS response from 0x12" in records[0x12]
    assert [d.hex for d in records[0x18]] == ["778899"]


@pytest.mark.parametrize("read,service,first,second", [
    (transport.obd, 0x01, 0x05, 0x0C),
    (transport.did, 0x22, 0x4300, 0x580F),
])
def test_next_signal_on_same_ecu_ignores_late_reply(monkeypatch, read, service, first, second):
    positive = bytes([service + 0x40])
    width = 1 if service == 0x01 else 2
    other_service = 0x22 if service == 0x01 else 0x01
    late = _frame(1, 0x12, 0xF5, positive + first.to_bytes(width, "big") + b"\x11\x22")
    wrong_nrc = _frame(1, 0x12, 0xF5, bytes([0x7F, other_service, 0x31]))
    wanted = _frame(1, 0x12, 0xF5, positive + second.to_bytes(width, "big") + b"\x33\x44")
    malformed = _frame(1, 0x12, 0xF5, positive)
    h = _open_wire(monkeypatch, [socket.timeout(), late, wrong_nrc, wanted, malformed])

    with pytest.raises(transport.HsfzError, match="no UDS response"):
        read(h, 0x12, first)
    assert read(h, 0x12, second) == b"\x33\x44"
    with pytest.raises(transport.DiagError, match="unexpected .* reply"):
        read(h, 0x12, first)
