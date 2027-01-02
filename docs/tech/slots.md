# Slot Pools (`slot_types.py`, `slot_backend.py`, `slots.py`)

Machine-wide, capacity-limited slot pool coordination, starting with Tart macOS VMs (`kind = "vm"`, `backend = "tart"`) and structured around `kind` so non-VM pool kinds (such as CPU/test slots) can plug in without changing the CLI or TSV format.

## Module layout

- `slot_types.py`: dependency-free dataclasses (`ProcessLiveness`, `ProcessProbeResult`, `SlotClaim`, `SlotWaiter`, `VmInfo`, `VmProbeResult`).
- `slot_backend.py`: bounded subprocess probes for Tart (`tart list --format json`) and three-state process liveness/start-time verification (`alive`, `ended`, `unknown`). On macOS (`darwin`), queries `sysctl` (`CTL_KERN`, `KERN_PROC`, `KERN_PROC_PID`) via `ctypes` (`libSystem.B.dylib`) without executing `ps`; on other platforms, runs bounded `ps -o lstart= -p <pid>` (never printing command args or environment).
- `slots.py`: TSV persistence, single-lock atomic claim/waiter transitions, idempotency keys, FIFO wait queue, stale reclamation, read-only inspection (`list_slots`), and `gc_slots`.

## Persistence & locking

- `slot-claims.tsv` (11 fields): `claim_id, pool, kind, holder, checkout, claimed_at, expires_at, key, owner_pid, owner_started_at, vm_name`.
- `slot-waiters.tsv` (9 fields): `waiter_id, pool, holder, checkout, pid, started_at, since, deadline, seq`.
- All writes validate fields with `registry._tsv_field`, read via `constants.split_lines`, and commit with `registry._atomic_write` (`0o600`).
- A single non-reentrant `fcntl` sidecar lock (`slot-claims.tsv.lock`) covers both `slot-claims.tsv` and `slot-waiters.tsv` so dequeueing a head waiter and writing its claim happen atomically.
- `list_slots()` follows ADR 0010: it uses `registry._snapshot_rows` directly, never acquires write locks, never writes files, and never creates missing state directories.
- `cli.py` dispatches `slot` before constructing `Registry()`, so slot commands never create unrelated TSV files or consume physical-device notices.

## Liveness, reclamation, and accounting

- Process probes return a `ProcessProbeResult` with `state` in `{"alive", "ended", "unknown"}`, optional normalized `started_at`, and optional `error`.
  - On macOS (`darwin`), `sysctl` checks LP64 ABI compatibility, validates `size.value == 648` before reading bytes, maps `ESRCH`, zero-byte success, and zombie state (`SZOMB`) to `ended`, and maps `EPERM`/`EIO`/other errors, ABI mismatches, and malformed entries to `unknown`. Timestamps are formatted in UTC using fixed English C-locale weekday/month names (`Sat Jan 2 10:11:53 2027`) so stored values remain directly comparable with normalized `LC_ALL=C TZ=UTC ps -o lstart=` values regardless of locale.
  - On non-macOS platforms, `ps -o lstart= -p <pid>` maps exit 1 with empty stdout and stderr to `ended`, and timeouts, `OSError`, empty exit-0 output, or other non-zero failures to `unknown`.
- Process liveness requires both `owner_pid` existence and a normalized start-time match against `owner_started_at`. Unverifiable rows (`owner_started_at` missing) and start-time mismatches evaluate as `ended`. `owner_alive` serializes as `true`, `false`, or `null` in JSON and renders as `alive`, `dead`, or `unknown` in text output.
- Resolving `--pid` in `claim` and `renew` distinguishes `ended` (`invalid_pid`, exit 2) from `unknown` (`process_probe_failed`, exit 1).
- Tart discovery uses `run_finite(..., timeout=10.0)`. Only VMs with `Running == true` or `State == "running"` count as running; cached OCI images (`Source == "OCI"`, `Running == false`) and stopped local VMs are excluded from `untracked_vms` and running-VM occupancy.
- Reclamation rule (shared by `claim_slot` and `gc_slots`):
  - Dead owner or expired TTL with no VM, or a stopped/missing VM: auto-reclaimed.
  - Dead owner or expired TTL with a running VM: kept, counted in `occupied` (not `active`), flagged `stale = True` with `stale_reason` (`owner_dead_vm_running` or `ttl_expired_vm_running`).
  - Dead owner or expired TTL when the VM probe fails: kept conservatively (ADR 0010) with `vm_state = "unknown"` and `stale_reason` (`owner_dead_vm_unknown` or `ttl_expired_vm_unknown`).
  - Unknown owner liveness (`owner_alive = None`): emits a `process_probe_failed` warning in `claim` and `list`. An unexpired claim stays held (`reclaimable = False`, counted in `occupied`). An explicitly TTL-expired claim still follows the `ttl_expired` rules above.
- Occupancy:
  - `active`: non-stale claims in the pool.
  - `untracked_vms`: running VMs not matched to any claim sharing the pool's backend.
  - `occupied`: non-reclaimable claims in the pool plus `untracked_vms`.
  - `free`: `max(0, capacity - occupied)`.
- VM backend probes run outside `_slots_lock` so a slow or hung `tart` call cannot block `renew`, `release`, or other pools. Mutation reads reject malformed TSV rows with `registry_read_error` instead of overwriting corrupt state.
- `gc_slots` skips VM-attached claims when `config.toml` is invalid or does not declare the claim's pool instead of guessing a backend.

## Wait queue & idempotency

- `--key` idempotency runs before capacity and waiter checks: an active, non-stale claim with the same `(pool, key)` returns immediately with `reused: true`.
- Confirmed dead or expired waiters are pruned before evaluating FIFO precedence. Waiters whose liveness probe is `unknown` are kept until their deadline passes.
- `list_slots` caches process probes per `(pid, started_at)` and only probes waiters belonging to the selected pools.
- Non-blocking `claim` returns `slot_busy` (exit 2) whenever `free == 0` OR any active waiter exists in the pool, preventing polling callers from jumping the queue.
- Blocking `--wait` enqueues with a monotonic `seq`, acquires only when `free > 0` and it is the head waiter, and removes its waiter row on acquisition, timeout (`wait_timeout`, exit 2), `KeyboardInterrupt`, or `SIGTERM` (exit 130).
