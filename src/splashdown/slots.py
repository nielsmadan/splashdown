from __future__ import annotations

import fcntl
import math
import os
import signal
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType

from .constants import MAX_SLOT_TTL_SECONDS, split_lines, state_directory
from .errors import ApplicationError, UsageError
from .recipe import GlobalConfig, PoolConfig, _global_config_path
from .registry import _TSV_FORBIDDEN, _atomic_write, _snapshot_rows, _tsv_field
from .results import CommandResult, Diagnostic, JsonObject, JsonValue
from .slot_backend import probe_pool_vms, probe_process_liveness, probe_process_start
from .slot_types import ProcessProbeResult, SlotClaim, SlotWaiter, VmProbeResult

_CLAIM_ROW_FIELDS = 11
_WAITER_ROW_FIELDS = 9
_WAIT_POLL_SECONDS = 0.05

_CLAIM_FIELD_NAMES = (
    "claim_id",
    "pool",
    "kind",
    "holder",
    "checkout",
    "claimed_at",
    "expires_at",
    "key",
    "owner_pid",
    "owner_started_at",
    "vm_name",
)
_WAITER_FIELD_NAMES = (
    "waiter_id",
    "pool",
    "holder",
    "checkout",
    "pid",
    "started_at",
    "since",
    "deadline",
    "seq",
)

NowFn = Callable[[], datetime]
VmProbeFn = Callable[[str | None], VmProbeResult]
PidAliveFn = Callable[[int, str | None], ProcessProbeResult]
PidStartFn = Callable[[int], ProcessProbeResult]


class _WaitInterrupted(KeyboardInterrupt):
    pass


@dataclass
class _WaiterState:
    waiter_id: str | None = None
    deadline: datetime | None = None


@dataclass(frozen=True)
class EvaluatedClaim:
    claim: SlotClaim
    owner_alive: bool | None
    vm_state: str | None
    stale: bool
    stale_reason: str | None
    reclaimable: bool

    def to_dict(self) -> JsonObject:
        payload = self.claim.to_dict()
        payload["owner_alive"] = self.owner_alive
        payload["vm_state"] = self.vm_state
        payload["stale"] = self.stale
        payload["stale_reason"] = self.stale_reason
        return payload


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _slot_paths(state_dir: Path) -> tuple[Path, Path, Path]:
    claim_file = state_dir / "slot-claims.tsv"
    waiter_file = state_dir / "slot-waiters.tsv"
    lock_file = claim_file.with_suffix(claim_file.suffix + ".lock")
    return claim_file, waiter_file, lock_file


@contextmanager
def _slots_lock(state_dir: Path) -> Iterator[tuple[Path, Path]]:
    state_dir.mkdir(parents=True, exist_ok=True)
    claim_file, waiter_file, lock_file = _slot_paths(state_dir)
    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield claim_file, waiter_file
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _decode_opt(value: str) -> str | None:
    return value or None


def _decode_opt_int(value: str) -> int | None:
    if not value:
        return None
    return int(value)


def _decode_claim_row(fields: Sequence[str]) -> SlotClaim | None:
    if len(fields) != _CLAIM_ROW_FIELDS:
        return None
    (
        claim_id,
        pool,
        kind,
        holder,
        checkout,
        claimed_at,
        expires_at,
        key,
        owner_pid,
        owner_started_at,
        vm_name,
    ) = fields
    if not claim_id or not pool or not kind or _parse_iso(claimed_at) is None:
        return None
    if expires_at and _parse_iso(expires_at) is None:
        return None
    try:
        pid = _decode_opt_int(owner_pid)
    except ValueError:
        return None
    if pid is not None and pid <= 0:
        return None
    return SlotClaim(
        claim_id=claim_id,
        pool=pool,
        kind=kind,
        holder=_decode_opt(holder),
        checkout=_decode_opt(checkout),
        claimed_at=claimed_at,
        expires_at=_decode_opt(expires_at),
        key=_decode_opt(key),
        owner_pid=pid,
        owner_started_at=_decode_opt(owner_started_at),
        vm_name=_decode_opt(vm_name),
    )


def _encode_claim_row(row: SlotClaim) -> str:
    values = (
        row.claim_id,
        row.pool,
        row.kind,
        row.holder or "",
        row.checkout or "",
        row.claimed_at,
        row.expires_at or "",
        row.key or "",
        str(row.owner_pid) if row.owner_pid is not None else "",
        row.owner_started_at or "",
        row.vm_name or "",
    )
    return "\t".join(
        _tsv_field(value, what=f"slot claim {name}")
        for name, value in zip(_CLAIM_FIELD_NAMES, values, strict=True)
    )


