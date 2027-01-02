from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from typing import TYPE_CHECKING

from .errors import ApplicationError
from .results import CommandResult, OutputFormat, result_payload
from .terminal import terminal_text

if TYPE_CHECKING:
    from .device_claims import PhysicalSelection
    from .device_types import ClaimNotice
    from .provisioning import WriterResult
    from .status import (
        ClaimListRow,
        TargetInventoryRow,
    )

_SUMMARY_PARTS = (
    ("port", "port", "ports"),
    ("kv", "var", "vars"),
    ("simulator", "sim", "sims"),
    ("emulator", "emu", "emus"),
    ("claim", "claim", "claims"),
)


def _short_path(abspath: str) -> str:
    from pathlib import Path  # noqa: PLC0415

    home = str(Path.home())
    if abspath == home:
        return "~"
    if abspath.startswith(home + "/"):
        return "~" + abspath[len(home) :]
    return abspath


def render_claim_notices(notices: Sequence[ClaimNotice]) -> None:
    for notice in notices:
        action = "claimed" if notice.action == "transfer" else "force-released"
        print(
            f"warning: physical target {notice.target_label} was {action} by "
            f"{notice.actor_checkout} at {notice.event_at}; this checkout no longer owns it",
            file=sys.stderr,
        )


def render_claim_selection(selection: PhysicalSelection, fmt: str, *, available: bool) -> None:
    payload = {
        "target": selection.target.variant,
        "source": selection.target.source,
        "platform": selection.destination.platform,
        "hardware_id": selection.claim.hardware_id,
        "owner": selection.claim.owner_checkout,
        "claimed_at": selection.claim.claimed_at,
        "status": selection.status,
    }
    if fmt == "json":
        print(json.dumps(payload, indent=2))
    elif available:
        print(selection.target.variant)
    else:
        print(
            f"claimed {selection.target.variant} ({selection.destination.platform} "
            f"{selection.claim.hardware_id}) for {selection.claim.owner_checkout}",
            file=sys.stderr,
        )


def render_claim_rows(rows: Sequence[ClaimListRow], fmt: str) -> None:
    if fmt == "json":
        print(json.dumps([asdict(row) for row in rows], indent=2))
        return
    print("TARGET\tSOURCE\tPLATFORM\tHARDWARE ID\tOWNER\tCLAIMED AT")
    for row in rows:
        print(
            f"{row.target}\t{row.source}\t{row.platform}\t{row.hardware_id}\t"
            f"{row.owner}\t{row.claimed_at}"
        )


def render_target_inventory(rows: Sequence[TargetInventoryRow], fmt: str) -> None:
    if fmt == "json":
        print(json.dumps([asdict(row) for row in rows], indent=2))
        return
    headers = ("TARGET", "SOURCE", "PLATFORM", "CONNECTION", "CLAIM", "OWNER")
    rendered = [
        (
            row.variant,
            row.source,
            row.platform,
            {"usb": "USB", "network": "Wi-Fi/LAN"}.get(row.connection_type or "", row.connection)
            if row.connection == "connected"
            else row.connection,
            row.claim,
            _short_path(row.owner) if row.owner else "",
        )
        for row in rows
    ]
    widths = [
        max(len(headers[index]), *(len(values[index]) for values in rendered))
        for index in range(len(headers) - 1)
    ]
    row_format = "  ".join(f"{{:<{width}}}" for width in widths) + "  {}"
    print(row_format.format(*headers).rstrip())
    for values in rendered:
        print(row_format.format(*values).rstrip())


def _summary_string(counts: dict[str, int]) -> str:
    parts: list[str] = []
    for key, singular, plural in _SUMMARY_PARTS:
        count = counts.get(key, 0)
        if count == 1:
            parts.append(f"1 {singular}")
        elif count > 1:
            parts.append(f"{count} {plural}")
    return ", ".join(parts) if parts else "—"


def _render_status_rows(section: str, rows: list[object], *, verbose: bool) -> None:
    print(f"  {section}: {len(rows)}")
    for row in rows:
        if not isinstance(row, dict):
            continue
        if section == "resources":
            suffix = f" [{row['port_state']}]" if row.get("port_state") else ""
            print(f"    {row['key']}: {row['state']}{suffix}")
            owners = row.get("owners")
            if isinstance(owners, list):
                for owner in owners:
                    print(f"      pid {owner['pid']} ({owner['command']})")
        elif verbose:
            print(f"    {row['type']}.{row['variant']}: {row['device_name']} ({row['source']})")


