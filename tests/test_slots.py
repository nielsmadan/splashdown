from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

import splashdown as sd
from splashdown.completion import pool_completer


def _write_config(config_home: Path, text: str) -> Path:
    path = config_home / "splashdown" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _macos_config(config_home: Path, capacity: int = 2) -> Path:
    return _write_config(
        config_home,
        f"""
[pools.macos]
kind = "vm"
backend = "tart"
capacity = {capacity}
""",
    )


def _vm_probe(*vms: sd.VmInfo, ok: bool = True, error: str | None = None) -> sd.VmProbeResult:
    return sd.VmProbeResult(vms=tuple(vms), ok=ok, error=error)


def _alive(started: str = "start") -> sd.ProcessProbeResult:
    return sd.ProcessProbeResult(state="alive", started_at=started)


def _ended() -> sd.ProcessProbeResult:
    return sd.ProcessProbeResult(state="ended")


def _unknown(error: str = "EPERM") -> sd.ProcessProbeResult:
    return sd.ProcessProbeResult(state="unknown", error=error)


def _clock(start: datetime) -> tuple[list[datetime], object]:
    box = [start]

    def now() -> datetime:
        return box[0]

    return box, now


def test_global_config_parses_valid_vm_pool(tmp_path: Path) -> None:
    cfg = sd.GlobalConfig.parse(
        """
[pools.macos]
kind = "vm"
backend = "tart"
capacity = 2
""",
        tmp_path / "config.toml",
    )
    assert cfg.pools == {
        "macos": sd.PoolConfig(name="macos", kind="vm", backend="tart", capacity=2)
    }


@pytest.mark.parametrize(
    ("toml_text", "expected"),
    [
        ('[pools."1bad"]\nkind="vm"\nbackend="tart"\ncapacity=1\n', "invalid pool name"),
        ('[pools."macos\\n"]\nkind="vm"\nbackend="tart"\ncapacity=1\n', "invalid pool name"),
        ('[pools.macos]\nbackend="tart"\ncapacity=1\n', "missing field `kind`"),
        ('[pools.macos]\nkind="cpu"\ncapacity=1\n', "unknown value `cpu`"),
        ('[pools.macos]\nkind="vm"\nbackend="qemu"\ncapacity=1\n', "unknown value `qemu`"),
        ('[pools.macos]\nkind="vm"\ncapacity=1\n', "missing field `backend`"),
        ('[pools.macos]\nkind="vm"\nbackend="tart"\n', "missing field `capacity`"),
        ('[pools.macos]\nkind="vm"\nbackend="tart"\ncapacity=0\n', "positive integer"),
        ('[pools.macos]\nkind="vm"\nbackend="tart"\ncapacity=-2\n', "positive integer"),
        ('[pools.macos]\nkind="vm"\nbackend="tart"\ncapacity=true\n', "positive integer"),
        ('[pools.macos]\nkind="vm"\nbackend="tart"\ncapacity=1.5\n', "positive integer"),
        (
            '[pools.macos]\nkind="vm"\nbackend="tart"\ncapacity=1\nextra=1\n',
            "unknown field `extra`",
        ),
    ],
)
def test_global_config_rejects_invalid_pools(tmp_path: Path, toml_text: str, expected: str) -> None:
    with pytest.raises(ValueError, match=expected):
        sd.GlobalConfig.parse(toml_text, tmp_path / "config.toml")


def test_local_config_and_recipe_reject_pools(tmp_path: Path) -> None:
    text = '[pools.macos]\nkind="vm"\nbackend="tart"\ncapacity=2\n'
    with pytest.raises(ValueError, match="machine-wide section"):
        sd.LocalConfig.parse(text, tmp_path / "splashdown.local.toml")
    with pytest.raises(ValueError, match="machine-wide section"):
        sd.Recipe.parse(text, tmp_path / "splashdown.toml")