def _decode_waiter_row(fields: Sequence[str]) -> SlotWaiter | None:
    if len(fields) != _WAITER_ROW_FIELDS:
        return None
    waiter_id, pool, holder, checkout, pid_raw, started_at, since, deadline, seq_raw = fields
    if not waiter_id or not pool or _parse_iso(since) is None or _parse_iso(deadline) is None:
        return None
    try:
        pid = int(pid_raw)
        seq = int(seq_raw)
    except ValueError:
        return None
    if pid <= 0 or seq < 0:
        return None
    return SlotWaiter(
        waiter_id=waiter_id,
        pool=pool,
        holder=_decode_opt(holder),
        checkout=_decode_opt(checkout),
        pid=pid,
        started_at=_decode_opt(started_at),
        since=since,
        deadline=deadline,
        seq=seq,
    )


def _encode_waiter_row(row: SlotWaiter) -> str:
    values = (
        row.waiter_id,
        row.pool,
        row.holder or "",
        row.checkout or "",
        str(row.pid),
        row.started_at or "",
        row.since,
        row.deadline,
        str(row.seq),
    )
    return "\t".join(
        _tsv_field(value, what=f"slot waiter {name}")
        for name, value in zip(_WAITER_FIELD_NAMES, values, strict=True)
    )


def _parse_claim_lines(path: Path, text: str) -> list[SlotClaim]:
    out: list[SlotClaim] = []
    for number, line in enumerate(split_lines(text), 1):
        if not line:
            continue
        fields = line.split("\t")
        if len(fields) != _CLAIM_ROW_FIELDS or any(
            char in field for field in fields for char in _TSV_FORBIDDEN
        ):
            raise ApplicationError(
                f"Malformed registry row: {path}:{number}",
                exit_code=1,
                code="registry_read_error",
            )
        row = _decode_claim_row(fields)
        if row is None:
            raise ApplicationError(
                f"Malformed registry row: {path}:{number}",
                exit_code=1,
                code="registry_read_error",
            )
        out.append(row)
    return out


def _parse_waiter_lines(path: Path, text: str) -> list[SlotWaiter]:
    out: list[SlotWaiter] = []
    for number, line in enumerate(split_lines(text), 1):
        if not line:
            continue
        fields = line.split("\t")
        if len(fields) != _WAITER_ROW_FIELDS or any(
            char in field for field in fields for char in _TSV_FORBIDDEN
        ):
            raise ApplicationError(
                f"Malformed registry row: {path}:{number}",
                exit_code=1,
                code="registry_read_error",
            )
        row = _decode_waiter_row(fields)
        if row is None:
            raise ApplicationError(
                f"Malformed registry row: {path}:{number}",
                exit_code=1,
                code="registry_read_error",
            )
        out.append(row)
    return out


def _read_claims_unlocked(path: Path) -> list[SlotClaim]:
    if not path.exists():
        return []
    return _parse_claim_lines(path, path.read_text(encoding="utf-8"))


def _write_claims_unlocked(path: Path, rows: Sequence[SlotClaim]) -> None:
    lines = [_encode_claim_row(row) for row in rows]
    _atomic_write(path, "\n".join(lines) + ("\n" if lines else ""))


def _read_waiters_unlocked(path: Path) -> list[SlotWaiter]:
    if not path.exists():
        return []
    return _parse_waiter_lines(path, path.read_text(encoding="utf-8"))


def _write_waiters_unlocked(path: Path, rows: Sequence[SlotWaiter]) -> None:
    lines = [_encode_waiter_row(row) for row in rows]
    _atomic_write(path, "\n".join(lines) + ("\n" if lines else ""))


def _read_snapshot(
    state_dir: Path,
) -> tuple[list[SlotClaim], list[SlotWaiter], tuple[Diagnostic, ...]]:
    claim_file, waiter_file, _lock = _slot_paths(state_dir)
    diagnostics: list[Diagnostic] = []
    claims: list[SlotClaim] = []
    for number, fields in _snapshot_rows(claim_file, _CLAIM_ROW_FIELDS, diagnostics):
        row = _decode_claim_row(fields)
        if row is None:
            diagnostics.append(
                Diagnostic("registry_read_error", f"Malformed registry row: {claim_file}:{number}")
            )
        else:
            claims.append(row)
    waiters: list[SlotWaiter] = []
    for number, fields in _snapshot_rows(waiter_file, _WAITER_ROW_FIELDS, diagnostics):
        waiter = _decode_waiter_row(fields)
        if waiter is None:
            diagnostics.append(
                Diagnostic("registry_read_error", f"Malformed registry row: {waiter_file}:{number}")
            )
        else:
            waiters.append(waiter)
    return claims, waiters, tuple(diagnostics)


def _validate_optional_text(value: str | None, *, option: str) -> str | None:
    if value is None:
        return None
    if not value.strip():
        raise UsageError(f"{option} must be a non-empty string")
    if any(ch in value for ch in _TSV_FORBIDDEN):
        raise UsageError(f"{option} may not contain tab or line-break characters")
    return value


