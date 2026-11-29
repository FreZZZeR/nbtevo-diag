"""Thin transport over evocode's HSFZ/UDS — the only car-touching layer.

One socket to the FEM gateway (0x10) reaches every module by the UDS target byte
(no routing-activation; these cars are HSFZ, not DoIP). Everything here is read-only
except `clear_dtcs`, which the caller must opt into.

Phase 0 connects from a dev machine over the ENET cable. Phase 1's native collector
will speak the same wire to the gateway from the head unit itself (no adapter).
"""
from __future__ import annotations

import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Iterator, List, Optional, Tuple

from .signals import OBD, DYN, DYN_DID, Signal

# evocode provides the transport. Prefer the installed package; fall back to the dev checkout.
try:
    from evocode.hsfz import (
        CTRL_ACK, CTRL_DATA, SRC_TESTER, TGT_GATEWAY, Hsfz as _EvocodeHsfz, HsfzError, discover,
    )
except ImportError:  # pragma: no cover - dev convenience: fall back to a local evocode checkout
    import os
    _ev = os.environ.get("EVOCODE_PATH") or os.path.expanduser("~/Documents/evocode")
    if os.path.isdir(_ev):
        sys.path.insert(0, _ev)
    from evocode.hsfz import (  # noqa: E402
        CTRL_ACK, CTRL_DATA, SRC_TESTER, TGT_GATEWAY, Hsfz as _EvocodeHsfz, HsfzError, discover,
    )

FUNCTIONAL = 0xDF  # functional/broadcast target
TESTER_PRESENT = b"\x3e\x00"
_REPLY_ECHO_BYTES = {0x01: 2, 0x19: 2, 0x22: 3, 0x3E: 2}  # service plus subfunction, PID or DID

# Best-effort F30 module map for labelling and direct polling.
KNOWN_MODULES = {
    0x10: "FEM/BDC gateway",
    0x12: "DDE (engine, N57)",
    0x18: "EGS (transmission)",
    0x63: "NBT EVO head unit",
    0x29: "DSC (brakes/stability)",
    0x40: "EPS (steering)",
    0x72: "ACSM (airbag)",
    0x78: "IHKA (climate)",
}


class DiagError(Exception):
    pass


def _other_reply(request: bytes, reply: bytes) -> bool:
    echo_length = _REPLY_ECHO_BYTES.get(request[0]) if request else None
    if echo_length is None or len(request) < echo_length or not reply:
        return False
    if reply[0] == 0x7F:
        return len(reply) >= 3 and reply[1] != request[0]
    reply_service = reply[0] - 0x40
    reply_length = _REPLY_ECHO_BYTES.get(reply_service)
    return (reply_length is not None and len(reply) >= reply_length
            and (reply_service != request[0] or reply[1:reply_length] != request[1:reply_length]))


class Hsfz(_EvocodeHsfz):
    """Keep per-ECU replies and TCP frame boundaries intact across timeouts."""

    def __init__(self, ip: str, source: int = SRC_TESTER, timeout: float = 15.0):
        super().__init__(ip, source=source, timeout=timeout)
        self._pending_bytes = bytearray()
        self._read_offset = 0
        self._pending_request: Optional[tuple[int, bytes]] = None

    def reconnect(self, timeout: Optional[float] = None) -> Hsfz:
        self._pending_bytes.clear()
        return super().reconnect(timeout)

    def request(self, target: int, uds: bytes, p2_star: float = 6.0) -> bytes:
        self._pending_request = None if target == FUNCTIONAL else (target, uds)
        try:
            return super().request(target, uds, p2_star=p2_star)
        finally:
            self._pending_request = None

    def _recv_frame(self) -> tuple[int, bytes]:
        self._read_offset = 0
        ctrl, body = super()._recv_frame()
        del self._pending_bytes[:self._read_offset]
        if self._pending_request is not None and ctrl == CTRL_DATA:
            target, request = self._pending_request
            if body[:2] != bytes([target, self.source]) or _other_reply(request, body[2:]):
                return CTRL_ACK, b""  # Let evocode's request loop skip unrelated replies.
        return ctrl, body

    def _recv_exact(self, n: int) -> bytes:
        # Commit bytes only after a full frame so a mid-frame timeout cannot shift the next header.
        end = self._read_offset + n
        while len(self._pending_bytes) < end:
            chunk = self.sock.recv(end - len(self._pending_bytes))
            if not chunk:
                raise HsfzError("HSFZ peer closed the connection")
            self._pending_bytes.extend(chunk)
        chunk = bytes(self._pending_bytes[self._read_offset:end])
        self._read_offset = end
        return chunk