def test_claim_renew_release_lifecycle(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=2)
    state_dir = tmp_path / "state"
    t0 = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)
    _box, now_fn = _clock(t0)

    claimed = sd.claim_slot(
        "macos",
        holder="runner-1",
        checkout=str(tmp_path / "repo"),
        pid=os.getpid(),
        vm_name="vm-1",
        ttl=120,
        key="job-1",
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("Sat Jan 2 10:00:00 2027"),
        pid_alive_fn=lambda _p, _s: _alive(),
    )
    assert claimed.exit_code == 0
    assert claimed.data is not None
    claim_id = str(claimed.data["claim_id"])
    assert claimed.data["pool"] == "macos"
    assert claimed.data["kind"] == "vm"
    assert claimed.data["holder"] == "runner-1"
    assert claimed.data["vm_name"] == "vm-1"
    assert claimed.data["key"] == "job-1"
    assert claimed.data["owner_pid"] == os.getpid()
    assert claimed.data["owner_started_at"] == "Sat Jan 2 10:00:00 2027"
    assert claimed.data["expires_at"] == (t0 + timedelta(seconds=120)).isoformat()
    assert claimed.data["reused"] is False

    renewed = sd.renew_slot(
        claim_id,
        holder="runner-2",
        vm_name="vm-2",
        pid=999,
        ttl=300,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        pid_start_fn=lambda _: _alive("Sat Jan 2 10:01:00 2027"),
    )
    assert renewed.exit_code == 0
    assert renewed.data is not None
    assert renewed.data["holder"] == "runner-2"
    assert renewed.data["vm_name"] == "vm-2"
    assert renewed.data["owner_pid"] == 999
    assert renewed.data["owner_started_at"] == "Sat Jan 2 10:01:00 2027"
    assert renewed.data["expires_at"] == (t0 + timedelta(seconds=300)).isoformat()

    cleared = sd.renew_slot(claim_id, no_ttl=True, state_dir=state_dir)
    assert cleared.exit_code == 0
    assert cleared.data is not None
    assert cleared.data["expires_at"] is None

    released = sd.release_slot(claim_id, state_dir=state_dir)
    assert released.exit_code == 0
    assert released.data is not None
    assert released.data["released"] is True

    missing_renew = sd.renew_slot(claim_id, state_dir=state_dir)
    assert missing_renew.exit_code == 1
    assert missing_renew.error is not None
    assert missing_renew.error.code == "claim_not_found"

    missing_release = sd.release_slot(claim_id, state_dir=state_dir)
    assert missing_release.exit_code == 1
    assert missing_release.error is not None
    assert missing_release.error.code == "claim_not_found"


def test_claim_idempotency_key_and_pool_scoping(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path / "cfg",
        """
[pools.a]
kind = "vm"
backend = "tart"
capacity = 1

[pools.b]
kind = "vm"
backend = "tart"
capacity = 1
""",
    )
    state_dir = tmp_path / "state"
    kwargs = {
        "config_path": config_path,
        "state_dir": state_dir,
        "vm_probe_fn": lambda _: _vm_probe(),
        "pid_start_fn": lambda _: _alive("start"),
        "pid_alive_fn": lambda _p, _s: _alive(),
    }
    first = sd.claim_slot("a", key="same-key", **kwargs)  # type: ignore[arg-type]
    retry = sd.claim_slot("a", key="same-key", **kwargs)  # type: ignore[arg-type]
    busy = sd.claim_slot("a", key="other-key", **kwargs)  # type: ignore[arg-type]
    other_pool = sd.claim_slot("b", key="same-key", **kwargs)  # type: ignore[arg-type]

    assert first.data is not None and retry.data is not None and other_pool.data is not None
    assert retry.data["claim_id"] == first.data["claim_id"]
    assert retry.data["reused"] is True
    assert busy.exit_code == 2
    assert busy.error is not None and busy.error.code == "slot_busy"
    assert other_pool.exit_code == 0
    assert other_pool.data["claim_id"] != first.data["claim_id"]