def render_status_result(result: CommandResult, *, verbose: bool = False) -> None:
    if result.data is None:
        return
    checkouts = result.data.get("checkouts")
    if not isinstance(checkouts, list):
        return
    if not checkouts:
        print("No tracked checkouts.")
    for checkout in checkouts:
        if not isinstance(checkout, dict):
            continue
        print(f"checkout: {checkout['checkout']}")
        counts = checkout.get("counts")
        if isinstance(counts, dict):
            print("  registry: " + ", ".join(f"{key}={value}" for key, value in counts.items()))
        for section in ("resources", "targets"):
            rows = checkout.get(section)
            if isinstance(rows, list):
                _render_status_rows(section, list(rows), verbose=verbose)
        checks = checkout.get("checks")
        if not isinstance(checks, list):
            continue
        for check in checks:
            if not isinstance(check, dict):
                continue
            print(terminal_text(f"  {check['state']}: {check['message']}", multiline=True))
            if verbose and check.get("path"):
                print(f"    {check['path']}")
            steps = check.get("next_steps")
            if isinstance(steps, list):
                for step in steps:
                    print(terminal_text(f"    {step}", multiline=True))


def render_env_result(result: CommandResult) -> None:
    if result.status != "success" or result.data is None:
        return
    if result.command == "env get":
        print(result.data["value"])
    else:
        values = result.data["values"]
        if isinstance(values, dict):
            render_env_list(
                {key: str(value) for key, value in values.items()},
                str(result.data["checkout"]),
                "text",
            )


def render_env_list(values: dict[str, str], target: str, fmt: str) -> None:
    if fmt == "json":
        payload: object = values
        print(json.dumps(payload, indent=2))
        return
    if not values:
        print(f"(empty) {target}")
    for key, value in sorted(values.items()):
        print(f"{key}={value}")


def render_sync(
    resolved: dict[str, str],
    writer_results: list[WriterResult],
    setup_messages: list[str],
    changed_keys: list[str],
    fmt: str,
) -> None:
    changed = (
        bool(changed_keys)
        or any(result.changed for result in writer_results)
        or bool(setup_messages)
    )
    stdout_values = {
        key: value for result in writer_results for key, value in result.stdout_values.items()
    }
    if fmt == "json":
        payload: dict[str, object] = {
            "writers": [result.message for result in writer_results],
            "stdout": stdout_values,
            "setup": setup_messages,
            "changed": changed,
            "changed_keys": sorted(changed_keys),
        }
        payload["resolved_keys"] = sorted(resolved)
        print(json.dumps(payload, indent=2))
        return

    for key, value in stdout_values.items():
        print(f"{key}={value}")
    if not changed:
        files = sum(1 for result in writer_results if result.writer not in ("stdout", "none"))
        print(
            f"splashdown: up to date ({len(resolved)} vars, {files} files)",
            file=sys.stderr,
        )
        return
    for key in changed_keys:
        print(f"  {key} (changed)", file=sys.stderr)
    for result in writer_results:
        if result.changed:
            print(f"  -> {result.message} (changed)", file=sys.stderr)
    for message in setup_messages:
        print(f"  -> {message}", file=sys.stderr)


def render_application_error(error: ApplicationError) -> int:
    prefix = "error: " if error.is_error else ""
    print(terminal_text(f"{prefix}{error}", multiline=True), file=sys.stderr)
    for warning in dict.fromkeys(error.warnings):
        print(terminal_text(f"warning: {warning.message}", multiline=True), file=sys.stderr)
    for step in dict.fromkeys(error.next_steps):
        print(terminal_text(step, multiline=True), file=sys.stderr)
    return error.exit_code


def render_untyped_error(error: Exception) -> int:
    print(terminal_text(f"error: {error}", multiline=True), file=sys.stderr)
    return 1


def emit_result(
    result: CommandResult,
    fmt: OutputFormat,
    *,
    render_text: Callable[[CommandResult], None] | None = None,
) -> int:
    payload = result_payload(result)
    if fmt == "json":
        print(json.dumps(payload))
    else:
        if render_text is not None:
            render_text(result)
        for warning in dict.fromkeys(result.warnings):
            print(terminal_text(f"warning: {warning.message}", multiline=True), file=sys.stderr)
        if result.error is not None:
            print(terminal_text(f"error: {result.error.message}", multiline=True), file=sys.stderr)
        for step in dict.fromkeys(result.next_steps):
            print(terminal_text(step, multiline=True), file=sys.stderr)
    return result.exit_code