def _validate_ttl(ttl: int | None) -> int | None:
    if ttl is None:
        return None
    if type(ttl) is not int or ttl <= 0:
        raise UsageError("--ttl must be a positive integer")
    if ttl > MAX_SLOT_TTL_SECONDS:
        raise UsageError(f"--ttl must be at most {MAX_SLOT_TTL_SECONDS} seconds")
    return ttl


def _validate_wait(wait: float | None) -> float | None:
    if wait is None:
        return None
    if isinstance(wait, bool) or not isinstance(wait, (int, float)):
        raise UsageError("--wait must be a positive number of seconds")
    timeout = float(wait)
    if not math.isfinite(timeout) or timeout <= 0:
        raise UsageError("--wait must be a positive finite number of seconds")
    return timeout


def _resolve_owner(
    pid: int | None,
    *,
    pid_start_fn: PidStartFn,
) -> tuple[int | None, str | None]:
    if pid is None:
        return None, None
    if type(pid) is not int or pid <= 0:
        raise UsageError("--pid must be a positive integer")
    probe = pid_start_fn(pid)
    if probe.state == "ended":
        raise ApplicationError(
            f"process {pid} is not running",
            exit_code=2,
            is_error=True,
            code="invalid_pid",
        )
    if probe.state != "alive" or not probe.started_at:
        detail = f": {probe.error}" if probe.error else ""
        raise ApplicationError(
            f"unable to verify process {pid}{detail}",
            exit_code=1,
            is_error=True,
            code="process_probe_failed",
        )
    return pid, probe.started_at


def _load_pools(config_path: Path | None = None) -> dict[str, PoolConfig]:
    path = _global_config_path() if config_path is None else config_path
    try:
        config = GlobalConfig.load(path)
    except ValueError as error:
        raise ApplicationError(str(error), exit_code=1, code="invalid_config") from error
    except OSError as error:
        raise ApplicationError(str(error), exit_code=1, code="io_error") from error
    return config.pools


def _require_pool(pools: dict[str, PoolConfig], pool_name: str) -> PoolConfig:
    pool = pools.get(pool_name)
    if pool is None:
        declared = ", ".join(sorted(pools)) or "none"
        raise ApplicationError(
            f"pool `{pool_name}` is not configured (declared: {declared})",
            exit_code=1,
            code="pool_not_found",
        )
    return pool


def _make_cached_pid_probe(
    pid_alive_fn: PidAliveFn,
    warnings: list[Diagnostic],
) -> PidAliveFn:
    pid_cache: dict[tuple[int, str | None], ProcessProbeResult] = {}

    def cached_alive(pid_val: int, started: str | None) -> ProcessProbeResult:
        cache_key = (pid_val, started)
        if cache_key not in pid_cache:
            probe = pid_alive_fn(pid_val, started)
            pid_cache[cache_key] = probe
            if probe.state == "unknown":
                warnings.append(
                    Diagnostic(
                        "process_probe_failed",
                        f"process {pid_val} probe failed: {probe.error or 'unknown error'}",
                    )
                )
        return pid_cache[cache_key]

    return cached_alive


def _owner_alive_value(probe: ProcessProbeResult) -> bool | None:
    if probe.state == "alive":
        return True
    if probe.state == "ended":
        return False
    return None


def _evaluate_claim(
    claim: SlotClaim,
    *,
    vm_probe: VmProbeResult | None,
    now: datetime,
    pid_alive_fn: PidAliveFn,
) -> EvaluatedClaim:
    owner_alive: bool | None = (
        True
        if claim.owner_pid is None
        else _owner_alive_value(pid_alive_fn(claim.owner_pid, claim.owner_started_at))
    )
    owner_dead = owner_alive is False
    expires_at = _parse_iso(claim.expires_at) if claim.expires_at is not None else None
    ttl_expired = expires_at is not None and expires_at <= now
    needs_attention = owner_dead or ttl_expired

    if claim.kind != "vm" or claim.vm_name is None:
        stale_reason = ("owner_dead" if owner_dead else "ttl_expired") if needs_attention else None
        return EvaluatedClaim(
            claim=claim,
            owner_alive=owner_alive,
            vm_state=None,
            stale=needs_attention,
            stale_reason=stale_reason,
            reclaimable=needs_attention,
        )

    if vm_probe is None or not vm_probe.ok:
        stale_reason = None
        if needs_attention:
            stale_reason = "owner_dead_vm_unknown" if owner_dead else "ttl_expired_vm_unknown"
        return EvaluatedClaim(
            claim=claim,
            owner_alive=owner_alive,
            vm_state="unknown",
            stale=needs_attention,
            stale_reason=stale_reason,
            reclaimable=False,
        )

    vm = vm_probe.by_name().get(claim.vm_name)
    vm_state = vm.state if vm is not None else "missing"
    vm_running = vm is not None and vm.running
    if needs_attention and vm_running:
        reason = "owner_dead_vm_running" if owner_dead else "ttl_expired_vm_running"
        return EvaluatedClaim(
            claim=claim,
            owner_alive=owner_alive,
            vm_state=vm_state,
            stale=True,
            stale_reason=reason,
            reclaimable=False,
        )
    stale_reason = ("owner_dead" if owner_dead else "ttl_expired") if needs_attention else None
    return EvaluatedClaim(
        claim=claim,
        owner_alive=owner_alive,
        vm_state=vm_state,
        stale=needs_attention,
        stale_reason=stale_reason,
        reclaimable=needs_attention,
    )