def test_validation_errors(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state"

    unknown_pool = sd.claim_slot("nope", config_path=config_path, state_dir=state_dir)
    assert unknown_pool.exit_code == 1
    assert unknown_pool.error is not None and unknown_pool.error.code == "pool_not_found"

    bad_ttl = sd.claim_slot("macos", ttl=0, config_path=config_path, state_dir=state_dir)
    assert bad_ttl.exit_code == 2
    assert bad_ttl.error is not None and bad_ttl.error.code == "invalid_arguments"

    huge_ttl = sd.claim_slot(
        "macos", ttl=sd.MAX_SLOT_TTL_SECONDS + 1, config_path=config_path, state_dir=state_dir
    )
    assert huge_ttl.exit_code == 2

    bad_wait = sd.claim_slot(
        "macos", wait=float("nan"), config_path=config_path, state_dir=state_dir
    )
    assert bad_wait.exit_code == 2

    bad_tab = sd.claim_slot("macos", holder="a\tb", config_path=config_path, state_dir=state_dir)
    assert bad_tab.exit_code == 2

    dead_pid = sd.claim_slot(
        "macos",
        pid=999999,
        config_path=config_path,
        state_dir=state_dir,
        pid_start_fn=lambda _: _ended(),
    )
    assert dead_pid.exit_code == 2
    assert dead_pid.error is not None and dead_pid.error.code == "invalid_pid"

    probe_err_claim = sd.claim_slot(
        "macos",
        pid=42,
        config_path=config_path,
        state_dir=state_dir,
        pid_start_fn=lambda _: _unknown("sysctl EPERM"),
    )
    assert probe_err_claim.exit_code == 1
    assert probe_err_claim.error is not None
    assert probe_err_claim.error.code == "process_probe_failed"
    assert "sysctl EPERM" in probe_err_claim.error.message

    dead_renew = sd.renew_slot(
        "abc", pid=999999, state_dir=state_dir, pid_start_fn=lambda _: _ended()
    )
    assert dead_renew.exit_code == 2
    assert dead_renew.error is not None and dead_renew.error.code == "invalid_pid"

    probe_err_renew = sd.renew_slot(
        "abc", pid=42, state_dir=state_dir, pid_start_fn=lambda _: _unknown("sysctl EIO")
    )
    assert probe_err_renew.exit_code == 1
    assert probe_err_renew.error is not None
    assert probe_err_renew.error.code == "process_probe_failed"
    assert "sysctl EIO" in probe_err_renew.error.message

    mutual = sd.renew_slot("abc", ttl=10, no_ttl=True, state_dir=state_dir)
    assert mutual.exit_code == 2
    assert mutual.error is not None and mutual.error.code == "invalid_arguments"


def test_ttl_expiry_and_dead_owner_and_pid_reuse_reclaim(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state"
    t0 = datetime.now(UTC)
    box, now_fn = _clock(t0)

    first = sd.claim_slot(
        "macos",
        holder="ttl-holder",
        ttl=10,
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
    )
    assert first.exit_code == 0

    box[0] = t0 + timedelta(seconds=10)
    second = sd.claim_slot(
        "macos",
        holder="pid-holder",
        pid=1234,
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("start-old"),
    )
    assert second.exit_code == 0
    assert second.data is not None
    assert second.data["holder"] == "pid-holder"

    # Simulate PID reuse: same PID 1234 now reports a different start time.
    third = sd.claim_slot(
        "macos",
        holder="new-holder",
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=lambda _pid, started: _alive() if started == "start-new" else _ended(),
    )
    assert third.exit_code == 0
    assert third.data is not None
    assert third.data["holder"] == "new-holder"


def test_stale_claim_with_running_vm_stays_occupied_until_vm_stops(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state"
    t0 = datetime.now(UTC)
    box, now_fn = _clock(t0)

    first = sd.claim_slot(
        "macos",
        holder="worker",
        pid=500,
        vm_name="vm-stuck",
        ttl=10,
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("start-500"),
    )
    assert first.exit_code == 0

    def running_probe(_backend: str | None) -> sd.VmProbeResult:
        return _vm_probe(sd.VmInfo("vm-stuck", "local", "running", True))

    def stopped_probe(_backend: str | None) -> sd.VmProbeResult:
        return _vm_probe(sd.VmInfo("vm-stuck", "local", "stopped", False))

    # Case 1: owner dead, VM still running.
    listed_dead = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=running_probe,
        pid_alive_fn=lambda _p, _s: _ended(),
    )
    assert listed_dead.data is not None
    pool = listed_dead.data["pools"][0]
    assert isinstance(pool, dict)
    assert pool["active"] == 0
    assert pool["occupied"] == 1
    assert pool["free"] == 0
    assert pool["claims"][0]["stale"] is True
    assert pool["claims"][0]["stale_reason"] == "owner_dead_vm_running"

    blocked = sd.claim_slot(
        "macos",
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=running_probe,
        pid_alive_fn=lambda _p, _s: _ended(),
    )
    assert blocked.exit_code == 2
    assert blocked.error is not None and blocked.error.code == "slot_busy"
    assert (
        sd.gc_slots(
            config_path=config_path,
            state_dir=state_dir,
            now_fn=now_fn,  # type: ignore[arg-type]
            vm_probe_fn=running_probe,
            pid_alive_fn=lambda _p, _s: _ended(),
        )
        == 0
    )

    # Case 2: owner alive, TTL expired, VM still running.
    box[0] = t0 + timedelta(seconds=30)
    listed_ttl = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=running_probe,
        pid_alive_fn=lambda _p, _s: _alive(),
    )
    assert listed_ttl.data is not None
    ttl_claim = listed_ttl.data["pools"][0]["claims"][0]  # type: ignore[index]
    assert ttl_claim["stale"] is True
    assert ttl_claim["stale_reason"] == "ttl_expired_vm_running"

    # Once VM stops, gc reclaims it cleanly.
    assert (
        sd.gc_slots(
            config_path=config_path,
            state_dir=state_dir,
            now_fn=now_fn,  # type: ignore[arg-type]
            vm_probe_fn=stopped_probe,
            pid_alive_fn=lambda _p, _s: _alive(),
        )
        == 1
    )
    after = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=stopped_probe,
        pid_alive_fn=lambda _p, _s: _alive(),
    )
    assert after.data is not None
    assert after.data["pools"][0]["occupied"] == 0  # type: ignore[index]
    assert after.data["pools"][0]["free"] == 1  # type: ignore[index]


