from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import splashdown as sd


def _completed(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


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


def test_process_start_time_queries_only_lstart_and_normalizes() -> None:
    with patch(
        "splashdown.slot_backend.run_finite",
        return_value=_completed(0, "  Sat Jan  2 09:15:00 2027 \n"),
    ) as mock_run:
        started = sd.process_start_time(42)
    assert started == "Sat Jan 2 09:15:00 2027"
    assert mock_run.call_args.args[0] == ["ps", "-o", "lstart=", "-p", "42"]
    env = mock_run.call_args.kwargs["env"]
    assert env["LC_ALL"] == "C"
    assert env["TZ"] == "UTC"


def test_process_start_time_rejects_invalid_or_missing_pid() -> None:
    assert sd.process_start_time(0) is None
    assert sd.process_start_time(-5) is None
    with patch("splashdown.slot_backend.run_finite", return_value=_completed(1, "")):
        assert sd.process_start_time(99999) is None
    with patch("splashdown.slot_backend.run_finite", return_value=_completed(0, "   \n")):
        assert sd.process_start_time(99999) is None
    with patch("splashdown.slot_backend.run_finite", side_effect=OSError("no ps")):
        assert sd.process_start_time(99999) is None


def test_is_process_alive_verifies_start_time_for_pid_reuse() -> None:
    with patch(
        "splashdown.slot_backend.process_start_time", return_value="Sat Jan 2 09:15:00 2027"
    ):
        assert sd.is_process_alive(123, "Sat Jan  2 09:15:00 2027") is True
        assert sd.is_process_alive(123, "Sat Jan 2 09:16:00 2027") is False
        assert sd.is_process_alive(123, None) is False
        assert sd.is_process_alive(0, "Sat Jan 2 09:15:00 2027") is False
    with patch("splashdown.slot_backend.process_start_time", return_value=None):
        assert sd.is_process_alive(123, "Sat Jan 2 09:15:00 2027") is False
