from __future__ import annotations

import ctypes
import errno
import json
import os
import struct
import subprocess
import sys
from datetime import UTC, datetime
from functools import cache
from typing import Protocol

from .device_tools import run_finite
from .errors import DeviceError
from .slot_types import ProcessProbeResult, VmInfo, VmProbeResult

TART_LIST_TIMEOUT = 10.0
PROCESS_PROBE_TIMEOUT = 5.0

_CTL_KERN = 1
_KERN_PROC = 14
_KERN_PROC_PID = 1
_KINFO_PROC_SIZE = 648
_KINFO_STARTTIME_OFFSET = 0
_KINFO_STAT_OFFSET = 36
_KINFO_PID_OFFSET = 40
_SZOMB = 5
_MAX_PID = (1 << 31) - 1
_LP64_WORD_BYTES = 8
_LP64_INT_BYTES = 4
_MICROS_PER_SECOND = 1_000_000
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class _SysctlFn(Protocol):
    def __call__(
        self,
        name: object,
        namelen: int,
        oldp: object,
        oldlenp: object,
        newp: object,
        newlen: int,
    ) -> int: ...


def _normalize_start_time(value: str) -> str:
    return " ".join(value.split())


def _format_lstart_utc(timestamp_sec: int) -> str:
    utc = datetime.fromtimestamp(timestamp_sec, tz=UTC)
    return (
        f"{_WEEKDAYS[utc.weekday()]} {_MONTHS[utc.month]} {utc.day} "
        f"{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d} {utc.year:04d}"
    )


def _darwin_abi_supported() -> bool:
    return (
        sys.byteorder == "little"
        and ctypes.sizeof(ctypes.c_void_p) == _LP64_WORD_BYTES
        and ctypes.sizeof(ctypes.c_long) == _LP64_WORD_BYTES
        and ctypes.sizeof(ctypes.c_int) == _LP64_INT_BYTES
    )


@cache
def _load_darwin_sysctl() -> _SysctlFn:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    func = libc.sysctl
    func.argtypes = (
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    )
    func.restype = ctypes.c_int
    result: _SysctlFn = func
    return result


def _parse_darwin_kinfo_proc(raw: bytes, *, expected_pid: int | None = None) -> ProcessProbeResult:
    if len(raw) != _KINFO_PROC_SIZE:
        return ProcessProbeResult(
            state="unknown",
            error=f"unexpected kinfo_proc size: {len(raw)}",
        )
    started_sec, started_usec = struct.unpack_from("<qi", raw, _KINFO_STARTTIME_OFFSET)
    p_stat = raw[_KINFO_STAT_OFFSET]
    (p_pid,) = struct.unpack_from("<i", raw, _KINFO_PID_OFFSET)
    if p_pid <= 0 or (expected_pid is not None and p_pid != expected_pid):
        return ProcessProbeResult(state="unknown", error="invalid process entry")
    if p_stat == _SZOMB:
        return ProcessProbeResult(state="ended")
    if started_sec <= 0 or not 0 <= started_usec < _MICROS_PER_SECOND:
        return ProcessProbeResult(state="unknown", error="invalid process start time")
    try:
        started_at = _format_lstart_utc(started_sec)
    except (OverflowError, OSError, ValueError) as error:
        return ProcessProbeResult(state="unknown", error=f"invalid process start time: {error}")
    return ProcessProbeResult(state="alive", started_at=started_at)


def _darwin_process_start(pid: int) -> ProcessProbeResult:
    if not _darwin_abi_supported():
        return ProcessProbeResult(state="unknown", error="unsupported macOS process ABI")
    try:
        sysctl = _load_darwin_sysctl()
    except (OSError, AttributeError, ValueError) as error:
        return ProcessProbeResult(state="unknown", error=f"unable to load sysctl: {error}")

    mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
    buffer = ctypes.create_string_buffer(_KINFO_PROC_SIZE)
    size = ctypes.c_size_t(_KINFO_PROC_SIZE)
    ctypes.set_errno(0)
    try:
        rc = sysctl(mib, 4, buffer, ctypes.byref(size), None, 0)
    except (OSError, ValueError) as error:
        return ProcessProbeResult(state="unknown", error=f"sysctl call failed: {error}")

    if rc != 0:
        err = ctypes.get_errno()
        if err == errno.ESRCH:
            return ProcessProbeResult(state="ended")
        detail = f"{os.strerror(err)} (errno {err})" if err else "unknown error"
        return ProcessProbeResult(state="unknown", error=f"sysctl failed for pid {pid}: {detail}")

    if size.value == 0:
        return ProcessProbeResult(state="ended")
    if size.value != _KINFO_PROC_SIZE:
        return ProcessProbeResult(
            state="unknown",
            error=f"unexpected kinfo_proc size: {size.value}",
        )
    return _parse_darwin_kinfo_proc(ctypes.string_at(buffer, size.value), expected_pid=pid)


def _ps_process_start(pid: int, *, timeout: float) -> ProcessProbeResult:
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
    except (DeviceError, OSError) as error:
        return ProcessProbeResult(state="unknown", error=str(error))
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()
        stdout = (proc.stdout or "").strip()
        if proc.returncode == 1 and not detail and not stdout:
            return ProcessProbeResult(state="ended")
        message = detail or stdout or f"ps exited with status {proc.returncode}"
        return ProcessProbeResult(state="unknown", error=message)
    normalized = _normalize_start_time(proc.stdout)
    if not normalized:
        return ProcessProbeResult(
            state="unknown",
            error="process start-time lookup returned empty output",
        )
    return ProcessProbeResult(state="alive", started_at=normalized)


def probe_process_start(pid: int, *, timeout: float = PROCESS_PROBE_TIMEOUT) -> ProcessProbeResult:
    if pid <= 0 or pid > _MAX_PID:
        return ProcessProbeResult(state="ended")
    if sys.platform == "darwin":
        return _darwin_process_start(pid)
    return _ps_process_start(pid, timeout=timeout)


def probe_process_liveness(
    pid: int,
    expected_started_at: str | None,
    *,
    timeout: float = PROCESS_PROBE_TIMEOUT,
) -> ProcessProbeResult:
    if pid <= 0 or pid > _MAX_PID or not expected_started_at:
        return ProcessProbeResult(state="ended")
    actual = probe_process_start(pid, timeout=timeout)
    if actual.state != "alive":
        return actual
    if actual.started_at == _normalize_start_time(expected_started_at):
        return actual
    return ProcessProbeResult(state="ended")


def process_start_time(pid: int, *, timeout: float = PROCESS_PROBE_TIMEOUT) -> str | None:
    result = probe_process_start(pid, timeout=timeout)
    return result.started_at if result.state == "alive" else None


def is_process_alive(
    pid: int,
    expected_started_at: str | None,
    *,
    timeout: float = PROCESS_PROBE_TIMEOUT,
) -> bool | None:
    result = probe_process_liveness(pid, expected_started_at, timeout=timeout)
    if result.state == "alive":
        return True
    if result.state == "ended":
        return False
    return None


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