def test_untracked_running_vms_and_oci_exclusion(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=2)
    state_dir = tmp_path / "state"

    def probe(_backend: str | None) -> sd.VmProbeResult:
        return _vm_probe(
            sd.VmInfo("untracked-live", "local", "running", True),
            sd.VmInfo("stopped-local", "local", "stopped", False),
            sd.VmInfo("ghcr.io/cirruslabs/macos-base:latest", "OCI", "stopped", False),
        )

    listed = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=probe,
    )
    assert listed.data is not None
    pool = listed.data["pools"][0]
    assert isinstance(pool, dict)
    assert pool["occupied"] == 1
    assert pool["free"] == 1
    assert pool["untracked_vms"] == [{"name": "untracked-live", "state": "running"}]

    c1 = sd.claim_slot(
        "macos",
        vm_name="managed-1",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=probe,
    )
    c2 = sd.claim_slot(
        "macos",
        vm_name="managed-2",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=probe,
    )
    assert c1.exit_code == 0
    assert c2.exit_code == 2
    assert c2.error is not None and c2.error.code == "slot_busy"


def test_list_is_strictly_read_only_and_degrades_on_tart_failure(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=2)
    missing_state_dir = tmp_path / "does-not-exist"
    res = sd.list_slots(
        config_path=config_path,
        state_dir=missing_state_dir,
        vm_probe_fn=lambda _: _vm_probe(ok=False, error="tart unavailable"),
    )
    assert res.exit_code == 0
    assert res.status == "success"
    assert not missing_state_dir.exists()
    assert len(res.warnings) == 1
    assert res.warnings[0].code == "vm_probe_failed"
    assert res.data is not None
    assert res.data["pools"][0]["vm_probe_ok"] is False  # type: ignore[index]

    # Create a dead claim with no VM and verify list does not rewrite or lock anything.
    state_dir = tmp_path / "state"
    sd.claim_slot(
        "macos",
        pid=1234,
        vm_name="vm-x",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("start-1234"),
    )
    claim_file = state_dir / "slot-claims.tsv"
    before_bytes = claim_file.read_bytes()
    before_mtime = claim_file.stat().st_mtime_ns
    listed = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(ok=False, error="tart crashed"),
        pid_alive_fn=lambda _p, _s: _ended(),
    )
    assert claim_file.read_bytes() == before_bytes
    assert claim_file.stat().st_mtime_ns == before_mtime
    assert listed.data is not None
    claim_entry = listed.data["pools"][0]["claims"][0]  # type: ignore[index]
    assert claim_entry["vm_state"] == "unknown"
    assert claim_entry["stale"] is True
    assert claim_entry["stale_reason"] == "owner_dead_vm_unknown"