def _prune_waiters(
    waiters: Sequence[SlotWaiter],
    *,
    now: datetime,
    pid_alive_fn: PidAliveFn,
    keep_waiter_id: str | None = None,
) -> list[SlotWaiter]:
    kept: list[SlotWaiter] = []
    for waiter in waiters:
        deadline = _parse_iso(waiter.deadline)
        if deadline is None or deadline <= now:
            continue
        if (
            waiter.waiter_id == keep_waiter_id
            or pid_alive_fn(waiter.pid, waiter.started_at).state != "ended"
        ):
            kept.append(waiter)
    return kept


def _pool_occupancy(
    pool: PoolConfig,
    pools: dict[str, PoolConfig],
    evaluated_pool_claims: Sequence[EvaluatedClaim],
    all_kept_claims: Sequence[SlotClaim],
    vm_probe: VmProbeResult | None,
) -> tuple[int, int, int, list[dict[str, JsonValue]]]:
    active = sum(1 for item in evaluated_pool_claims if not item.stale)
    claimed_vm_names = {
        claim.vm_name
        for claim in all_kept_claims
        if claim.kind == "vm"
        and claim.vm_name
        and (
            (claim.pool == pool.name)
            or (
                (other := pools.get(claim.pool)) is not None
                and other.kind == "vm"
                and other.backend == pool.backend
            )
        )
    }
    untracked: list[dict[str, JsonValue]] = []
    if pool.kind == "vm" and vm_probe is not None and vm_probe.ok:
        untracked = [
            {"name": vm.name, "state": vm.state}
            for vm in sorted(vm_probe.vms, key=lambda item: item.name)
            if vm.running and vm.name not in claimed_vm_names
        ]
    held = sum(1 for item in evaluated_pool_claims if not item.reclaimable)
    occupied = held + len(untracked)
    free = max(0, pool.capacity - occupied)
    return active, occupied, free, untracked


def _remove_waiter(state_dir: Path, waiter_id: str) -> None:
    try:
        with _slots_lock(state_dir) as (_claim_file, waiter_file):
            waiters = _read_waiters_unlocked(waiter_file)
            kept = [w for w in waiters if w.waiter_id != waiter_id]
            if len(kept) != len(waiters):
                _write_waiters_unlocked(waiter_file, kept)
    except (OSError, ApplicationError):
        return


def _build_claim_result(
    command: str,
    claim: SlotClaim,
    *,
    reused: bool = False,
    warnings: tuple[Diagnostic, ...] = (),
) -> CommandResult:
    data = claim.to_dict()
    if command == "slot claim":
        data["reused"] = reused
    return CommandResult(
        command=command, status="success", exit_code=0, data=data, warnings=warnings
    )


