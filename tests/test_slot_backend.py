from __future__ import annotations

import ctypes
import errno
import json
import os
import struct
import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

import splashdown as sd
from splashdown import slot_backend


def _completed(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _kinfo_proc(
    *,
    pid: int = 42,
    stat: int = 2,
    started_sec: int = 1798884713,
    started_usec: int = 123456,
) -> bytes:
    raw = bytearray(slot_backend._KINFO_PROC_SIZE)
    struct.pack_into("<qi", raw, slot_backend._KINFO_STARTTIME_OFFSET, started_sec, started_usec)
    raw[slot_backend._KINFO_STAT_OFFSET] = stat
    struct.pack_into("<i", raw, slot_backend._KINFO_PID_OFFSET, pid)
    return bytes(raw)


def test_list_tart_vms_parses_real_schema_and_excludes_oci_and_stopped_from_running() -> None:
    payload = [
        {
            "Accessed": "2027-01-02T02:23:22Z",
            "Source": "local",
            "Name": "dev-vm-1",
            "State": "running",
            "Disk": 40,
            "Size": 44,
            "Running": True,
        },
        {
            "Accessed": "2027-01-02T02:23:22Z",
            "Source": "local",
            "Name": "stopped-vm",
            "State": "stopped",
            "Disk": None,
            "Size": 44,
            "Running": False,
        },
        {
            "Accessed": "2027-01-02T02:20:57Z",
            "Source": "OCI",
            "Name": "ghcr.io/cirruslabs/macos-golden-gate-base:latest",
            "State": "stopped",
            "Disk": None,
            "Size": 40,
            "Running": False,
        },
        {
            "Name": "state-only-running",
            "Source": "local",
            "State": "running",
            "Running": False,
        },
    ]
    with patch(
        "splashdown.slot_backend.run_finite", return_value=_completed(0, json.dumps(payload))
    ):
        result = sd.list_tart_vms()

    assert result.ok is True
    assert result.error is None
    running = result.running_by_name()
    assert sorted(running) == ["dev-vm-1", "state-only-running"]
    assert result.by_name()["stopped-vm"].running is False
    assert result.by_name()["ghcr.io/cirruslabs/macos-golden-gate-base:latest"].source == "OCI"
    assert result.by_name()["ghcr.io/cirruslabs/macos-golden-gate-base:latest"].running is False


def test_list_tart_vms_handles_missing_binary() -> None:
    with patch("splashdown.slot_backend.run_finite", side_effect=FileNotFoundError):
        result = sd.list_tart_vms()
    assert result.ok is False
    assert result.vms == ()
    assert "not installed" in (result.error or "")


def test_list_tart_vms_handles_timeout_and_nonzero_and_bad_json() -> None:
    with patch(
        "splashdown.slot_backend.run_finite", side_effect=sd.DeviceError("tart list timed out")
    ):
        timeout_res = sd.list_tart_vms()
    assert timeout_res.ok is False
    assert "timed out" in (timeout_res.error or "")

    with patch("splashdown.slot_backend.run_finite", return_value=_completed(1, "", "boom")):
        fail_res = sd.list_tart_vms()
    assert fail_res.ok is False
    assert "boom" in (fail_res.error or "")

    with patch("splashdown.slot_backend.run_finite", return_value=_completed(0, "{bad")):
        bad_json = sd.list_tart_vms()
    assert bad_json.ok is False
    assert "invalid JSON" in (bad_json.error or "")

    with patch("splashdown.slot_backend.run_finite", return_value=_completed(0, "{}")):
        not_list = sd.list_tart_vms()
    assert not_list.ok is False
    assert "JSON array" in (not_list.error or "")

    with patch("splashdown.slot_backend.run_finite", return_value=_completed(0, '[{"Name": 123}]')):
        bad_entry = sd.list_tart_vms()
    assert bad_entry.ok is False
    assert "invalid VM entry" in (bad_entry.error or "")


def test_probe_pool_vms_dispatch() -> None:
    assert sd.probe_pool_vms(None) == sd.VmProbeResult(vms=(), ok=True)
    unsupported = sd.probe_pool_vms("qemu")
    assert unsupported.ok is False
    assert "unsupported" in (unsupported.error or "")
    with patch(
        "splashdown.slot_backend.list_tart_vms",
        return_value=sd.VmProbeResult(vms=(), ok=True),
    ) as mock_list:
        assert sd.probe_pool_vms("tart").ok is True
    mock_list.assert_called_once()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sysctl probe")
def test_darwin_probe_uses_sysctl_without_ps() -> None:
    with patch("splashdown.slot_backend.run_finite", side_effect=AssertionError("ps called")):
        result = sd.probe_process_start(os.getpid())
    assert result.state == "alive"
    assert result.started_at is not None
    assert result.error is None
    weekday, month, day, clock, year = result.started_at.split()
    assert weekday in slot_backend._WEEKDAYS
    month_num = slot_backend._MONTHS.index(month)
    assert month_num >= 1
    hour, minute, second = (int(part) for part in clock.split(":"))
    parsed = datetime(int(year), month_num, int(day), hour, minute, second, tzinfo=UTC)
    assert slot_backend._WEEKDAYS[parsed.weekday()] == weekday
    assert abs((datetime.now(UTC) - parsed).total_seconds()) < 3600


def test_parse_darwin_kinfo_proc_formats_c_locale_utc_and_checks_fields() -> None:
    assert slot_backend._format_lstart_utc(1798884713) == "Sat Jan 2 10:11:53 2027"
    ok = slot_backend._parse_darwin_kinfo_proc(_kinfo_proc(pid=42), expected_pid=42)
    assert ok == sd.ProcessProbeResult(state="alive", started_at="Sat Jan 2 10:11:53 2027")

    zombie = slot_backend._parse_darwin_kinfo_proc(
        _kinfo_proc(pid=42, stat=slot_backend._SZOMB), expected_pid=42
    )
    assert zombie == sd.ProcessProbeResult(state="ended")

    bad_size = slot_backend._parse_darwin_kinfo_proc(b"short", expected_pid=42)
    assert bad_size.state == "unknown"
    assert "size" in (bad_size.error or "")

    bad_pid = slot_backend._parse_darwin_kinfo_proc(_kinfo_proc(pid=99), expected_pid=42)
    assert bad_pid.state == "unknown"

    zero_pid = slot_backend._parse_darwin_kinfo_proc(_kinfo_proc(pid=0), expected_pid=0)
    assert zero_pid.state == "unknown"

    bad_sec = slot_backend._parse_darwin_kinfo_proc(_kinfo_proc(started_sec=0), expected_pid=42)
    assert bad_sec.state == "unknown"

    bad_usec = slot_backend._parse_darwin_kinfo_proc(
        _kinfo_proc(started_usec=1_000_000), expected_pid=42
    )
    assert bad_usec.state == "unknown"

    overflow = slot_backend._parse_darwin_kinfo_proc(
        _kinfo_proc(started_sec=10**18), expected_pid=42
    )
    assert overflow.state == "unknown"


def test_darwin_sysctl_error_and_size_and_abi_cases() -> None:
    def fake_sysctl(rc: int, err: int, out_size: int, payload: bytes = b"") -> object:
        def _call(
            _mib: object,
            _namelen: int,
            oldp: object,
            oldlenp: object,
            _newp: object,
            _newlen: int,
        ) -> int:
            ctypes.set_errno(err)
            size_obj = oldlenp._obj  # type: ignore[attr-defined]
            size_obj.value = out_size
            if payload and oldp is not None:
                ctypes.memmove(oldp, payload, min(len(payload), slot_backend._KINFO_PROC_SIZE))
            return rc

        return _call

    with (
        patch("splashdown.slot_backend.sys.platform", "darwin"),
        patch("splashdown.slot_backend._darwin_abi_supported", return_value=True),
        patch("splashdown.slot_backend.run_finite", side_effect=AssertionError("ps called")),
    ):
        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            return_value=fake_sysctl(-1, errno.ESRCH, 0),
        ):
            assert sd.probe_process_start(42) == sd.ProcessProbeResult(state="ended")

        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            return_value=fake_sysctl(0, 0, 0),
        ):
            assert sd.probe_process_start(42) == sd.ProcessProbeResult(state="ended")

        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            return_value=fake_sysctl(-1, errno.EPERM, 0),
        ):
            eperm = sd.probe_process_start(42)
            assert eperm.state == "unknown"
            assert "errno 1" in (eperm.error or "")

        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            return_value=fake_sysctl(-1, errno.EIO, 0),
        ):
            eio = sd.probe_process_start(42)
            assert eio.state == "unknown"
            assert "errno 5" in (eio.error or "")

        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            return_value=fake_sysctl(-1, 0, 0),
        ):
            no_errno = sd.probe_process_start(42)
            assert no_errno.state == "unknown"
            assert "unknown error" in (no_errno.error or "")

        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            return_value=fake_sysctl(0, 0, slot_backend._KINFO_PROC_SIZE + 8),
        ):
            oversized = sd.probe_process_start(42)
            assert oversized.state == "unknown"
            assert "size" in (oversized.error or "")

        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            return_value=fake_sysctl(0, 0, slot_backend._KINFO_PROC_SIZE, _kinfo_proc(pid=42)),
        ):
            alive = sd.probe_process_start(42)
            assert alive == sd.ProcessProbeResult(
                state="alive", started_at="Sat Jan 2 10:11:53 2027"
            )

        with patch(
            "splashdown.slot_backend._load_darwin_sysctl",
            side_effect=OSError("no libSystem"),
        ):
            load_err = sd.probe_process_start(42)
            assert load_err.state == "unknown"
            assert "no libSystem" in (load_err.error or "")

    with (
        patch("splashdown.slot_backend.sys.platform", "darwin"),
        patch("splashdown.slot_backend._darwin_abi_supported", return_value=False),
    ):
        abi_err = sd.probe_process_start(42)
        assert abi_err.state == "unknown"
        assert "ABI" in (abi_err.error or "")