def test_claim_does_not_reclaim_vm_claim_when_probe_fails(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state"
    sd.claim_slot(
        "macos",
        pid=100,
        vm_name="vm-maybe-running",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("start-100"),
    )
    blocked = sd.claim_slot(
        "macos",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(ok=False, error="tart down"),
        pid_alive_fn=lambda _p, _s: _ended(),
    )
    assert blocked.exit_code == 2
    assert blocked.error is not None and blocked.error.code == "slot_busy"
    assert blocked.warnings and blocked.warnings[0].code == "vm_probe_failed"


def test_fifo_wait_precedence_and_timeout_and_dead_waiter_prune(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state"
    holder = sd.claim_slot(
        "macos",
        holder="initial",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(),
    )
    assert holder.data is not None
    initial_id = str(holder.data["claim_id"])

    order: list[str] = []
    results: dict[str, sd.CommandResult] = {}

    def waiter(name: str) -> None:
        res = sd.claim_slot(
            "macos",
            holder=name,
            wait=5.0,
            poll_interval=0.02,
            config_path=config_path,
            state_dir=state_dir,
            vm_probe_fn=lambda _: _vm_probe(),
            pid_start_fn=lambda _: _alive("proc-start"),
            pid_alive_fn=lambda _p, _s: _alive(),
        )
        results[name] = res
        if res.exit_code == 0:
            order.append(name)

    t1 = threading.Thread(target=waiter, args=("w1",))
    t2 = threading.Thread(target=waiter, args=("w2",))
    t1.start()
    while True:
        snap = sd.list_slots(
            config_path=config_path,
            state_dir=state_dir,
            vm_probe_fn=lambda _: _vm_probe(),
            pid_alive_fn=lambda _p, _s: _alive(),
        )
        if snap.data and snap.data["pools"][0]["waiters"]:  # type: ignore[index]
            break
        time.sleep(0.01)
    t2.start()
    while True:
        snap = sd.list_slots(
            config_path=config_path,
            state_dir=state_dir,
            vm_probe_fn=lambda _: _vm_probe(),
            pid_alive_fn=lambda _p, _s: _alive(),
        )
        if snap.data and len(snap.data["pools"][0]["waiters"]) == 2:  # type: ignore[index]
            break
        time.sleep(0.01)

    # Release initial slot: a non-blocking claim must NOT jump ahead of w1/w2.
    assert sd.release_slot(initial_id, state_dir=state_dir).exit_code == 0
    jumper = sd.claim_slot(
        "macos",
        holder="jumper",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=lambda _p, _s: _alive(),
    )
    assert jumper.exit_code == 2
    assert jumper.error is not None and jumper.error.code == "slot_busy"

    deadline = time.time() + 2.0
    while "w1" not in order and time.time() < deadline:
        time.sleep(0.01)
    assert order == ["w1"]
    assert results["w1"].data is not None
    assert sd.release_slot(str(results["w1"].data["claim_id"]), state_dir=state_dir).exit_code == 0

    t1.join(timeout=2)
    t2.join(timeout=2)
    assert order == ["w1", "w2"]
    assert results["w2"].data is not None
    assert sd.release_slot(str(results["w2"].data["claim_id"]), state_dir=state_dir).exit_code == 0

    # Timeout cleans up waiter state.
    busy_again = sd.claim_slot(
        "macos", config_path=config_path, state_dir=state_dir, vm_probe_fn=lambda _: _vm_probe()
    )
    assert busy_again.exit_code == 0
    timed_out = sd.claim_slot(
        "macos",
        wait=0.05,
        poll_interval=0.01,
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("proc-start"),
        pid_alive_fn=lambda _p, _s: _alive(),
    )
    assert timed_out.exit_code == 2
    assert timed_out.error is not None and timed_out.error.code == "wait_timeout"
    after = sd.list_slots(
        config_path=config_path, state_dir=state_dir, vm_probe_fn=lambda _: _vm_probe()
    )
    assert after.data is not None
    assert after.data["pools"][0]["waiters"] == []  # type: ignore[index]


def test_wait_cleanup_on_keyboard_interrupt_and_dead_waiter_pruned(tmp_path: Path) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state"
    holder = sd.claim_slot(
        "macos", config_path=config_path, state_dir=state_dir, vm_probe_fn=lambda _: _vm_probe()
    )
    assert holder.data is not None

    with patch("splashdown.slots.time.sleep", side_effect=KeyboardInterrupt):
        interrupted = sd.claim_slot(
            "macos",
            wait=5.0,
            config_path=config_path,
            state_dir=state_dir,
            vm_probe_fn=lambda _: _vm_probe(),
            pid_start_fn=lambda _: _alive("s"),
            pid_alive_fn=lambda _p, _s: _alive(),
        )
    assert interrupted.exit_code == 130
    after = sd.list_slots(
        config_path=config_path, state_dir=state_dir, vm_probe_fn=lambda _: _vm_probe()
    )
    assert after.data is not None
    assert after.data["pools"][0]["waiters"] == []  # type: ignore[index]

    # Inject a dead waiter row and confirm non-blocking claim prunes it and acquires after release.
    sd.release_slot(str(holder.data["claim_id"]), state_dir=state_dir)
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    now_iso = datetime.now(UTC).isoformat()
    (state_dir / "slot-waiters.tsv").write_text(
        f"deadw\tmacos\tghost\t/tmp\t999999\told-start\t{now_iso}\t{future}\t1\n",
        encoding="utf-8",
    )
    acquired = sd.claim_slot(
        "macos",
        config_path=config_path,
        state_dir=state_dir,
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=lambda _p, _s: _ended(),
    )
    assert acquired.exit_code == 0


def test_cli_end_to_end_with_fake_tart_shim_and_gc_and_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_home = tmp_path / "xdg_config"
    state_home = tmp_path / "xdg_state"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _macos_config(cfg_home, capacity=2)

    shim = bin_dir / "tart"
    shim.write_text(
        f"""#!{sys.executable}
import json
print(json.dumps([
    {{"Name": "oci-base", "Source": "OCI", "State": "stopped", "Running": False}},
    {{"Name": "stray-vm", "Source": "local", "State": "running", "Running": True}},
]))
""",
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    # Strictly read-only list before any state directory exists.
    assert sd.main(["slot", "list", "--format", "json"]) == 0
    assert not (state_home / "splashdown").exists()
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "success"
    assert out["data"]["pools"][0]["occupied"] == 1
    assert out["data"]["pools"][0]["free"] == 1
    assert out["data"]["pools"][0]["untracked_vms"] == [{"name": "stray-vm", "state": "running"}]

    # Completion offers configured pool names.
    import argparse

    assert pool_completer("m", argparse.Namespace()) == ["macos"]

    # Claim via CLI (does not touch ports.tsv).
    assert sd.main(["slot", "claim", "macos", "--holder", "cli-test", "--format", "json"]) == 0
    assert not (state_home / "splashdown" / "ports.tsv").exists()
    claimed_payload = json.loads(capsys.readouterr().out)
    claim_id = claimed_payload["data"]["claim_id"]

    # Busy on second claim because stray-vm occupies 1 of 2 slots.
    assert sd.main(["slot", "claim", "macos", "--format", "json"]) == 2
    busy_payload = json.loads(capsys.readouterr().out)
    assert busy_payload["error"]["code"] == "slot_busy"

    # Text list renders cleanly.
    assert sd.main(["slot", "list", "macos"]) == 0
    text_out = capsys.readouterr().out
    assert "macos [vm (tart)]:" in text_out
    assert "stray-vm" in text_out

    # Renew & release via CLI.
    assert (
        sd.main(["slot", "renew", claim_id, "--vm", "my-vm", "--no-ttl", "--format", "json"]) == 0
    )
    renewed_payload = json.loads(capsys.readouterr().out)
    assert renewed_payload["data"]["vm_name"] == "my-vm"

    assert sd.main(["slot", "release", claim_id, "--format", "json"]) == 0
    released_payload = json.loads(capsys.readouterr().out)
    assert released_payload["data"]["released"] is True

    # Expired claim reclaimed by `splash gc`.
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert sd.main(["slot", "claim", "macos", "--pid", str(proc.pid), "--format", "json"]) == 0
        capsys.readouterr()
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    reg = sd.Registry(
        port_file=state_home / "splashdown" / "ports.tsv",
        kv_file=state_home / "splashdown" / "kv.tsv",
        device_file=state_home / "splashdown" / "devices.tsv",
        claim_file=state_home / "splashdown" / "claims.tsv",
        claim_notice_file=state_home / "splashdown" / "claim-notices.tsv",
    )
    assert sd.cmd_gc(reg) == 0
    assert "reclaimed 1 slot claim(s)" in capsys.readouterr().err


def test_review_fix_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state"
    t0 = datetime.now(UTC)
    box, now_fn = _clock(t0)

    # --wait fails fast when current process start time cannot be determined.
    probe_fail = sd.claim_slot(
        "macos",
        wait=1.0,
        config_path=config_path,
        state_dir=state_dir,
        pid_start_fn=lambda _: _unknown("sysctl EPERM"),
    )
    assert probe_fail.exit_code == 1
    assert probe_fail.error is not None and probe_fail.error.code == "process_probe_failed"
    assert "sysctl EPERM" in probe_fail.error.message

    # Waiter expiring right as a slot frees returns wait_timeout instead of IndexError.
    from splashdown.slots import _claim_slot_once, _WaiterState

    waiter_state = _WaiterState(waiter_id="w-expired", deadline=t0)
    pool = sd.PoolConfig(name="macos", kind="vm", backend="tart", capacity=1)
    res, _warnings = _claim_slot_once(
        state_dir=state_dir,
        pool=pool,
        pools={"macos": pool},
        holder="late",
        checkout=None,
        key=None,
        owner_pid=None,
        owner_started_at=None,
        vm_name=None,
        ttl=None,
        wait_timeout=0.1,
        waiter_state=waiter_state,
        my_pid=os.getpid(),
        my_started_at="start",
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=lambda _p, _s: _alive(),
    )
    assert res is not None and res.exit_code == 2
    assert res.error is not None and res.error.code == "wait_timeout"
    assert waiter_state.waiter_id is None

    # Invalid config.toml causes gc_slots to skip VM-attached claims conservatively.
    sd.claim_slot(
        "macos",
        pid=1234,
        vm_name="vm-1",
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("start-1234"),
    )
    bad_cfg = tmp_path / "bad_config.toml"
    bad_cfg.write_text("[pools.macos\n", encoding="utf-8")
    box[0] = t0 + timedelta(seconds=10)
    assert (
        sd.gc_slots(
            config_path=bad_cfg,
            state_dir=state_dir,
            now_fn=now_fn,  # type: ignore[arg-type]
            vm_probe_fn=lambda _: _vm_probe(),
            pid_alive_fn=lambda _p, _s: _ended(),
        )
        == 0
    )

    # Malformed slot-claims.tsv fails loudly on mutation instead of overwriting.
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "slot-claims.tsv").write_text("bad\trow\n", encoding="utf-8")
    corrupt_res = sd.claim_slot(
        "macos",
        config_path=config_path,
        state_dir=corrupt_dir,
        vm_probe_fn=lambda _: _vm_probe(),
    )
    assert corrupt_res.exit_code == 1
    assert corrupt_res.error is not None and corrupt_res.error.code == "registry_read_error"
    assert (corrupt_dir / "slot-claims.tsv").read_text(encoding="utf-8") == "bad\trow\n"

    # CLI _dispatch_slot emits io_error on OSError.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    with patch("splashdown.slots.release_slot", side_effect=OSError("disk full")):
        assert sd.main(["slot", "release", "abc", "--format", "json"]) == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["error"]["code"] == "io_error"
    assert "disk full" in err_payload["error"]["message"]


def test_unknown_owner_liveness_keeps_unexpired_claim_held_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _macos_config(tmp_path / "cfg", capacity=1)
    state_dir = tmp_path / "state" / "splashdown"
    t0 = datetime.now(UTC)
    box, now_fn = _clock(t0)

    claimed = sd.claim_slot(
        "macos",
        holder="active-worker",
        pid=500,
        vm_name="vm-1",
        ttl=60,
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_start_fn=lambda _: _alive("Sat Jan 2 10:00:00 2027"),
    )
    assert claimed.exit_code == 0

    stopped_vm = lambda _b: _vm_probe(sd.VmInfo("vm-1", "local", "stopped", False))  # noqa: E731
    running_vm = lambda _b: _vm_probe(sd.VmInfo("vm-1", "local", "running", True))  # noqa: E731
    failed_vm = lambda _b: _vm_probe(ok=False, error="tart down")  # noqa: E731
    probe_unknown = lambda _p, _s: _unknown("sysctl EPERM")  # noqa: E731

    # Unexpired claim with unknown owner liveness stays held in list, claim, and gc.
    listed = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=stopped_vm,
        pid_alive_fn=probe_unknown,
    )
    assert listed.exit_code == 0
    assert listed.warnings and listed.warnings[0].code == "process_probe_failed"
    assert "sysctl EPERM" in listed.warnings[0].message
    assert listed.data is not None
    pool = listed.data["pools"][0]
    assert isinstance(pool, dict)
    assert pool["active"] == 1
    assert pool["occupied"] == 1
    assert pool["free"] == 0
    claim_entry = pool["claims"][0]
    assert claim_entry["owner_alive"] is None
    assert claim_entry["stale"] is False
    assert claim_entry["stale_reason"] is None

    # Text output renders owner_alive=None as unknown and emits warning to stderr.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    with (
        patch("splashdown.slot_backend.probe_process_start", return_value=_unknown("sysctl EPERM")),
        patch("splashdown.slot_backend.list_tart_vms", return_value=stopped_vm(None)),
    ):
        assert sd.main(["slot", "list", "macos"]) == 0
    captured = capsys.readouterr()
    assert "pid=500(unknown)" in captured.out
    assert "warning: process 500 probe failed: sysctl EPERM" in captured.err

    blocked = sd.claim_slot(
        "macos",
        holder="intruder",
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=stopped_vm,
        pid_alive_fn=probe_unknown,
    )
    assert blocked.exit_code == 2
    assert blocked.error is not None and blocked.error.code == "slot_busy"
    assert blocked.warnings and blocked.warnings[0].code == "process_probe_failed"

    assert (
        sd.gc_slots(
            config_path=config_path,
            state_dir=state_dir,
            now_fn=now_fn,  # type: ignore[arg-type]
            vm_probe_fn=stopped_vm,
            pid_alive_fn=probe_unknown,
        )
        == 0
    )

    # Once TTL expires, unknown owner liveness still follows ttl_expired rules.
    box[0] = t0 + timedelta(seconds=60)
    listed_expired_running = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=running_vm,
        pid_alive_fn=probe_unknown,
    )
    assert listed_expired_running.warnings
    assert listed_expired_running.data is not None
    exp_running = listed_expired_running.data["pools"][0]["claims"][0]  # type: ignore[index]
    assert exp_running["owner_alive"] is None
    assert exp_running["stale"] is True
    assert exp_running["stale_reason"] == "ttl_expired_vm_running"

    listed_expired_vm_unknown = sd.list_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=failed_vm,
        pid_alive_fn=probe_unknown,
    )
    assert listed_expired_vm_unknown.data is not None
    exp_unknown = listed_expired_vm_unknown.data["pools"][0]["claims"][0]  # type: ignore[index]
    assert exp_unknown["owner_alive"] is None
    assert exp_unknown["stale"] is True
    assert exp_unknown["stale_reason"] == "ttl_expired_vm_unknown"

    assert (
        sd.gc_slots(
            config_path=config_path,
            state_dir=state_dir,
            now_fn=now_fn,  # type: ignore[arg-type]
            vm_probe_fn=stopped_vm,
            pid_alive_fn=probe_unknown,
        )
        == 1
    )