def _claim_slot_once(  # noqa: PLR0913, PLR0912, PLR0915
    *,
    state_dir: Path,
    pool: PoolConfig,
    pools: dict[str, PoolConfig],
    holder: str | None,
    checkout: str | None,
    key: str | None,
    owner_pid: int | None,
    owner_started_at: str | None,
    vm_name: str | None,
    ttl: int | None,
    wait_timeout: float | None,
    waiter_state: _WaiterState,
    my_pid: int,
    my_started_at: str | None,
    now_fn: NowFn,
    vm_probe_fn: VmProbeFn,
    pid_alive_fn: PidAliveFn,
) -> tuple[CommandResult | None, tuple[Diagnostic, ...]]:
    pool_probe = vm_probe_fn(pool.backend) if pool.kind == "vm" else None
    warnings: list[Diagnostic] = []
    if pool.kind == "vm" and pool_probe is not None and not pool_probe.ok:
        warnings.append(
            Diagnostic(
                "vm_probe_failed",
                f"VM backend `{pool.backend}` probe failed: {pool_probe.error or 'unknown error'}",
            )
        )

    cached_alive = _make_cached_pid_probe(pid_alive_fn, warnings)

    with _slots_lock(state_dir) as (claim_file, waiter_file):
        now = now_fn()
        claims = _read_claims_unlocked(claim_file)
        waiters = _read_waiters_unlocked(waiter_file)

        kept_claims: list[SlotClaim] = []
        evaluated_pool: list[EvaluatedClaim] = []
        claims_changed = False
        for existing in claims:
            if existing.pool == pool.name:
                ev = _evaluate_claim(
                    existing,
                    vm_probe=pool_probe,
                    now=now,
                    pid_alive_fn=cached_alive,
                )
                if ev.reclaimable:
                    claims_changed = True
                    continue
                kept_claims.append(existing)
                evaluated_pool.append(ev)
            else:
                kept_claims.append(existing)

        if claims_changed:
            _write_claims_unlocked(claim_file, kept_claims)

        pool_only_waiters = [w for w in waiters if w.pool == pool.name]
        other_waiters = [w for w in waiters if w.pool != pool.name]
        kept_pool_waiters = _prune_waiters(
            pool_only_waiters,
            now=now,
            pid_alive_fn=cached_alive,
            keep_waiter_id=waiter_state.waiter_id,
        )
        kept_waiters = [*other_waiters, *kept_pool_waiters]
        waiters_changed = len(kept_waiters) != len(waiters)

        if key is not None:
            for ev in evaluated_pool:
                if not ev.stale and ev.claim.key == key:
                    if waiter_state.waiter_id is not None:
                        kept_waiters = [
                            w for w in kept_waiters if w.waiter_id != waiter_state.waiter_id
                        ]
                        waiters_changed = True
                        waiter_state.waiter_id = None
                        waiter_state.deadline = None
                    if waiters_changed:
                        _write_waiters_unlocked(waiter_file, kept_waiters)
                    return (
                        _build_claim_result(
                            "slot claim",
                            ev.claim,
                            reused=True,
                            warnings=tuple(warnings),
                        ),
                        tuple(warnings),
                    )

        if (
            waiter_state.waiter_id is not None
            and waiter_state.deadline is not None
            and now >= waiter_state.deadline
        ):
            kept_waiters = [w for w in kept_waiters if w.waiter_id != waiter_state.waiter_id]
            _write_waiters_unlocked(waiter_file, kept_waiters)
            waiter_state.waiter_id = None
            waiter_state.deadline = None
            return (
                CommandResult(
                    command="slot claim",
                    status="error",
                    exit_code=2,
                    error=Diagnostic(
                        "wait_timeout",
                        f"timed out after {wait_timeout:g}s waiting for a slot in pool `{pool.name}`"
                        if wait_timeout is not None
                        else f"timed out waiting for a slot in pool `{pool.name}`",
                    ),
                    warnings=tuple(warnings),
                ),
                tuple(warnings),
            )

        _active, _occupied, free, _untracked = _pool_occupancy(
            pool, pools, evaluated_pool, kept_claims, pool_probe
        )
        pool_waiters = sorted(
            (w for w in kept_waiters if w.pool == pool.name),
            key=lambda w: w.seq,
        )

        is_head_or_unqueued = (
            not pool_waiters
            if waiter_state.waiter_id is None
            else (bool(pool_waiters) and pool_waiters[0].waiter_id == waiter_state.waiter_id)
        )
        if free > 0 and is_head_or_unqueued:
            expires_at = (now + timedelta(seconds=ttl)).isoformat() if ttl is not None else None
            claim = SlotClaim(
                claim_id=uuid.uuid4().hex[:12],
                pool=pool.name,
                kind=pool.kind,
                holder=holder,
                checkout=checkout,
                claimed_at=now.isoformat(),
                expires_at=expires_at,
                key=key,
                owner_pid=owner_pid,
                owner_started_at=owner_started_at,
                vm_name=vm_name,
            )
            kept_claims.append(claim)
            _write_claims_unlocked(claim_file, kept_claims)
            if waiter_state.waiter_id is not None:
                kept_waiters = [w for w in kept_waiters if w.waiter_id != waiter_state.waiter_id]
                waiters_changed = True
                waiter_state.waiter_id = None
                waiter_state.deadline = None
            if waiters_changed:
                _write_waiters_unlocked(waiter_file, kept_waiters)
            return (
                _build_claim_result("slot claim", claim, reused=False, warnings=tuple(warnings)),
                tuple(warnings),
            )

        if wait_timeout is None:
            if waiters_changed:
                _write_waiters_unlocked(waiter_file, kept_waiters)
            reason = (
                f"pool `{pool.name}` has waiters queued ahead"
                if free > 0 and pool_waiters
                else f"pool `{pool.name}` is at capacity ({pool.capacity})"
            )
            return (
                CommandResult(
                    command="slot claim",
                    status="error",
                    exit_code=2,
                    error=Diagnostic("slot_busy", reason),
                    warnings=tuple(warnings),
                ),
                tuple(warnings),
            )

        if waiter_state.waiter_id is None:
            waiter_id = uuid.uuid4().hex[:12]
            waiter_deadline = now + timedelta(seconds=wait_timeout)
            next_seq = max((w.seq for w in kept_waiters), default=0) + 1
            kept_waiters.append(
                SlotWaiter(
                    waiter_id=waiter_id,
                    pool=pool.name,
                    holder=holder,
                    checkout=checkout,
                    pid=my_pid,
                    started_at=my_started_at,
                    since=now.isoformat(),
                    deadline=waiter_deadline.isoformat(),
                    seq=next_seq,
                )
            )
            waiter_state.waiter_id = waiter_id
            waiter_state.deadline = waiter_deadline
            waiters_changed = True

        if waiters_changed:
            _write_waiters_unlocked(waiter_file, kept_waiters)
        return None, tuple(warnings)


