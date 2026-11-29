"""Read-only fault memory source for an NBT EVO snapshot."""
from __future__ import annotations

from typing import Optional

from . import dtc, transport
from .signals import HEAD


def collect_dtc(host: Optional[str], timeout: float) -> dict:
    ecu = f"0x{HEAD:02X}"
    try:
        hsfz = transport.connect(host, timeout)
        try:
            mask, entries = dtc.read_dtc_report(hsfz, HEAD)
        finally:
            hsfz.close()
    except (transport.DiagError, transport.HsfzError, OSError) as exc:
        return {"available": False, "ecu": ecu, "error": str(exc) or type(exc).__name__}

    return {
        "available": True,
        "ecu": ecu,
        "status_availability_mask": f"0x{mask:02X}",
        "entries": [
            {
                "code": entry.hex,
                "status": f"0x{entry.status:02X}",
                "flags": entry.flags(mask),
                "current_failure": entry.current_failure if mask & dtc.TEST_FAILED else None,
                "confirmed": entry.confirmed if mask & dtc.CONFIRMED else None,
            }
            for entry in sorted(entries, key=lambda entry: entry.code)
        ],
    }
