"""Read-only head-unit snapshots and offline comparison."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from difflib import unified_diff
from itertools import islice
from pathlib import Path
from typing import Optional

from . import snapshot_ssh
from .snapshot_dtc import collect_dtc


def capture(ssh_host: str, gateway: Optional[str] = None, *, timeout: float = 15.0, **ssh_conn) -> dict:
    captured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    dtc = collect_dtc(gateway, timeout)
    return {
        "version": 1,
        "captured_at": captured_at,
        "ssh_host": ssh_host,
        "ssh": snapshot_ssh.collect(ssh_host, timeout=timeout, **ssh_conn),
        "dtc": dtc,
    }


def _status(source, *omit) -> dict:
    if source is None:
        return {"available": False, "error": "source absent from snapshot"}
    return {key: value for key, value in source.items() if key not in omit}


def _compare_dtcs(before: dict, after: dict) -> dict:
    changes = None
    if before["available"] and after["available"]:
        old = {row["code"]: row for row in before["entries"]}
        new = {row["code"]: row for row in after["entries"]}
        changes = {code: {"before": old.get(code), "after": new.get(code)}
                   for code in sorted(old.keys() | new.keys()) if old.get(code) != new.get(code)}
    return {"before": _status(before, "entries"), "after": _status(after, "entries"),
            "changes": changes}


def _text_diff(before: str, after: str) -> dict:
    # shortcut: cap each diff at 160 lines, add context controls if needed for log review.
    limit = 160
    lines = list(islice(unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                    fromfile="before", tofile="after", n=1), limit + 1))
    return {"lines": [line.rstrip("\n") for line in lines[:limit]], "truncated": len(lines) > limit}


def _compare_ssh(before: dict, after: dict) -> dict:
    changes = {}
    for node in sorted(before.keys() | after.keys()):
        old = before.get(node, {})
        new = after.get(node, {})
        for source in sorted(old.keys() | new.keys()):
            left, right = old.get(source), new.get(source)
            if left == right and left["available"]:
                continue
            result = {"before": _status(left, "stdout", "stderr"),
                      "after": _status(right, "stdout", "stderr")}
            for stream in ("stdout", "stderr"):
                if stream == "stdout" and not (result["before"]["available"] and result["after"]["available"]):
                    continue
                a, b = (left or {}).get(stream, ""), (right or {}).get(stream, "")
                if a != b:
                    result[stream] = _text_diff(a, b)
            changes.setdefault(node, {})[source] = result
    return changes


def compare_files(before: Path, after: Path) -> dict:
    """Compare two local snapshots without contacting the car."""
    snapshots = []
    for path in (before, after):
        with path.open(encoding="utf-8") as stream:
            doc = json.load(stream)
        if not isinstance(doc, dict) or doc.get("version") != 1:
            raise ValueError(f"unsupported snapshot version in {path}")
        snapshots.append(doc)
    old, new = snapshots
    try:
        return {"before": old["captured_at"], "after": new["captured_at"],
                "dtc": _compare_dtcs(old["dtc"], new["dtc"]),
                "ssh": _compare_ssh(old["ssh"], new["ssh"])}
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f"invalid snapshot data in {before} or {after}: {exc}") from exc