def test_non_darwin_process_start_time_three_state() -> None:
    with patch("splashdown.slot_backend.sys.platform", "linux"):
        with patch(
            "splashdown.slot_backend.run_finite",
            return_value=_completed(0, "  Sat Jan  2 09:15:00 2027 \n"),
        ) as mock_run:
            started = sd.probe_process_start(42)
        assert started == sd.ProcessProbeResult(state="alive", started_at="Sat Jan 2 09:15:00 2027")
        assert mock_run.call_args.args[0] == ["ps", "-o", "lstart=", "-p", "42"]
        env = mock_run.call_args.kwargs["env"]
        assert env["LC_ALL"] == "C"
        assert env["TZ"] == "UTC"

        with patch("splashdown.slot_backend.run_finite", return_value=_completed(1, "", "")):
            assert sd.probe_process_start(99999) == sd.ProcessProbeResult(state="ended")
        with patch(
            "splashdown.slot_backend.run_finite",
            return_value=_completed(1, "", "permission denied"),
        ):
            res_err = sd.probe_process_start(99999)
            assert res_err.state == "unknown"
            assert "permission denied" in (res_err.error or "")
        with patch("splashdown.slot_backend.run_finite", return_value=_completed(1, "output", "")):
            assert sd.probe_process_start(99999).state == "unknown"
        with patch("splashdown.slot_backend.run_finite", return_value=_completed(2, "", "")):
            assert sd.probe_process_start(99999).state == "unknown"
        with patch("splashdown.slot_backend.run_finite", return_value=_completed(0, "   \n")):
            assert sd.probe_process_start(99999).state == "unknown"
        with patch("splashdown.slot_backend.run_finite", side_effect=OSError("no ps")):
            assert sd.probe_process_start(99999).state == "unknown"
        with patch(
            "splashdown.slot_backend.run_finite",
            side_effect=sd.DeviceError("process start-time lookup timed out"),
        ):
            assert sd.probe_process_start(99999).state == "unknown"