def render_ai_result(result: CommandResult) -> None:
    if result.data is None:
        return
    files = result.data.get("files")
    if isinstance(files, list):
        for row in files:
            if isinstance(row, dict):
                detail = (
                    f"; {row['detail']}"
                    if row.get("detail") and row["status"] != "generated"
                    else ""
                )
                print(f"{row['file']}: {row['status']}{detail}")
    activation = result.data.get("activation")
    if activation:
        print(activation)


def render_doctor_result(result: CommandResult) -> None:
    if result.data is None:
        return
    outcomes = result.data.get("outcomes")
    if isinstance(outcomes, list):
        for row in outcomes:
            if not isinstance(row, dict):
                continue
            label = row["app"] or row["scope"]
            print(
                terminal_text(
                    f"{label} ({row['path']}) {row['check_id']}: {row['state']}: {row['message']}",
                    multiline=True,
                )
            )
            for field in ("changed_files", "next_steps"):
                values = row.get(field)
                if isinstance(values, list):
                    for value in values:
                        prefix = "changed: " if field == "changed_files" else ""
                        print(terminal_text(f"  {prefix}{value}", multiline=True))
            if row.get("repair") != "none":
                print(f"  repair: {row['repair']}")
    summary = result.data.get("summary")
    if isinstance(summary, dict):
        print(
            "Doctor: "
            + ", ".join(
                f"{summary[state]} {state}"
                for state in ("ok", "warning", "problem", "incomplete", "skipped")
            )
        )
        if summary.get("applicable") == 0:
            print("No applicable checks were completed; this is not a project health assessment.")


def _render_slot_claim_text(data: Mapping[str, object], *, prefix: str) -> None:
    parts = [f"{prefix} {data['claim_id']} ({data['pool']})"]
    if data.get("holder"):
        parts.append(f"holder={data['holder']}")
    if data.get("vm_name"):
        parts.append(f"vm={data['vm_name']}")
    if data.get("expires_at"):
        parts.append(f"expires={data['expires_at']}")
    print(terminal_text("  ".join(parts)))


def _render_slot_claim_entry(claim: dict[str, object]) -> None:
    bits = [f"claim {claim['claim_id']}"]
    if claim.get("holder"):
        bits.append(f"holder={claim['holder']}")
    if claim.get("vm_name"):
        bits.append(f"vm={claim['vm_name']}({claim.get('vm_state') or 'unknown'})")
    if claim.get("owner_pid") is not None:
        owner_alive = claim.get("owner_alive")
        alive = "alive" if owner_alive is True else ("dead" if owner_alive is False else "unknown")
        bits.append(f"pid={claim['owner_pid']}({alive})")
    if claim.get("expires_at"):
        bits.append(f"expires={claim['expires_at']}")
    if claim.get("stale"):
        bits.append(f"stale={claim.get('stale_reason') or 'true'}")
    print(terminal_text("  " + "  ".join(bits)))


def _render_slot_list_text(pools: list[object]) -> None:
    if not pools:
        print("No pools configured.")
        return
    for pool in pools:
        if not isinstance(pool, dict):
            continue
        backend = f" ({pool['backend']})" if pool.get("backend") else ""
        print(
            f"{pool['pool']} [{pool['kind']}{backend}]: "
            f"active={pool['active']} occupied={pool['occupied']} "
            f"free={pool['free']} capacity={pool['capacity']}"
        )
        claims = pool.get("claims")
        if isinstance(claims, list):
            for claim in claims:
                if isinstance(claim, dict):
                    _render_slot_claim_entry(claim)
        waiters = pool.get("waiters")
        if isinstance(waiters, list):
            for waiter in waiters:
                if isinstance(waiter, dict):
                    holder = f" holder={waiter['holder']}" if waiter.get("holder") else ""
                    print(
                        terminal_text(
                            f"  waiter #{waiter['position']}{holder} "
                            f"since={waiter['since']} deadline={waiter['deadline']}"
                        )
                    )
        untracked = pool.get("untracked_vms")
        if isinstance(untracked, list):
            for vm in untracked:
                if isinstance(vm, dict):
                    print(terminal_text(f"  untracked vm={vm['name']} ({vm['state']})"))


def render_slot_result(result: CommandResult) -> None:
    if result.status != "success" or result.data is None:
        return
    if result.command == "slot list":
        pools = result.data.get("pools")
        if isinstance(pools, list):
            _render_slot_list_text(list(pools))
        return
    if result.command == "slot claim":
        prefix = "reused" if result.data.get("reused") else "claimed"
        _render_slot_claim_text(result.data, prefix=prefix)
        return
    if result.command == "slot renew":
        _render_slot_claim_text(result.data, prefix="renewed")
        return
    if result.command == "slot release":
        _render_slot_claim_text(result.data, prefix="released")
