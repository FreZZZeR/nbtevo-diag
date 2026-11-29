"""Offline HU DTC collection against canned read-only UDS replies."""

import pytest

from fake_gateway import FakeHsfz
from nbtevo_diag import snapshot_dtc, transport
from nbtevo_diag.signals import HEAD


class HeadGateway(FakeHsfz):
    closed = False

    def request(self, ecu, uds, p2_star=6.0):
        assert (ecu, uds) == (HEAD, b"\x19\x02\xff")
        return super().request(ecu, uds, p2_star=p2_star)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("mask, failures", [(0xFF, [False, True, True]), (0x08, [None, None, None])])
def test_fault_snapshot_separates_failure_and_confirmation(monkeypatch, mask, failures):
    gateway = HeadGateway().on_dtcs(HEAD, [(0x101A05, 0x08), (0x480011, 0x01), (0x480012, 0x2F)], mask)
    monkeypatch.setattr(transport, "connect", lambda host, timeout: gateway)

    source = snapshot_dtc.collect_dtc(None, 1)

    assert source["available"] is True and gateway.closed
    assert source["ecu"] == "0x63"
    assert source["status_availability_mask"] == f"0x{mask:02X}"
    entries = source["entries"]
    assert [entry["current_failure"] for entry in entries] == failures
    assert [entry["confirmed"] for entry in entries] == [True, False, True]
    assert (entries[0]["code"], entries[0]["status"], entries[0]["flags"]) == ("101A05", "0x08", ["confirmed"])
    assert entries[1]["flags"] == (["testFailed"] if mask == 0xFF else [])


def test_fault_snapshot_preserves_empty_memory_as_available(monkeypatch):
    gateway = HeadGateway().on_dtcs(HEAD, [])
    monkeypatch.setattr(transport, "connect", lambda host, timeout: gateway)

    assert snapshot_dtc.collect_dtc(None, 1)["entries"] == []


def test_fault_snapshot_marks_truncated_reply_unavailable(monkeypatch):
    gateway = HeadGateway().on(HEAD, b"\x19\x02\xff", b"\x59\x02\xff\x00")
    monkeypatch.setattr(transport, "connect", lambda host, timeout: gateway)

    assert snapshot_dtc.collect_dtc(None, 1) == {
        "available": False, "ecu": "0x63", "error": "unexpected DTC reply: 5902ff00",
    }
    assert gateway.closed


def test_fault_snapshot_marks_connection_failure_unavailable(monkeypatch):
    def connect(host, timeout):
        raise TimeoutError("gateway timed out")

    monkeypatch.setattr(transport, "connect", connect)

    assert snapshot_dtc.collect_dtc(None, 1) == {
        "available": False, "ecu": "0x63", "error": "gateway timed out",
    }