def test_probe_process_start_rejects_invalid_pid() -> None:
    assert sd.probe_process_start(0) == sd.ProcessProbeResult(state="ended")
    assert sd.probe_process_start(-5) == sd.ProcessProbeResult(state="ended")
    assert sd.probe_process_start(1 << 31) == sd.ProcessProbeResult(state="ended")
    assert sd.process_start_time(0) is None
    assert sd.process_start_time(-5) is None


def test_liveness_wrappers_preserve_three_states_and_legacy_lstart() -> None:
    with patch(
        "splashdown.slot_backend.probe_process_start",
        return_value=sd.ProcessProbeResult(state="alive", started_at="Sat Jan 2 09:15:00 2027"),
    ):
        assert sd.process_start_time(123) == "Sat Jan 2 09:15:00 2027"
        assert sd.probe_process_liveness(123, "Sat Jan  2 09:15:00 2027") == sd.ProcessProbeResult(
            state="alive", started_at="Sat Jan 2 09:15:00 2027"
        )
        assert sd.is_process_alive(123, "Sat Jan  2 09:15:00 2027") is True
        assert sd.probe_process_liveness(123, "Sat Jan 2 09:16:00 2027") == sd.ProcessProbeResult(
            state="ended"
        )
        assert sd.is_process_alive(123, "Sat Jan 2 09:16:00 2027") is False
        assert sd.is_process_alive(123, None) is False
        assert sd.is_process_alive(0, "Sat Jan 2 09:15:00 2027") is False

    with patch(
        "splashdown.slot_backend.probe_process_start",
        return_value=sd.ProcessProbeResult(state="ended"),
    ):
        assert sd.process_start_time(123) is None
        assert sd.is_process_alive(123, "Sat Jan 2 09:15:00 2027") is False

    unknown = sd.ProcessProbeResult(state="unknown", error="EPERM")
    with patch("splashdown.slot_backend.probe_process_start", return_value=unknown):
        assert sd.process_start_time(123) is None
        assert sd.probe_process_liveness(123, "Sat Jan 2 09:15:00 2027") == unknown
        assert sd.is_process_alive(123, "Sat Jan 2 09:15:00 2027") is None