def claim_slot(  # noqa: PLR0913
    pool_name: str,
    *,
    holder: str | None = None,
    checkout: str | None = None,
    pid: int | None = None,
    vm_name: str | None = None,
    ttl: int | None = None,
    key: str | None = None,
    wait: float | None = None,
    config_path: Path | None = None,
    state_dir: Path | None = None,
    now_fn: NowFn = _utc_now,
    vm_probe_fn: VmProbeFn = probe_pool_vms,
    pid_alive_fn: PidAliveFn = probe_process_liveness,
    pid_start_fn: PidStartFn = probe_process_start,
    poll_interval: float = _WAIT_POLL_SECONDS,
) -> CommandResult:
    try:
        clean_holder = _validate_optional_text(holder, option="--holder")
        clean_checkout = _validate_optional_text(checkout, option="--cwd")
        clean_vm = _validate_optional_text(vm_name, option="--vm")
        clean_key = _validate_optional_text(key, option="--key")
        clean_ttl = _validate_ttl(ttl)
        clean_wait = _validate_wait(wait)
        pools = _load_pools(config_path)
        pool = _require_pool(pools, pool_name)
        owner_pid, owner_started_at = _resolve_owner(pid, pid_start_fn=pid_start_fn)
    except ApplicationError as error:
        return CommandResult(
            command="slot claim",
            status="error",
            exit_code=error.exit_code,
            error=Diagnostic(error.code, str(error)),
        )

    target_dir = state_directory() if state_dir is None else state_dir
    my_pid = os.getpid()
    my_probe = pid_start_fn(my_pid) if clean_wait is not None else None
    if clean_wait is not None and (
        my_probe is None or my_probe.state != "alive" or not my_probe.started_at
    ):
        detail = f": {my_probe.error}" if my_probe is not None and my_probe.error else ""
        return CommandResult(
            command="slot claim",
            status="error",
            exit_code=1,
            error=Diagnostic(
                "process_probe_failed",
                f"unable to verify current process start time for --wait{detail}",
            ),
        )
    my_started_at = my_probe.started_at if my_probe is not None else None
    waiter_state = _WaiterState()

    def _on_sigterm(_signum: int, _frame: FrameType | None) -> None:
        raise _WaitInterrupted

    prev_sigterm = None
    installed_sigterm = False
    if clean_wait is not None and threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_sigterm)
        installed_sigterm = True

    try:
        while True:
            result, _warnings = _claim_slot_once(
                state_dir=target_dir,
                pool=pool,
                pools=pools,
                holder=clean_holder,
                checkout=clean_checkout,
                key=clean_key,
                owner_pid=owner_pid,
                owner_started_at=owner_started_at,
                vm_name=clean_vm,
                ttl=clean_ttl,
                wait_timeout=clean_wait,
                waiter_state=waiter_state,
                my_pid=my_pid,
                my_started_at=my_started_at,
                now_fn=now_fn,
                vm_probe_fn=vm_probe_fn,
                pid_alive_fn=pid_alive_fn,
            )
            if result is not None:
                return result
            remaining = (
                (waiter_state.deadline - now_fn()).total_seconds()
                if waiter_state.deadline is not None
                else poll_interval
            )
            if remaining <= 0:
                continue
            time.sleep(min(poll_interval, remaining))
    except ApplicationError as error:
        return CommandResult(
            command="slot claim",
            status="error",
            exit_code=error.exit_code,
            error=Diagnostic(error.code, str(error)),
        )
    except KeyboardInterrupt:
        if waiter_state.waiter_id is not None:
            _remove_waiter(target_dir, waiter_state.waiter_id)
            waiter_state.waiter_id = None
        return CommandResult(
            command="slot claim",
            status="error",
            exit_code=130,
            error=Diagnostic("interrupted", "Slot claim interrupted."),
        )
    finally:
        if waiter_state.waiter_id is not None:
            _remove_waiter(target_dir, waiter_state.waiter_id)
        if installed_sigterm:
            signal.signal(signal.SIGTERM, prev_sigterm)