@dataclass
class Reading:
    sig: Signal
    raw: Optional[bytes]
    value: Optional[float]
    ok: bool
    err: str = ""


def _link_local_ips() -> list[str]:
    for cmd in (["ifconfig"], ["ip", "-o", "-4", "addr", "show", "scope", "link"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=2).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        ips = re.findall(r"\binet\s+(?:addr:)?(169\.254\.\d{1,3}\.\d{1,3})\b", out)
        if ips:
            return sorted(set(ips))
    return []


def find_gateway(timeout: float = 3.0) -> str:
    """Find a single FEM/ZGW from the ENET ident replies."""
    endpoints = set()
    errors = []
    for source in _link_local_ips() or ["0.0.0.0"]:
        try:
            endpoints.update((e.ip, e.diag_addr) for e in discover(source, timeout=timeout))
        except (HsfzError, OSError, ValueError) as e:
            errors.append(f"{source}: {e}")
    gateways = {ip for ip, addr in endpoints if addr == TGT_GATEWAY}
    if len(gateways) == 1 and not errors:
        return gateways.pop()
    seen = [f"{ip} (DIAGADR {'?' if addr is None else f'0x{addr:02X}'})" for ip, addr in endpoints]
    detail = ", ".join(sorted(seen) + errors) or "no ident replies"
    raise DiagError(f"ENET discovery did not find a unique FEM/ZGW (0x10): {detail}; specify --host")


def connect(gateway_ip: Optional[str] = None, timeout: float = 15.0) -> Hsfz:
    if gateway_ip is None:
        gateway_ip = find_gateway(timeout=min(timeout, 3.0))
    return Hsfz(gateway_ip, timeout=timeout)


def raw(hsfz: Hsfz, ecu: int, uds: bytes, p2_star: float = 6.0) -> bytes:
    """Send a UDS request to one ECU; return the full response, raising on NRC/transport."""
    try:
        resp = hsfz.request(ecu, uds, p2_star=p2_star)
    except TypeError:
        resp = hsfz.request(ecu, uds)  # older signature
    if not resp:
        raise DiagError("empty response")
    if resp[0] == 0x7F:
        nrc = resp[2] if len(resp) > 2 else 0
        raise DiagError("NRC 0x%02X" % nrc)
    return bytes(resp)


def obd(hsfz: Hsfz, ecu: int, pid: int) -> bytes:
    """Standard mode-01: return the data bytes after `41 <pid>`."""
    r = raw(hsfz, ecu, bytes([0x01, pid]))
    if len(r) < 2 or r[0] != 0x41 or r[1] != pid:
        raise DiagError("unexpected OBD reply: " + r.hex())
    return r[2:]


def did(hsfz: Hsfz, ecu: int, did_: int) -> bytes:
    """UDS 0x22: return the data bytes after `62 <hi> <lo>`."""
    hi, lo = (did_ >> 8) & 0xFF, did_ & 0xFF
    r = raw(hsfz, ecu, bytes([0x22, hi, lo]))
    if len(r) < 3 or r[0] != 0x62 or r[1] != hi or r[2] != lo:
        raise DiagError("unexpected DID reply: " + r.hex())
    return r[3:]


def define_dyn(hsfz: Hsfz, ecu: int, source_did: int, pos: int, length: int, dyn: int = DYN_DID) -> None:
    """UDS 2C: clear dynamic DID `dyn`, then define it as source_did[pos:pos+length]. Raises on NRC.

    Sub-function 01 is defineByIdentifier (02 is defineByMemoryAddress, 03 clears). The clear
    comes first because a define on an already-defined DID may APPEND to it, and the read would
    then start with the previous signal's bytes. N57 DDE live values reject a direct 22 (NRC 31)
    but answer once defined into this slot, as ISTA does. `pos` is 1-based.
    """
    sh, sl = (source_did >> 8) & 0xFF, source_did & 0xFF
    dh, dl = (dyn >> 8) & 0xFF, dyn & 0xFF
    try:
        raw(hsfz, ecu, bytes([0x2C, 0x03, dh, dl]))
    except DiagError:
        pass  # "nothing defined yet" is an NRC on some ECUs; the define below is what must succeed
    r = raw(hsfz, ecu, bytes([0x2C, 0x01, dh, dl, sh, sl, pos & 0xFF, length & 0xFF]))
    if len(r) < 4 or r[0] != 0x6C or r[1] != 0x01 or r[2] != dh or r[3] != dl:
        raise DiagError("unexpected 2C reply: " + r.hex())


def dyn_did(hsfz: Hsfz, ecu: int, source_did: int, length: int, pos: int = 1) -> bytes:
    """Clear + define F303 from source_did (pos,length), then read it; return the data bytes.

    ponytail: one signal per define, three round trips per read, and F303 is one shared slot on
    the DDE (a second concurrent reader would clobber it). For a gauge loop: define every source
    once, then poll 22 F303 and slice.
    """
    define_dyn(hsfz, ecu, source_did, pos, length)
    return did(hsfz, ecu, DYN_DID)


def read_signal(hsfz: Hsfz, sig: Signal) -> Reading:
    """Read + decode one signal, gating the value through its plausibility bounds."""
    if sig.decode is None or sig.addr == 0:
        return Reading(sig, None, None, False, "no address/decoder yet (probe target)")
    try:
        if sig.service == OBD:
            data = obd(hsfz, sig.ecu, sig.addr)
        elif sig.service == DYN:
            data = dyn_did(hsfz, sig.ecu, sig.addr, sig.decode.width)
        else:
            data = did(hsfz, sig.ecu, sig.addr)
    except (DiagError, HsfzError, OSError) as e:
        return Reading(sig, None, None, False, str(e) or type(e).__name__)
    try:
        val = sig.decode(data)
    except Exception as e:  # noqa: BLE001 - a short reply shouldn't crash a sweep
        return Reading(sig, data, None, False, "decode: %s" % e)
    if not sig.plausible(val):
        return Reading(sig, data, val, False, "out of range (unverified decode?)")
    return Reading(sig, data, val, True)


@dataclass
class ModuleReading:
    addr: int
    name: str
    err: str = ""


def _tester_present_replies(hsfz: Hsfz, target: int, settle: float) -> Iterator[Tuple[int, str]]:
    hsfz.send_only(target, TESTER_PRESENT)
    tester = getattr(hsfz, "source", SRC_TESTER)
    deadline = time.monotonic() + settle
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            ctrl, body = hsfz.recv_frame(timeout=remaining)
        except (TimeoutError, socket.timeout):
            return
        if ctrl != CTRL_DATA or len(body) < 4:
            continue
        source, destination = body[:2]
        if destination != tester or source == tester or target not in (FUNCTIONAL, source):
            continue
        if body[2:4] == b"\x7e\x00":
            yield source, ""
        elif body[2:4] == b"\x7f\x3e" and len(body) >= 5 and body[4] != 0x78:
            yield source, f"TesterPresent NRC 0x{body[4]:02X}"


def poll_modules(hsfz: Hsfz, settle: float = 1.5) -> List[ModuleReading]:
    """Enumerate ECUs with functional and direct TesterPresent, including failed polls."""
    found: dict[int, str] = {}
    sock = getattr(hsfz, "sock", None)
    previous_timeout = sock.gettimeout() if sock is not None else None
    try:
        try:
            for addr, err in _tester_present_replies(hsfz, FUNCTIONAL, settle):
                if addr not in found or found[addr]:
                    found[addr] = err
        except (HsfzError, OSError):
            pass  # Functional addressing is optional on some gateways.
        for addr in KNOWN_MODULES:
            try:
                _, err = next(_tester_present_replies(hsfz, addr, settle), (addr, "no TesterPresent response"))
            except (HsfzError, OSError) as e:
                err = str(e) or type(e).__name__
            if addr not in found or not err:
                found[addr] = err
    finally:
        if sock is not None:
            sock.settimeout(previous_timeout)  # recv_frame changes the connected socket's timeout.
    readings = []
    for addr, err in sorted(found.items()):
        name = KNOWN_MODULES.get(addr, "?")
        if name == "?" and not err:
            try:
                name = did(hsfz, addr, 0xF197).decode("latin1").strip("\x00 ") or name
            except (DiagError, HsfzError, OSError):
                pass
        readings.append(ModuleReading(addr, name, err))
    return readings


def discover_modules(hsfz: Hsfz, settle: float = 1.5) -> List[Tuple[int, str]]:
    """Enumerate ECUs that answer TesterPresent positively."""
    return [(r.addr, r.name) for r in poll_modules(hsfz, settle) if not r.err]