def test_unknown_owner_non_vm_claim_stays_held_until_ttl() -> None:
    t0 = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)
    claim = sd.SlotClaim(
        claim_id="c1",
        pool="macos",
        kind="cpu",
        holder="worker",
        checkout=None,
        claimed_at=t0.isoformat(),
        expires_at=(t0 + timedelta(seconds=60)).isoformat(),
        key=None,
        owner_pid=777,
        owner_started_at="Sat Jan 2 10:00:00 2027",
        vm_name=None,
    )
    from splashdown.slots import _evaluate_claim

    held = _evaluate_claim(
        claim,
        vm_probe=None,
        now=t0,
        pid_alive_fn=lambda _p, _s: _unknown("EIO"),
    )
    assert held.owner_alive is None
    assert held.stale is False
    assert held.stale_reason is None
    assert held.reclaimable is False

    expired = _evaluate_claim(
        claim,
        vm_probe=None,
        now=t0 + timedelta(seconds=60),
        pid_alive_fn=lambda _p, _s: _unknown("EIO"),
    )
    assert expired.owner_alive is None
    assert expired.stale is True
    assert expired.stale_reason == "ttl_expired"
    assert expired.reclaimable is True


def test_unknown_waiter_is_kept_until_deadline_and_list_scopes_waiter_probes(
    tmp_path: Path,
) -> None:
    config_path = _write_config(
        tmp_path / "cfg",
        """
[pools.a]
kind = "vm"
backend = "tart"
capacity = 1

[pools.b]
kind = "vm"
backend = "tart"
capacity = 1
""",
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    t0 = datetime.now(UTC)
    box, now_fn = _clock(t0)
    future = (t0 + timedelta(seconds=60)).isoformat()
    (state_dir / "slot-waiters.tsv").write_text(
        f"wa\ta\twaiter-a\t/tmp\t111\tstart-a\t{t0.isoformat()}\t{future}\t1\n"
        f"wb\tb\twaiter-b\t/tmp\t222\tstart-b\t{t0.isoformat()}\t{future}\t2\n",
        encoding="utf-8",
    )

    probed_pids: list[int] = []

    def probe_unknown(pid: int, _started: str | None) -> sd.ProcessProbeResult:
        probed_pids.append(pid)
        return _unknown("sysctl EPERM")

    listed_a = sd.list_slots(
        "a",
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=probe_unknown,
    )
    assert probed_pids == [111]
    assert listed_a.warnings and listed_a.warnings[0].code == "process_probe_failed"
    assert listed_a.data is not None
    assert len(listed_a.data["pools"][0]["waiters"]) == 1  # type: ignore[index]

    # Non-blocking claim on pool a must respect the unknown-liveness waiter without probing pool b.
    probed_pids.clear()
    blocked = sd.claim_slot(
        "a",
        holder="jumper",
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=probe_unknown,
    )
    assert probed_pids == [111]
    assert blocked.exit_code == 2
    assert blocked.error is not None and blocked.error.code == "slot_busy"
    assert blocked.warnings and blocked.warnings[0].code == "process_probe_failed"

    # gc keeps unknown waiters before deadline.
    sd.gc_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=probe_unknown,
    )
    assert "wa\ta\t" in (state_dir / "slot-waiters.tsv").read_text(encoding="utf-8")

    # Once deadline passes, waiter is pruned even when probe is unknown.
    box[0] = t0 + timedelta(seconds=60)
    sd.gc_slots(
        config_path=config_path,
        state_dir=state_dir,
        now_fn=now_fn,  # type: ignore[arg-type]
        vm_probe_fn=lambda _: _vm_probe(),
        pid_alive_fn=probe_unknown,
    )
    assert (state_dir / "slot-waiters.tsv").read_text(encoding="utf-8") == ""