def renew_slot(  # noqa: PLR0913
    claim_id: str,
    *,
    pid: int | None = None,
    vm_name: str | None = None,
    holder: str | None = None,
    ttl: int | None = None,
    no_ttl: bool = False,
    state_dir: Path | None = None,
    now_fn: NowFn = _utc_now,
    pid_start_fn: PidStartFn = probe_process_start,
) -> CommandResult:
    try:
        clean_id = _validate_optional_text(claim_id, option="claim_id")
        if clean_id is None:
            raise UsageError("claim_id is required")
        if ttl is not None and no_ttl:
            raise UsageError("--ttl and --no-ttl are mutually exclusive")
        clean_holder = _validate_optional_text(holder, option="--holder")
        clean_vm = _validate_optional_text(vm_name, option="--vm")
        clean_ttl = _validate_ttl(ttl)
        owner_pid, owner_started_at = _resolve_owner(pid, pid_start_fn=pid_start_fn)
    except ApplicationError as error:
        return CommandResult(
            command="slot renew",
            status="error",
            exit_code=error.exit_code,
            error=Diagnostic(error.code, str(error)),
        )

    target_dir = state_directory() if state_dir is None else state_dir
    with _slots_lock(target_dir) as (claim_file, _waiter_file):
        claims = _read_claims_unlocked(claim_file)
        for index, existing in enumerate(claims):
            if existing.claim_id != clean_id:
                continue
            now = now_fn()
            if no_ttl:
                expires_at = None
            elif clean_ttl is not None:
                expires_at = (now + timedelta(seconds=clean_ttl)).isoformat()
            else:
                expires_at = existing.expires_at
            updated = replace(
                existing,
                holder=clean_holder if clean_holder is not None else existing.holder,
                vm_name=clean_vm if clean_vm is not None else existing.vm_name,
                owner_pid=owner_pid if owner_pid is not None else existing.owner_pid,
                owner_started_at=(
                    owner_started_at if owner_pid is not None else existing.owner_started_at
                ),
                expires_at=expires_at,
            )
            claims[index] = updated
            _write_claims_unlocked(claim_file, claims)
            return _build_claim_result("slot renew", updated)
    return CommandResult(
        command="slot renew",
        status="error",
        exit_code=1,
        error=Diagnostic("claim_not_found", f"slot claim `{clean_id}` was not found"),
    )


def release_slot(
    claim_id: str,
    *,
    state_dir: Path | None = None,
) -> CommandResult:
    try:
        clean_id = _validate_optional_text(claim_id, option="claim_id")
        if clean_id is None:
            raise UsageError("claim_id is required")
    except ApplicationError as error:
        return CommandResult(
            command="slot release",
            status="error",
            exit_code=error.exit_code,
            error=Diagnostic(error.code, str(error)),
        )

    target_dir = state_directory() if state_dir is None else state_dir
    with _slots_lock(target_dir) as (claim_file, _waiter_file):
        claims = _read_claims_unlocked(claim_file)
        match = next((claim for claim in claims if claim.claim_id == clean_id), None)
        if match is None:
            return CommandResult(
                command="slot release",
                status="error",
                exit_code=1,
                error=Diagnostic("claim_not_found", f"slot claim `{clean_id}` was not found"),
            )
        kept = [claim for claim in claims if claim.claim_id != clean_id]
        _write_claims_unlocked(claim_file, kept)
    data = match.to_dict()
    data["released"] = True
    return CommandResult(command="slot release", status="success", exit_code=0, data=data)


