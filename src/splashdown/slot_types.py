from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .results import JsonObject

ProcessLiveness = Literal["alive", "ended", "unknown"]


@dataclass(frozen=True)
class ProcessProbeResult:
    state: ProcessLiveness
    started_at: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class SlotClaim:
    claim_id: str
    pool: str
    kind: str
    holder: str | None
    checkout: str | None
    claimed_at: str
    expires_at: str | None
    key: str | None
    owner_pid: int | None
    owner_started_at: str | None
    vm_name: str | None

    def to_dict(self) -> JsonObject:
        return {
            "claim_id": self.claim_id,
            "pool": self.pool,
            "kind": self.kind,
            "holder": self.holder,
            "checkout": self.checkout,
            "claimed_at": self.claimed_at,
            "expires_at": self.expires_at,
            "key": self.key,
            "owner_pid": self.owner_pid,
            "owner_started_at": self.owner_started_at,
            "vm_name": self.vm_name,
        }


@dataclass(frozen=True)
class SlotWaiter:
    waiter_id: str
    pool: str
    holder: str | None
    checkout: str | None
    pid: int
    started_at: str | None
    since: str
    deadline: str
    seq: int


@dataclass(frozen=True)
class VmInfo:
    name: str
    source: str
    state: str
    running: bool


@dataclass(frozen=True)
class VmProbeResult:
    vms: tuple[VmInfo, ...]
    ok: bool
    error: str | None = None

    def by_name(self) -> dict[str, VmInfo]:
        return {vm.name: vm for vm in self.vms}

    def running_by_name(self) -> dict[str, VmInfo]:
        return {vm.name: vm for vm in self.vms if vm.running}
