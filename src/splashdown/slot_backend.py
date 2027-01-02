from __future__ import annotations

import json
import os
import subprocess

from .device_tools import run_finite
from .errors import DeviceError
from .slot_types import VmInfo, VmProbeResult

TART_LIST_TIMEOUT = 10.0
PROCESS_PROBE_TIMEOUT = 5.0


def _normalize_start_time(value: str) -> str:
    return " ".join(value.split())


def process_start_time(pid: int, *, timeout: float = PROCESS_PROBE_TIMEOUT) -> str | None:
    if pid <= 0:
        return None
    try:
        proc = run_finite(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            operation="process start-time lookup",
            timeout=timeout,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (DeviceError, OSError):
        return None
    if proc.returncode != 0:
        return None
    normalized = _normalize_start_time(proc.stdout)
    return normalized or None


def is_process_alive(
    pid: int,
    expected_started_at: str | None,
    *,
    timeout: float = PROCESS_PROBE_TIMEOUT,
) -> bool:
    if pid <= 0 or not expected_started_at:
        return False
    actual = process_start_time(pid, timeout=timeout)
    if actual is None:
        return False
    return actual == _normalize_start_time(expected_started_at)


def _parse_tart_vm(entry: object) -> VmInfo | None:
    if not isinstance(entry, dict):
        return None
    name = entry.get("Name")
    if type(name) is not str or not name:
        return None
    source_raw = entry.get("Source")
    source = source_raw if type(source_raw) is str else ""
    state_raw = entry.get("State")
    running_raw = entry.get("Running")
    running = running_raw is True or (
        type(state_raw) is str and state_raw.strip().lower() == "running"
    )
    if type(state_raw) is str and state_raw.strip():
        state = state_raw.strip().lower()
    else:
        state = "running" if running else "stopped"
    return VmInfo(name=name, source=source, state=state, running=running)


def list_tart_vms(*, timeout: float = TART_LIST_TIMEOUT) -> VmProbeResult:
    try:
        proc = run_finite(
            ["tart", "list", "--format", "json"],
            operation="tart list",
            timeout=timeout,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return VmProbeResult(vms=(), ok=False, error="tart is not installed or not on PATH")
    except (DeviceError, OSError) as error:
        return VmProbeResult(vms=(), ok=False, error=str(error))

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        return VmProbeResult(vms=(), ok=False, error=f"tart list failed: {detail}")

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        return VmProbeResult(vms=(), ok=False, error=f"invalid JSON from tart list: {error}")

    if not isinstance(payload, list):
        return VmProbeResult(vms=(), ok=False, error="tart list did not return a JSON array")

    vms: list[VmInfo] = []
    for entry in payload:
        parsed = _parse_tart_vm(entry)
        if parsed is None:
            return VmProbeResult(vms=(), ok=False, error="tart list returned an invalid VM entry")
        vms.append(parsed)
    return VmProbeResult(vms=tuple(vms), ok=True)


def probe_pool_vms(backend: str | None, *, timeout: float = TART_LIST_TIMEOUT) -> VmProbeResult:
    if backend == "tart":
        return list_tart_vms(timeout=timeout)
    if backend is None:
        return VmProbeResult(vms=(), ok=True)
    return VmProbeResult(vms=(), ok=False, error=f"unsupported VM backend `{backend}`")