def list_slots(
    pool_name: str | None = None,
    *,
    config_path: Path | None = None,
    state_dir: Path | None = None,
    now_fn: NowFn = _utc_now,
    vm_probe_fn: VmProbeFn = probe_pool_vms,
    pid_alive_fn: PidAliveFn = probe_process_liveness,
) -> CommandResult:
    try:
        pools = _load_pools(config_path)
        selected = (
            [_require_pool(pools, pool_name)]
            if pool_name is not None
            else [pools[name] for name in sorted(pools)]
        )
    except ApplicationError as error:
        return CommandResult(
            command="slot list",
            status="error",
            exit_code=error.exit_code,
            error=Diagnostic(error.code, str(error)),
        )

    target_dir = state_directory() if state_dir is None else state_dir
    claims, waiters, read_diagnostics = _read_snapshot(target_dir)
    if read_diagnostics:
        return CommandResult(
            command="slot list",
            status="error",
            exit_code=1,
            error=read_diagnostics[0],
            warnings=read_diagnostics[1:],
        )

    now = now_fn()
    probe_cache: dict[str | None, VmProbeResult] = {}
    warnings: list[Diagnostic] = []
    for pool in selected:
        if pool.kind == "vm" and pool.backend not in probe_cache:
            result = vm_probe_fn(pool.backend)
            probe_cache[pool.backend] = result
            if not result.ok:
                warnings.append(
                    Diagnostic(
                        "vm_probe_failed",
                        f"VM backend `{pool.backend}` probe failed: {result.error or 'unknown error'}",
                    )
                )

    cached_alive = _make_cached_pid_probe(pid_alive_fn, warnings)
    selected_names = {pool.name for pool in selected}
    selected_waiters = [waiter for waiter in waiters if waiter.pool in selected_names]
    active_waiters = _prune_waiters(selected_waiters, now=now, pid_alive_fn=cached_alive)
    pool_payloads: list[JsonValue] = []
    for pool in selected:
        pool_probe = probe_cache.get(pool.backend) if pool.kind == "vm" else None
        evaluated_claims = [
            _evaluate_claim(
                claim,
                vm_probe=pool_probe,
                now=now,
                pid_alive_fn=cached_alive,
            )
            for claim in claims
            if claim.pool == pool.name
        ]
        active, occupied, free, untracked = _pool_occupancy(
            pool, pools, evaluated_claims, claims, pool_probe
        )
        pool_waiters = sorted(
            (waiter for waiter in active_waiters if waiter.pool == pool.name),
            key=lambda item: item.seq,
        )
        pool_payloads.append(
            {
                "pool": pool.name,
                "kind": pool.kind,
                "backend": pool.backend,
                "capacity": pool.capacity,
                "active": active,
                "occupied": occupied,
                "free": free,
                "vm_probe_ok": pool_probe.ok if pool_probe is not None else True,
                "claims": [item.to_dict() for item in evaluated_claims],
                "waiters": [
                    {
                        "position": idx,
                        "waiter_id": waiter.waiter_id,
                        "holder": waiter.holder,
                        "checkout": waiter.checkout,
                        "since": waiter.since,
                        "deadline": waiter.deadline,
                    }
                    for idx, waiter in enumerate(pool_waiters, 1)
                ],
                "untracked_vms": list(untracked),
            }
        )

    return CommandResult(
        command="slot list",
        status="success",
        exit_code=0,
        data={"pools": pool_payloads},
        warnings=tuple(warnings),
    )


def gc_slots(
    *,
    config_path: Path | None = None,
    state_dir: Path | None = None,
    now_fn: NowFn = _utc_now,
    vm_probe_fn: VmProbeFn = probe_pool_vms,
    pid_alive_fn: PidAliveFn = probe_process_liveness,
) -> int:
    target_dir = state_directory() if state_dir is None else state_dir
    claim_file, waiter_file, _lock = _slot_paths(target_dir)
    if not claim_file.exists() and not waiter_file.exists():
        return 0

    try:
        pools = _load_pools(config_path)
    except ApplicationError:
        pools = {}
        config_valid = False
    else:
        config_valid = True

    snapshot_claims, _snapshot_waiters, _diag = _read_snapshot(target_dir)
    probe_cache: dict[str | None, VmProbeResult] = {}
    if config_valid:
        for claim in snapshot_claims:
            if claim.kind != "vm" or claim.vm_name is None:
                continue
            pool = pools.get(claim.pool)
            if pool is None or pool.kind != "vm" or pool.backend in probe_cache:
                continue
            probe_cache[pool.backend] = vm_probe_fn(pool.backend)

    def probe_for_claim(claim: SlotClaim) -> VmProbeResult | None:
        if claim.kind != "vm" or claim.vm_name is None:
            return None
        if not config_valid:
            return None
        pool = pools.get(claim.pool)
        if pool is None or pool.kind != "vm":
            return None
        return probe_cache.get(pool.backend)

    removed = 0
    with _slots_lock(target_dir) as (locked_claims, locked_waiters):
        now = now_fn()
        claims = _read_claims_unlocked(locked_claims)
        kept_claims: list[SlotClaim] = []
        for claim in claims:
            ev = _evaluate_claim(
                claim,
                vm_probe=probe_for_claim(claim),
                now=now,
                pid_alive_fn=pid_alive_fn,
            )
            if ev.reclaimable:
                removed += 1
            else:
                kept_claims.append(claim)
        if removed:
            _write_claims_unlocked(locked_claims, kept_claims)

        waiters = _read_waiters_unlocked(locked_waiters)
        kept_waiters = _prune_waiters(waiters, now=now, pid_alive_fn=pid_alive_fn)
        if len(kept_waiters) != len(waiters):
            _write_waiters_unlocked(locked_waiters, kept_waiters)
    return removed
