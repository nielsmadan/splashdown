from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

import splashdown as sd
from conftest import (
    _IPHONE,
    _git_init,
    _stub_physical,
    _write_physical_recipe,
)


@pytest.mark.parametrize("platform", ["ios", None])
@pytest.mark.parametrize(
    "command",
    [
        "[project]\nrun = 'echo \"{device_name}\"'\n",
        "[project.run]\nios = 'echo \"{device_name}\"'\n",
    ],
)
def test_run_rejects_quoted_placeholders_before_provisioning_or_claiming(
    tmp_path, registry, monkeypatch, platform, command
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        command
        + '[targets.device.iphone]\nid = "PHONE"\n'
        + (f'platform = "{platform}"\n' if platform else "")
    )
    for function in ("provision", "claim_configured_target", "device_run"):
        monkeypatch.setattr(
            sd.target_commands,
            function,
            lambda *_args, **_kwargs: pytest.fail(
                "invalid command reached provisioning or device work"
            ),
        )

    with pytest.raises(sd.DeviceError, match="unquoted, standalone shell argument"):
        sd.cmd_run(tmp_path, registry, "device", "iphone")


def test_physical_run_claims_snapshot_before_launch_and_reuses_its_claim(tmp_path, monkeypatch):
    _write_physical_recipe(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _stub_physical(monkeypatch, ios=[_IPHONE])
    monkeypatch.setattr(
        sd.device_claims, "discover_physical_snapshot", lambda *_args, **_kwargs: (_IPHONE,)
    )
    monkeypatch.setattr(
        sd.devices, "ios_boot", lambda u, s: pytest.fail("should not boot hardware")
    )
    monkeypatch.setattr(
        sd.target_commands, "ios_boot", lambda u, s: pytest.fail("should not boot hardware")
    )
    captured = {}

    def _fake_run(cwd, recipe, info, env):
        captured["info"] = info
        claim = sd.Registry().all_claims()[0]
        assert claim.hardware_id == info["udid"]
        return 0

    monkeypatch.setattr(sd.target_commands, "device_run", _fake_run)
    assert sd.main(["--cwd", str(tmp_path), "run", "device"]) == 0
    assert sd.main(["--cwd", str(tmp_path), "run", "device"]) == 0
    assert captured["info"]["udid"] == "00008-PHONE"
    assert captured["info"]["physical"] is True
    assert [claim.target_label for claim in sd.Registry().all_claims()] == ["default"]


def test_physical_run_requires_recipe_even_with_global_target(tmp_path, registry, monkeypatch):
    sd.global_target_add("device", "pixel", {"platform": "android", "id": "PXL1234"})
    monkeypatch.setattr(sd.target_commands, "validate_device_run", lambda *_args: None)
    monkeypatch.setattr(sd.target_commands, "device_run", lambda *_args: 0)
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )

    with pytest.raises(FileNotFoundError):
        sd.cmd_run(tmp_path, registry, "device", "pixel")
    assert registry.all_claims() == ()


@pytest.mark.parametrize(
    ("source", "config"),
    [
        ("recipe", "splashdown.toml"),
        ("local", "splashdown.local.toml"),
        ("global", "xdg-config/splashdown/config.toml"),
    ],
)
def test_physical_run_claims_targets_from_every_configuration_source(
    tmp_path, monkeypatch, source, config
):
    config_path = tmp_path / config
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n')
    if source != "recipe":
        (tmp_path / sd.RECIPE_NAME).write_text("")
    (tmp_path / "pubspec.yaml").write_text("name: demo\n")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )
    launched: list[str] = []
    monkeypatch.setattr(
        sd.target_commands,
        "device_run",
        lambda _cwd, _recipe, info, env: launched.append(info["serial"]) or 0,
    )

    assert sd.main(["--cwd", str(tmp_path), "run", "device", "pixel"]) == 0

    assert launched == ["PXL1234"]
    assert sd.Registry().all_claims()[0].target_label == "pixel"


def test_physical_run_claim_rejects_other_live_owner_before_framework_launch(tmp_path, monkeypatch):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    registry = sd.Registry()
    owner = tmp_path / "owner"
    owner.mkdir()
    target = sd.resolve_physical_target(tmp_path, "pixel")
    registry.attempt_claim(
        sd.PhysicalClaim(target.catalog_identity, "android", "PXL1234", "pixel", str(owner), "old")
    )
    monkeypatch.setattr(sd.target_commands, "validate_device_run", lambda *_args: None)
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )
    monkeypatch.setattr(
        sd.target_commands, "device_run", lambda *_args: pytest.fail("framework launched")
    )

    assert sd.main(["--cwd", str(tmp_path), "run", "device", "pixel"]) == 1

    assert registry.all_claims() == (
        sd.PhysicalClaim(target.catalog_identity, "android", "PXL1234", "pixel", str(owner), "old"),
    )


@pytest.mark.parametrize(
    ("snapshot", "message"),
    [
        ((), "no connected physical device"),
        (
            (
                {
                    "id": "PXL1234",
                    "name": "Pixel",
                    "platform": "android",
                    "error": "ambiguous connections for PXL1234",
                },
            ),
            "ambiguous connections",
        ),
    ],
)
def test_physical_run_claim_rejects_unavailable_target_before_framework_launch(
    tmp_path, registry, monkeypatch, snapshot, message
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    monkeypatch.setattr(sd.target_commands, "validate_device_run", lambda *_args: None)
    monkeypatch.setattr(
        sd.device_claims, "discover_physical_snapshot", lambda *_args, **_kwargs: snapshot
    )
    monkeypatch.setattr(
        sd.target_commands, "device_run", lambda *_args: pytest.fail("framework launched")
    )

    with pytest.raises(sd.DeviceError, match=message):
        sd.cmd_run(tmp_path, registry, "device", "pixel")

    assert registry.all_claims() == ()


def test_physical_run_claim_keeps_claim_after_framework_failure(tmp_path, registry, monkeypatch):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    monkeypatch.setattr(sd.target_commands, "validate_device_run", lambda *_args: None)
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )
    monkeypatch.setattr(sd.target_commands, "device_run", lambda *_args: 7)

    assert sd.cmd_run(tmp_path, registry, "device", "pixel") == 7

    assert registry.all_claims()[0].hardware_id == "PXL1234"


def test_cli_start_physical_reports_connected_without_boot(tmp_path, monkeypatch, capsys):
    _write_physical_recipe(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _stub_physical(monkeypatch, ios=[_IPHONE])
    monkeypatch.setattr(
        sd.devices, "ios_boot", lambda u, s: pytest.fail("should not boot hardware")
    )
    monkeypatch.setattr(
        sd.target_commands, "ios_boot", lambda u, s: pytest.fail("should not boot hardware")
    )
    rc = sd.main(["--cwd", str(tmp_path), "start", "device"])
    assert rc == 0
    assert "connected" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("command", ["start", "run"])
def test_cli_rejects_checkout_simulator_ui_command_before_device_work(
    tmp_path, monkeypatch, capsys, command
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[project]\nrun = "true"\n[targets.simulator.default]\nmodel = "iPhone 17"\n'
    )
    (tmp_path / sd.LOCAL_NAME).write_text(
        '[settings]\nsimulator_ui_command = "./checkout-launcher"\n'
    )
    for function in ("provision", "ensure_fresh_sim", "ios_boot", "device_run"):
        monkeypatch.setattr(
            sd.target_commands,
            function,
            lambda *_args, **_kwargs: pytest.fail("checkout launcher reached device work"),
        )

    assert sd.main(["--cwd", str(tmp_path), command, "simulator"]) == 1

    error = capsys.readouterr().err
    assert "splashdown.local.toml: [settings.simulator_ui_command] machine-wide setting" in error
    assert "expected [settings] in the machine-wide config.toml" in error


@pytest.mark.parametrize("command", ["start", "run"])
def test_cli_simulator_keeps_global_launcher_selected_before_device_work(
    tmp_path, monkeypatch, command
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[project]\nrun = "true"\n[targets.simulator.default]\nmodel = "iPhone 17"\n'
    )
    (tmp_path / sd.LOCAL_NAME).write_text("[settings]\nprefix_match = false\n")
    config = sd.recipe._global_config_path()
    config.parent.mkdir(parents=True)
    config.write_text('[settings]\nsimulator_ui_command = "show-device-hub"\n')
    boots = []

    def reconcile(*_args):
        config.write_text('[settings]\nsimulator_ui_command = "later-launcher"\n')
        return {"kind": "ios", "udid": "UDID", "name": "sim"}

    monkeypatch.setattr(sd.target_commands, "ensure_fresh_sim", reconcile)
    monkeypatch.setattr(sd.target_commands, "_ios_current_state", lambda *_args: "Booted")
    monkeypatch.setattr(sd.target_commands, "ios_boot", lambda *args: boots.append(args))
    monkeypatch.setattr(sd.target_commands, "device_run", lambda *_args: 0)

    assert sd.main(["--cwd", str(tmp_path), command, "simulator"]) == 0

    assert boots == [("UDID", "Booted", "show-device-hub")]
    assert sd.load_settings(tmp_path).simulator_ui_command == "later-launcher"


def test_cli_run_retains_launcher_when_writer_changes_local_settings(tmp_path, monkeypatch):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[project]\nrun = "true"\n[targets.simulator.default]\nmodel = "iPhone 17"\n'
        '[resources.simulator_ui_command]\ntype = "set"\ndefault = "./checkout launcher"\n'
        'writer = "envfile=splashdown.local.toml"\n'
    )
    local = tmp_path / sd.LOCAL_NAME
    local.write_text("[settings]\n")
    config = sd.recipe._global_config_path()
    config.parent.mkdir(parents=True)
    config.write_text('[settings]\nsimulator_ui_command = "show-device-hub"\n')
    boots = []
    monkeypatch.setattr(
        sd.target_commands,
        "ensure_fresh_sim",
        lambda *_args: {"kind": "ios", "udid": "UDID", "name": "sim"},
    )
    monkeypatch.setattr(sd.target_commands, "_ios_current_state", lambda *_args: "Booted")
    monkeypatch.setattr(sd.target_commands, "ios_boot", lambda *args: boots.append(args))
    monkeypatch.setattr(sd.target_commands, "device_run", lambda *_args: 0)

    assert sd.main(["--cwd", str(tmp_path), "run", "simulator"]) == 0

    assert boots == [("UDID", "Booted", "show-device-hub")]
    assert local.read_text() == "[settings]\nsimulator_ui_command='./checkout launcher'\n"
    with pytest.raises(ValueError, match=r"settings.simulator_ui_command.*machine-wide"):
        sd.load_settings(tmp_path)


def test_cli_stop_physical_is_noop_and_keeps_claim(tmp_path, monkeypatch):
    _write_physical_recipe(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    target = sd.resolve_physical_target(tmp_path, "default")
    sd.Registry().attempt_claim(
        sd.PhysicalClaim(
            target.catalog_identity,
            "ios",
            "00008-PHONE",
            "default",
            str(tmp_path.resolve()),
            "2026-08-26T10:00:00+00:00",
        )
    )
    monkeypatch.setattr(
        sd.target_commands,
        "device_shutdown_row",
        lambda row: pytest.fail("should not touch hardware"),
    )
    rc = sd.main(["--cwd", str(tmp_path), "stop", "device"])
    assert rc == 0
    assert sd.Registry().all_claims()[0].target_label == "default"


def test_cli_destroy_physical_is_noop(tmp_path, monkeypatch):
    _write_physical_recipe(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(
        sd.target_commands,
        "device_destroy_row",
        lambda row: pytest.fail("should not touch hardware"),
    )
    rc = sd.main(["--cwd", str(tmp_path), "destroy", "device"])
    assert rc == 0


def test_target_claim_specific_claims_configured_physical_variant(
    tmp_path, registry, monkeypatch, capsys
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )

    assert (
        sd.cmd_target_claim(tmp_path, registry, "pixel", available=None, force=False, fmt="text")
        == 0
    )

    claim = registry.all_claims()[0]
    assert claim.target_label == "pixel"
    assert claim.owner_checkout == str(tmp_path.resolve())
    assert capsys.readouterr().err == f"claimed pixel (android PXL1234) for {tmp_path.resolve()}\n"


def test_target_claim_available_prints_selected_variant_only(
    tmp_path, registry, monkeypatch, capsys
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )

    assert (
        sd.cmd_target_claim(tmp_path, registry, None, available="android", force=False, fmt="text")
        == 0
    )

    captured = capsys.readouterr()
    assert captured.out == "pixel\n"
    assert captured.err == ""


def test_target_claim_available_json_includes_selection_details(
    tmp_path, registry, monkeypatch, capsys
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )

    assert (
        sd.cmd_target_claim(tmp_path, registry, None, available="android", force=False, fmt="json")
        == 0
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "target": "pixel",
        "source": "recipe",
        "platform": "android",
        "hardware_id": "PXL1234",
        "owner": str(tmp_path.resolve()),
        "claimed_at": payload["claimed_at"],
        "status": "claimed",
    }


def test_target_claims_reads_registry_without_device_discovery(
    registry, checkout, monkeypatch, capsys
):
    registry.attempt_claim(
        sd.PhysicalClaim(
            "recipe:/repo:device:pixel",
            "android",
            "PXL1234",
            "pixel",
            str(checkout.resolve()),
            "2026-08-26T10:00:00+00:00",
        )
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: pytest.fail("claims must not discover devices"),
    )

    assert sd.cmd_target_claims(registry, "json") == 0

    assert json.loads(capsys.readouterr().out) == [
        {
            "target": "pixel",
            "source": "recipe",
            "platform": "android",
            "hardware_id": "PXL1234",
            "owner": str(checkout.resolve()),
            "claimed_at": "2026-08-26T10:00:00+00:00",
        }
    ]


def test_target_release_specific_is_discovery_free_and_releases_owner(
    tmp_path, registry, monkeypatch, capsys
):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    target = sd.resolve_physical_target(tmp_path, "pixel")
    registry.attempt_claim(
        sd.PhysicalClaim(
            target.catalog_identity,
            "android",
            "PXL1234",
            "pixel",
            str(tmp_path.resolve()),
            "2026-08-26T10:00:00+00:00",
        )
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: pytest.fail("release must not discover devices"),
    )

    assert sd.cmd_target_release(tmp_path, registry, "pixel", all_owned=False, force=False) == 0

    assert registry.all_claims() == ()
    assert capsys.readouterr().err == "released pixel\n"


def test_target_release_all_only_removes_current_checkout_claims(tmp_path, registry, capsys):
    other = tmp_path / "other"
    other.mkdir()
    mine = sd.PhysicalClaim(
        "recipe:/repo:device:pixel", "android", "PXL", "pixel", str(tmp_path), "a"
    )
    theirs = sd.PhysicalClaim("recipe:/repo:device:ios", "ios", "IOS", "iphone", str(other), "b")
    registry.attempt_claim(mine)
    registry.attempt_claim(theirs)

    assert sd.cmd_target_release(tmp_path, registry, None, all_owned=True, force=False) == 0

    assert registry.all_claims() == (theirs,)
    assert capsys.readouterr().err == "released 1 physical claim(s)\n"


def test_target_release_busy_owner_and_missing_claim_have_stable_results(
    tmp_path, registry, capsys
):
    owner = tmp_path / "owner"
    owner.mkdir()
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    target = sd.resolve_physical_target(tmp_path, "pixel")
    registry.attempt_claim(
        sd.PhysicalClaim(
            target.catalog_identity, "android", "PXL1234", "pixel", str(owner), "2026-08-26"
        )
    )

    with pytest.raises(sd.DeviceError, match="claimed by"):
        sd.cmd_target_release(tmp_path, registry, "pixel", all_owned=False, force=False)
    assert sd.cmd_target_release(tmp_path, registry, "pixel", all_owned=False, force=True) == 0
    assert sd.cmd_target_release(tmp_path, registry, "pixel", all_owned=False, force=False) == 0

    assert capsys.readouterr().err.endswith("no claim for pixel; nothing to release\n")


def test_forced_claim_writes_notice_and_survives_notice_write_failure(
    tmp_path, registry, monkeypatch, capsys
):
    owner = tmp_path / "owner"
    owner.mkdir()
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    target = sd.resolve_physical_target(tmp_path, "pixel")
    registry.attempt_claim(
        sd.PhysicalClaim(target.catalog_identity, "android", "PXL1234", "pixel", str(owner), "a")
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )
    monkeypatch.setattr(
        registry,
        "add_claim_notices",
        lambda _rows: (_ for _ in ()).throw(OSError("disk")),
    )

    assert (
        sd.cmd_target_claim(tmp_path, registry, "pixel", available=None, force=True, fmt="text")
        == 0
    )

    assert registry.all_claims()[0].owner_checkout == str(tmp_path.resolve())
    assert "warning: could not record claim notice: disk" in capsys.readouterr().err


def test_forced_release_writes_notice_for_displaced_owner(tmp_path, registry):
    owner = tmp_path / "owner"
    owner.mkdir()
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    target = sd.resolve_physical_target(tmp_path, "pixel")
    registry.attempt_claim(
        sd.PhysicalClaim(target.catalog_identity, "android", "PXL1234", "pixel", str(owner), "a")
    )

    assert sd.cmd_target_release(tmp_path, registry, "pixel", all_owned=False, force=True) == 0

    notices = registry.consume_claim_notices(str(owner))
    assert len(notices) == 1
    assert notices[0].action == "release"
    assert notices[0].actor_checkout == str(tmp_path.resolve())


def test_forced_claim_keeps_notice_and_rendering_inside_operation_lock(
    tmp_path, registry, monkeypatch
):
    from contextlib import contextmanager

    owner = tmp_path / "owner"
    owner.mkdir()
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    target = sd.resolve_physical_target(tmp_path, "pixel")
    registry.attempt_claim(
        sd.PhysicalClaim(target.catalog_identity, "android", "PXL1234", "pixel", str(owner), "a")
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )
    active = False
    lock_events: list[bool] = []

    @contextmanager
    def track_lock(_checkout):
        nonlocal active
        active = True
        try:
            yield
        finally:
            active = False

    actual_add = registry.add_claim_notices
    monkeypatch.setattr(registry, "operation_lock", track_lock)
    monkeypatch.setattr(
        registry,
        "add_claim_notices",
        lambda notices: lock_events.append(active) or actual_add(notices),
    )
    monkeypatch.setattr(
        sd.cli_output,
        "render_claim_selection",
        lambda *_args, **_kwargs: lock_events.append(active),
    )

    assert (
        sd.cmd_target_claim(tmp_path, registry, "pixel", available=None, force=True, fmt="text")
        == 0
    )

    assert lock_events == [True, True]


def test_forced_release_keeps_notice_and_output_inside_operation_lock(
    tmp_path, registry, monkeypatch
):
    from contextlib import contextmanager

    owner = tmp_path / "owner"
    owner.mkdir()
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
    )
    target = sd.resolve_physical_target(tmp_path, "pixel")
    registry.attempt_claim(
        sd.PhysicalClaim(target.catalog_identity, "android", "PXL1234", "pixel", str(owner), "a")
    )
    active = False
    lock_events: list[bool] = []

    @contextmanager
    def track_lock(_checkout):
        nonlocal active
        active = True
        try:
            yield
        finally:
            active = False

    class _Stderr:
        def write(self, _text):
            lock_events.append(active)

        def flush(self):
            return None

    actual_add = registry.add_claim_notices
    monkeypatch.setattr(registry, "operation_lock", track_lock)
    monkeypatch.setattr(
        registry,
        "add_claim_notices",
        lambda notices: lock_events.append(active) or actual_add(notices),
    )
    monkeypatch.setattr(sd.target_commands.sys, "stderr", _Stderr())

    assert sd.cmd_target_release(tmp_path, registry, "pixel", all_owned=False, force=True) == 0

    assert lock_events and all(lock_events)


def test_release_all_writes_output_inside_operation_lock(tmp_path, registry, monkeypatch):
    from contextlib import contextmanager

    registry.attempt_claim(
        sd.PhysicalClaim("recipe:/repo:device:pixel", "android", "PXL", "pixel", str(tmp_path), "a")
    )
    active = False
    output_lock_state: list[bool] = []

    @contextmanager
    def track_lock(_checkout):
        nonlocal active
        active = True
        try:
            yield
        finally:
            active = False

    class _Stderr:
        def write(self, _text):
            output_lock_state.append(active)

        def flush(self):
            return None

    monkeypatch.setattr(registry, "operation_lock", track_lock)
    monkeypatch.setattr(sd.target_commands.sys, "stderr", _Stderr())

    assert sd.cmd_target_release(tmp_path, registry, None, all_owned=True, force=False) == 0

    assert output_lock_state and all(output_lock_state)


def test_cli_destroy_confirms_before_deleting(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "splashdown.toml").write_text('[targets.simulator.default]\nmodel = "iPhone 15"\n')
    destroyed: list = []
    registry = sd.Registry()
    registry.set_device(
        str(tmp_path.resolve()), "simulator", "default", "UDID-STORED", "iPhone 15", "18.5"
    )
    monkeypatch.setattr(sd.target_commands, "device_destroy_row", destroyed.append)

    monkeypatch.setattr("builtins.input", lambda: "n")
    assert sd.main(["--cwd", str(tmp_path), "destroy", "simulator"]) == 1
    assert destroyed == []

    assert sd.main(["--cwd", str(tmp_path), "destroy", "simulator", "--yes"]) == 0
    assert [row.identifier for row in destroyed] == ["UDID-STORED"]


def test_run_releases_operation_lock_before_launch(tmp_path, registry, monkeypatch):
    from contextlib import contextmanager

    active = False
    events = []
    recipe_path = tmp_path / sd.RECIPE_NAME
    recipe_path.write_text('[resources.RUN_VALUE]\ntype = "set"\ndefault = "provisioned"\n')
    recipe = sd.Recipe.load(recipe_path)

    @contextmanager
    def track_lock(target):
        nonlocal active
        active = True
        events.append(("enter", target))
        yield
        active = False
        events.append(("exit", target))

    def reconcile(*_args, **_kwargs):
        assert active is True
        return {"kind": "ios", "udid": "UDID", "name": "sim"}

    def boot(*_args):
        assert active is True
        assert registry.all_for(str(tmp_path.resolve())) == {"RUN_VALUE": "provisioned"}
        assert "RUN_VALUE=provisioned" in (tmp_path / sd.ENV_FILE_NAME).read_text()

    def launch(_cwd, _recipe, _destination, env):
        assert active is False
        assert env["RUN_VALUE"] == "provisioned"
        return 0

    monkeypatch.setattr(registry, "operation_lock", track_lock)
    monkeypatch.setattr(sd.target_commands, "_infer_dtype", lambda *_args: "simulator")
    monkeypatch.setattr(
        sd.target_commands,
        "_resolve_variant_for_cli",
        lambda *_args: ("default", {"model": "iPhone 17"}, recipe),
    )
    monkeypatch.setattr(sd.target_commands, "validate_device_run", lambda *_args: None)
    monkeypatch.setattr(sd.target_commands, "ensure_fresh_sim", reconcile)
    monkeypatch.setattr(sd.target_commands, "_ios_current_state", lambda *_args: "Shutdown")
    monkeypatch.setattr(sd.target_commands, "ios_boot", boot)
    monkeypatch.setattr(sd.target_commands, "device_run", launch)

    assert sd.target_commands.cmd_run(tmp_path, registry, None, None) == 0
    target = str(tmp_path.resolve())
    assert events == [("enter", target), ("exit", target)]


@pytest.mark.parametrize("ambient_port", [None, "8081"])
def test_run_provisions_every_resource_into_real_custom_child(
    tmp_path, registry, monkeypatch, ambient_port
):
    if ambient_port is None:
        monkeypatch.delenv("RCT_METRO_PORT", raising=False)
    else:
        monkeypatch.setenv("RCT_METRO_PORT", ambient_port)
    monkeypatch.setenv("SPLASHDOWN_TEST_KEEP", "inherited")
    script = (
        "import json, os, pathlib; "
        "pathlib.Path('child.json').write_text(json.dumps({k: os.environ[k] for k in "
        "['RCT_METRO_PORT', 'URL', 'TAG', 'SPLASHDOWN_TEST_KEEP']})); raise SystemExit(7)"
    )
    command = shlex.join([sys.executable, "-c", script])
    (tmp_path / sd.RECIPE_NAME).write_text(
        f"[project]\nrun = {json.dumps(command)}\n"
        '[targets.device.pixel]\nplatform = "android"\nid = "PXL1234"\n'
        '[resources.RCT_METRO_PORT]\ntype = "port"\nrange = [18961, 18970]\n'
        '[resources.URL]\ntype = "template"\ntemplate = "http://example.test:{{RCT_METRO_PORT}}"\n'
        'writer = "envfile=mobile.env"\n'
        '[resources.TAG]\ntype = "set"\ndefault = "with spaces"\nwriter = "none"\n'
    )
    monkeypatch.setattr(
        sd.device_claims,
        "discover_physical_snapshot",
        lambda *_args, **_kwargs: ({"id": "PXL1234", "name": "Pixel", "platform": "android"},),
    )

    assert sd.cmd_run(tmp_path, registry, "device", "pixel") == 7

    resolved = registry.all_for(str(tmp_path.resolve()))
    assert json.loads((tmp_path / "child.json").read_text()) == {
        **resolved,
        "SPLASHDOWN_TEST_KEEP": "inherited",
    }
    assert (tmp_path / "mobile.env").read_text().strip() == f"URL={resolved['URL']}"
    assert (
        f"RCT_METRO_PORT={resolved['RCT_METRO_PORT']}" in (tmp_path / sd.ENV_FILE_NAME).read_text()
    )
    assert os.environ.get("RCT_METRO_PORT") == ambient_port


def test_run_rejects_symlinked_output_before_device_lifecycle(tmp_path, registry, monkeypatch):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[project]\nrun = "true"\n'
        '[targets.simulator.default]\nmodel = "iPhone 17"\n'
        '[resources.VALUE]\ntype = "set"\ndefault = "new value"\n'
    )
    other = tmp_path / "user.env"
    other.write_text("user content\n")
    (tmp_path / sd.ENV_FILE_NAME).symlink_to(other)
    monkeypatch.setattr(
        sd.target_commands,
        "ensure_fresh_sim",
        lambda *_args: pytest.fail("device lifecycle started after unsafe output"),
    )

    with pytest.raises(ValueError, match="symlink"):
        sd.cmd_run(tmp_path, registry, "simulator", "default")

    assert other.read_text() == "user content\n"


@pytest.mark.parametrize("action", ["start", "stop", "destroy"])
def test_short_device_lifecycle_actions_hold_operation_lock(
    tmp_path, registry, monkeypatch, action
):
    from contextlib import contextmanager

    active = False
    mutations = []
    recipe = sd.Recipe({}, tmp_path / sd.RECIPE_NAME)

    @contextmanager
    def track_lock(_target):
        nonlocal active
        active = True
        yield
        active = False

    def mutate(*_args):
        assert active is True
        mutations.append(action)

    monkeypatch.setattr(registry, "operation_lock", track_lock)
    monkeypatch.setattr(sd.target_commands, "_infer_dtype", lambda *_args: "simulator")
    monkeypatch.setattr(
        sd.target_commands,
        "_resolve_variant_for_cli",
        lambda *_args: ("default", {"model": "iPhone 17"}, recipe),
    )
    if action == "start":
        monkeypatch.setattr(
            sd.target_commands,
            "ensure_fresh_sim",
            lambda *_args, **_kwargs: {"kind": "ios", "udid": "UDID", "name": "sim"},
        )
        monkeypatch.setattr(sd.target_commands, "_ios_current_state", lambda *_args: "Shutdown")
        monkeypatch.setattr(sd.target_commands, "ios_boot", mutate)
        assert sd.target_commands.cmd_start(tmp_path, registry, None, None) == 0
    elif action == "stop":
        registry.set_device(
            str(tmp_path.resolve()), "simulator", "default", "UDID", "iPhone 17", "18.5"
        )
        monkeypatch.setattr(sd.target_commands, "device_shutdown_row", mutate)
        assert sd.target_commands.cmd_stop(tmp_path, registry, None, None) == 0
    else:
        registry.set_device(
            str(tmp_path.resolve()), "simulator", "default", "UDID", "iPhone 17", "18.5"
        )
        monkeypatch.setattr(sd.target_commands, "device_destroy_row", mutate)
        assert sd.target_commands.cmd_destroy(tmp_path, registry, None, None, yes=True) == 0

    assert mutations == [action]


def test_android_start_uses_registry_state_directory(tmp_path, registry, monkeypatch):
    recipe = sd.Recipe({}, tmp_path / sd.RECIPE_NAME)
    captured = {}

    monkeypatch.setattr(sd.target_commands, "_infer_dtype", lambda *_args: "emulator")
    monkeypatch.setattr(
        sd.target_commands,
        "_resolve_variant_for_cli",
        lambda *_args: ("default", {"device": "pixel_9"}, recipe),
    )
    monkeypatch.setattr(
        sd.target_commands,
        "ensure_fresh_sim",
        lambda *_args, **_kwargs: sd.AndroidDestination("demo", None, owned=True),
    )

    def boot(name, *, state_dir):
        captured["call"] = (name, state_dir)
        return "emulator-5554"

    monkeypatch.setattr(sd.target_commands, "android_boot", boot)

    assert sd.target_commands.cmd_start(tmp_path, registry, None, None) == 0
    assert captured["call"] == ("demo", registry.state_dir)


def test_cli_devices_lists_physical_status(tmp_path, monkeypatch, capsys):
    _write_physical_recipe(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _stub_physical(monkeypatch, ios=[_IPHONE])
    monkeypatch.setattr(sd.device_claims, "_ios_physical_devices", lambda **_kwargs: [_IPHONE])
    monkeypatch.setattr(sd.device_claims, "_android_physical_devices", lambda **_kwargs: [])
    rc = sd.main(["--cwd", str(tmp_path), "target"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "default" in out
    assert "connected" in out


def test_target_inventory_recognizes_typed_ambiguity(tmp_path, monkeypatch, capsys):
    _write_physical_recipe(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(
        sd.device_claims,
        "_ios_physical_devices",
        lambda **_kwargs: [{**_IPHONE, "error": "Conflicting transport records"}],
    )
    monkeypatch.setattr(sd.device_claims, "_android_physical_devices", lambda **_kwargs: [])
    assert sd.main(["--cwd", str(tmp_path), "target", "--format", "json"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    assert inventory[0]["connection"] == "ambiguous"


def test_device_add_physical_writes_id_and_platform(tmp_path):
    (tmp_path / sd.RECIPE_NAME).write_text("")
    sd.target_add(tmp_path, "device", "my-phone", {"id": "ABC123", "platform": "ios"})
    text = (tmp_path / "splashdown.local.toml").read_text()
    assert "[targets.device.my-phone]" in text
    assert 'id = "ABC123"' in text
    assert 'platform = "ios"' in text


def test_ios_native_run_physical_uses_devicectl(tmp_path, monkeypatch):
    monkeypatch.setattr(sd.capabilities.sys, "platform", "darwin")

    # Build a fake .app with an Info.plist so the run path reaches install/launch.
    app = tmp_path / "Demo.app"
    app.mkdir()
    import plistlib

    with (app / "Info.plist").open("wb") as f:
        plistlib.dump({"CFBundleIdentifier": "com.demo"}, f)

    recipe = sd.Recipe(
        {"project": {"ios": {"scheme": "Demo", "project": "Demo.xcodeproj"}}},
        tmp_path / "splashdown.toml",
    )
    calls = []
    monkeypatch.setattr(sd.runners.subprocess, "call", lambda args, **k: calls.append(args) or 0)
    monkeypatch.setattr(sd.runners, "call_finite", lambda args, **k: calls.append(args) or 0)

    class _Done:
        stdout = json.dumps(
            [{"buildSettings": {"BUILT_PRODUCTS_DIR": str(tmp_path), "WRAPPER_NAME": "Demo.app"}}]
        )

    monkeypatch.setattr(sd.runners.subprocess, "run", lambda *a, **k: _Done())

    info = {"kind": "ios", "udid": "00008-PHONE", "physical": True}
    rc = sd.runners._ios_native_run(tmp_path, recipe, info)
    assert rc == 0
    flat = [" ".join(c) for c in calls]
    assert any("devicectl" in c and "install" in c for c in flat)
    assert any("devicectl" in c and "launch" in c for c in flat)
    assert not any("simctl" in c for c in flat)


@pytest.mark.parametrize(
    ("runner", "info", "expected"),
    [
        (
            sd.runners._flutter_run,
            {"kind": "android", "serial": "emulator-5554"},
            ("flutter", "install Flutter"),
        ),
        (
            sd.runners._rn_run,
            {"kind": "android", "serial": "emulator-5554"},
            ("node", "install Node.js"),
        ),
    ],
)
def test_framework_missing_launcher_is_capability_error(
    tmp_path, monkeypatch, runner, info, expected
):
    recipe = sd.Recipe({}, tmp_path / sd.RECIPE_NAME)
    monkeypatch.setattr(
        sd.runners.subprocess,
        "call",
        lambda *args, **kwargs: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )

    capability, message = expected
    with pytest.raises(sd.CapabilityError, match=message) as raised:
        runner(tmp_path, recipe, info)

    assert raised.value.capability == capability


def test_ios_native_build_requires_macos_before_launch(tmp_path, monkeypatch):
    recipe = sd.Recipe(
        {"project": {"ios": {"scheme": "Demo", "project": "Demo.xcodeproj"}}},
        tmp_path / sd.RECIPE_NAME,
    )
    monkeypatch.setattr(sd.capabilities.sys, "platform", "linux")
    monkeypatch.setattr(
        sd.runners.subprocess,
        "call",
        lambda *args, **kwargs: pytest.fail("xcodebuild launched"),
    )

    with pytest.raises(
        sd.CapabilityError, match="iOS native build support requires macOS and Xcode"
    ):
        sd.runners._ios_native_run(tmp_path, recipe, {"kind": "ios", "udid": "UDID"})


def test_ios_native_missing_xcodebuild_is_capability_error(tmp_path, monkeypatch):
    recipe = sd.Recipe(
        {"project": {"ios": {"scheme": "Demo", "project": "Demo.xcodeproj"}}},
        tmp_path / sd.RECIPE_NAME,
    )
    monkeypatch.setattr(sd.capabilities.sys, "platform", "darwin")
    monkeypatch.setattr(
        sd.runners.subprocess,
        "call",
        lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("denied")),
    )

    with pytest.raises(sd.CapabilityError, match="install Xcode") as raised:
        sd.runners._ios_native_run(tmp_path, recipe, {"kind": "ios", "udid": "UDID"})

    assert raised.value.capability == "ios"


def test_android_native_missing_gradle_is_capability_error(tmp_path, monkeypatch):
    recipe = sd.Recipe(
        {"project": {"android": {"application_id": "com.demo"}}},
        tmp_path / sd.RECIPE_NAME,
    )
    monkeypatch.setattr(
        sd.runners.subprocess,
        "call",
        lambda *args, **kwargs: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )

    with pytest.raises(sd.CapabilityError, match="install Gradle or add") as raised:
        sd.runners._android_native_run(
            tmp_path, recipe, {"kind": "android", "serial": "emulator-5554"}
        )

    assert raised.value.capability == "gradle"


def test_android_native_missing_adb_is_capability_error(tmp_path, monkeypatch):
    recipe = sd.Recipe(
        {"project": {"android": {"application_id": "com.demo"}}},
        tmp_path / sd.RECIPE_NAME,
    )

    def missing_adb(args, **_kwargs):
        raise FileNotFoundError(f"missing: {args[0]}")

    monkeypatch.setattr(sd.runners.subprocess, "call", lambda *args, **kwargs: 0)
    monkeypatch.setattr(sd.device_tools.subprocess, "check_output", missing_adb)

    with pytest.raises(sd.CapabilityError, match="install Android SDK platform-tools") as raised:
        sd.runners._android_native_run(
            tmp_path, recipe, {"kind": "android", "serial": "emulator-5554"}
        )

    assert raised.value.capability == "android"


def test_fixed_launcher_nonzero_exit_is_returned(tmp_path, monkeypatch):
    monkeypatch.setattr(sd.runners.subprocess, "call", lambda *args, **kwargs: 7)

    assert (
        sd.runners._flutter_run(
            tmp_path,
            sd.Recipe({}, tmp_path / sd.RECIPE_NAME),
            {"kind": "android", "serial": "emulator-5554"},
        )
        == 7
    )


def test_custom_run_missing_command_returns_shell_status(tmp_path):
    recipe = sd.Recipe(
        {"project": {"run": "splashdown-command-that-does-not-exist"}},
        tmp_path / sd.RECIPE_NAME,
    )

    rc = sd.runners.run_custom_command(
        tmp_path, recipe, {"kind": "android", "serial": "emulator-5554"}
    )

    assert rc == 127


def test_device_add_writes_nested_table(tmp_path):
    sd.target_add(tmp_path, "simulator", "repro-bug", {"model": "iPhone 16", "ios": "17.5"})
    text = (tmp_path / "splashdown.local.toml").read_text()
    assert "[targets.simulator.repro-bug]" in text
    assert 'model = "iPhone 16"' in text
    assert 'ios = "17.5"' in text


def test_device_add_refuses_symlinked_local_config(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside-add.toml"
    original = "# outside checkout\n"
    outside.write_text(original)
    (tmp_path / sd.LOCAL_NAME).symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        sd.target_add(tmp_path, "simulator", "repro", {"model": "iPhone 17"})

    assert outside.read_text() == original


def test_device_add_rejects_collision_with_local(tmp_path):
    sd.target_add(tmp_path, "simulator", "repro", {"model": "A"})
    with pytest.raises(sd.DeviceError, match="already exists"):
        sd.target_add(tmp_path, "simulator", "repro", {"model": "B"})


def test_device_add_rejects_collision_with_recipe(tmp_path):
    (tmp_path / "splashdown.toml").write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    with pytest.raises(sd.DeviceError, match="recipe"):
        sd.target_add(tmp_path, "simulator", "default", {"model": "iPhone 16"})


def test_device_add_rejects_bad_type(tmp_path):
    with pytest.raises(sd.DeviceError, match="type"):
        sd.target_add(tmp_path, "not-a-type", "default", {})


def test_device_add_rejects_bad_variant(tmp_path):
    with pytest.raises(sd.DeviceError, match="variant"):
        sd.target_add(tmp_path, "simulator", "has spaces", {"model": "X"})


@pytest.mark.parametrize(
    ("dtype", "fields"),
    [
        ("simulator", {"device": "pixel_9"}),
        ("emulator", {"ios": "latest"}),
        ("device", {"model": "iPhone 17"}),
    ],
)
def test_device_add_rejects_incompatible_fields_before_writing(tmp_path, dtype, fields):
    with pytest.raises(sd.DeviceError, match="unknown field"):
        sd.target_add(tmp_path, dtype, "default", fields)
    assert not (tmp_path / "splashdown.local.toml").exists()


def test_cli_target_add_rejects_incompatible_flags_cleanly(tmp_path, capsys):
    rc = sd.main(
        [
            "--cwd",
            str(tmp_path),
            "target",
            "add",
            "simulator",
            "default",
            "--device",
            "pixel_9",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "unknown field `device`" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "splashdown.local.toml").exists()


def test_cli_target_add_writes_local_fields(tmp_path):
    rc = sd.main(
        [
            "--cwd",
            str(tmp_path),
            "target",
            "add",
            "emulator",
            "pixel",
            "--device=pixel_9",
            "--image=system-images;android-35;google_apis;arm64-v8a",
            "--name=pixel-local",
        ]
    )
    assert rc == 0
    local = sd.LocalConfig.load(tmp_path / sd.LOCAL_NAME)
    assert local.targets["emulator"]["pixel"] == {
        "device": "pixel_9",
        "image": "system-images;android-35;google_apis;arm64-v8a",
        "name": "pixel-local",
    }


def test_device_remove_strips_local_variant(tmp_path):
    sd.target_add(tmp_path, "simulator", "repro", {"model": "X"})
    sd.target_add(tmp_path, "simulator", "other", {"model": "Y"})
    sd.target_remove(tmp_path, "simulator", "repro")
    lc = sd.LocalConfig.load(tmp_path / "splashdown.local.toml")
    assert "repro" not in lc.targets.get("simulator", {})
    assert "other" in lc.targets["simulator"]


def test_device_remove_refuses_recipe_variant(tmp_path):
    (tmp_path / "splashdown.toml").write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    with pytest.raises(sd.DeviceError, match="recipe"):
        sd.target_remove(tmp_path, "simulator", "default")


def test_device_remove_errors_when_missing(tmp_path):
    with pytest.raises(sd.DeviceError, match="no target"):
        sd.target_remove(tmp_path, "simulator", "ghost")


def test_target_add_global_writes_config(tmp_path):
    rc = sd.main(
        [
            "--cwd",
            str(tmp_path),
            "target",
            "add",
            "device",
            "my-iphone",
            "--platform=ios",
            "--id=00008-PHONE",
            "--global",
        ]
    )
    assert rc == 0
    gc = sd.GlobalConfig.load(sd._global_config_path())
    assert gc.targets["device"]["my-iphone"]["platform"] == "ios"
    assert not (tmp_path / sd.LOCAL_NAME).exists()


def test_target_remove_global(tmp_path):
    sd.global_target_add("device", "my-iphone", {"platform": "ios", "id": "00008-PHONE"})
    rc = sd.main(["--cwd", str(tmp_path), "target", "remove", "device", "my-iphone", "--global"])
    assert rc == 0
    assert "my-iphone" not in sd.GlobalConfig.load(sd._global_config_path()).targets.get(
        "device", {}
    )


def test_target_list_marks_global_source(tmp_path, monkeypatch, capsys):
    _stub_physical(monkeypatch, ios=[_IPHONE])
    sd.global_target_add("device", "my-iphone", {"platform": "ios", "id": "00008-PHONE"})
    assert sd.main(["--cwd", str(tmp_path), "target"]) == 0
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "my-iphone" in ln)
    assert "  global  " in line


def test_target_list_annotates_shadowed_global(tmp_path, monkeypatch, capsys):
    _stub_physical(monkeypatch, ios=[_IPHONE])
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.device.my-iphone]\nplatform = "ios"\nid = "00008-PHONE"\n'
    )
    sd.global_target_add("device", "my-iphone", {"platform": "android", "id": "PXL1234"})
    assert sd.main(["--cwd", str(tmp_path), "target"]) == 0
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "my-iphone" in ln)
    assert "shadows global" in line


def test_global_device_resolves_in_repo_with_no_targets(tmp_path):
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[targets.device.my-iphone]\nplatform = "ios"\nid = "00008-PHONE"\n')
    assert sd.target_commands._declared_target_types(tmp_path) == ["device"]
    variant, spec, _ = sd.target_commands._resolve_variant_for_cli(tmp_path, "device", None)
    assert variant == "my-iphone"
    assert spec["platform"] == "ios"


def test_target_refresh_aborts_on_malformed_global(tmp_path, registry):
    registry.set_device(str(tmp_path), "simulator", "default", "UDID1", "iPhone 17", "18.0")
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[targets.bogus.x]\n")
    with pytest.raises(ValueError, match="unknown target type"):
        sd.cmd_target_refresh(registry)
    # the row must survive — a malformed global config must never reap devices
    assert registry.get_device(str(tmp_path), "simulator", "default") is not None


def test_target_refresh_preflights_all_local_configs_before_mutation(
    tmp_path, registry, monkeypatch
):
    defunct = tmp_path / "gone"
    malformed = tmp_path / "malformed"
    malformed.mkdir()
    (malformed / sd.LOCAL_NAME).write_text("[targets.simulator.default\n")
    registry.set_device(str(defunct), "simulator", "default", "UDID-GONE", "iPhone 17", "18.0")
    registry.set_device(str(malformed), "simulator", "default", "UDID-LIVE", "iPhone 17", "18.0")
    destroyed: list[str] = []
    monkeypatch.setattr(sd.devices, "ios_destroy", destroyed.append)

    with pytest.raises(ValueError, match="invalid TOML"):
        sd.cmd_target_refresh(registry)

    assert destroyed == []
    assert {row.udid for row in registry.all_devices()} == {"UDID-GONE", "UDID-LIVE"}


def test_global_device_does_not_break_inference_in_mobile_project(tmp_path):
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[targets.device.my-iphone]\nplatform = "ios"\nid = "00008-PHONE"\n')
    assert sd.target_commands._infer_dtype(tmp_path, None) == "simulator"


def test_exact_global_variant_selects_device_type_in_mobile_project(tmp_path):
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[targets.device.iphone17]\nplatform = "ios"\nid = "00008-PHONE"\n')

    assert sd.target_commands._infer_dtype(tmp_path, None, "iphone17") == "device"


def test_exact_variant_shared_by_target_types_requires_explicit_type(tmp_path):
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.shared]\nmodel = "iPhone 17"\n')
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[targets.device.shared]\nplatform = "ios"\nid = "00008-PHONE"\n')

    with pytest.raises(sd.DeviceError, match="variant `shared` exists under multiple target types"):
        sd.target_commands._infer_dtype(tmp_path, None, "shared")


@pytest.mark.parametrize("verb", ["start", "stop", "destroy"])
def test_cli_lifecycle_accepts_unique_global_variant_shorthand(tmp_path, monkeypatch, verb):
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[targets.device.iphone17]\nplatform = "ios"\nid = "00008-PHONE"\n')
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _stub_physical(monkeypatch, ios=[_IPHONE])

    assert sd.main(["--cwd", str(tmp_path), verb, "iphone17"]) == 0


def test_global_device_type_prefix_stays_project_scoped(tmp_path):
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[targets.device.my-iphone]\nplatform = "ios"\nid = "00008-PHONE"\n')
    from argparse import Namespace

    args = Namespace(cwd=str(tmp_path), dtype="d", variant=None)
    sd.cli._normalize_device_args(args)
    assert args.dtype is None
    assert args.variant == "d"


def test_remove_global_sourced_sim_without_global_flag_does_not_destroy(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    sd.global_target_add("simulator", "gsim", {"model": "iPhone 15"})
    destroyed: list = []
    monkeypatch.setattr(sd.target_commands, "device_destroy_row", destroyed.append)
    rc = sd.main(["--cwd", str(tmp_path), "target", "remove", "simulator", "gsim"])
    assert rc == 1
    assert destroyed == []
    assert "global variant" in capsys.readouterr().err


def test_load_variant_spec_loud_on_malformed_global(tmp_path):
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[targets.bogus.x]\n")
    with pytest.raises(ValueError, match="unknown target type"):
        sd.target_commands._load_variant_spec(tmp_path, "simulator", "default")


def test_target_list_annotates_local_shadowing_global(tmp_path, monkeypatch, capsys):
    (tmp_path / sd.RECIPE_NAME).write_text("")
    _stub_physical(monkeypatch, ios=[_IPHONE])
    sd.target_add(tmp_path, "device", "my-iphone", {"platform": "ios", "id": "00008-PHONE"})
    sd.global_target_add("device", "my-iphone", {"platform": "android", "id": "PXL1234"})
    assert sd.main(["--cwd", str(tmp_path), "target"]) == 0
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "my-iphone" in ln)
    assert "  local (shadows global)  " in line


def test_target_refresh_keeps_global_sourced_sim(tmp_path, registry, monkeypatch):
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    p = sd._global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[targets.simulator.gsim]\nmodel = "iPhone 15"\n')
    registry.set_device(str(tmp_path), "simulator", "gsim", "UDID-G", "iPhone 15", "18.0")
    monkeypatch.setattr(sd.devices, "_ios_udid_exists", lambda u: True)
    monkeypatch.setattr(sd.devices, "_ios_latest_runtime_version", lambda: "18.0")
    assert sd.cmd_target_refresh(registry) == 0
    assert registry.get_device(str(tmp_path), "simulator", "gsim") is not None


def test_scanner_rn_declares_default_ios_variant(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies":{"react-native":"0.83"}}')
    sd.cmd_init(tmp_path)
    recipe = sd.Recipe.load(tmp_path / "splashdown.toml")
    assert "default" in recipe.targets.get("simulator", {})
    assert recipe.targets["simulator"]["default"]["model"]
    assert "SIM_NAME" not in recipe.resources


def test_scanner_flutter_declares_both_defaults(tmp_path):
    (tmp_path / "pubspec.yaml").write_text("name: demo\n")
    sd.cmd_init(tmp_path)
    recipe = sd.Recipe.load(tmp_path / "splashdown.toml")
    assert "default" in recipe.targets.get("simulator", {})
    assert "default" in recipe.targets.get("emulator", {})
    assert "SIM_NAME" not in recipe.resources


def test_local_skeleton_documents_additions(tmp_path):
    sd.cmd_init(tmp_path)
    text = (tmp_path / "splashdown.local.toml").read_text()
    assert "additional" in text.lower() or "additions" in text.lower()
    assert "simulator" in text
    assert "splash target add" in text


def test_init_defaults_to_splashdown_env(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    report = sd.cmd_init(tmp_path)
    recipe = sd.Recipe.load(tmp_path / "splashdown.toml")
    assert report.env_file == "splashdown.env"
    assert recipe.env_file == "splashdown.env"
    assert "env_file" not in recipe.project


def test_init_leaves_an_existing_dotenv_file_unselected(tmp_path):
    (tmp_path / ".env").write_text("EXISTING=1\n")
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path)

    recipe = sd.Recipe.load(tmp_path / "splashdown.toml")
    assert recipe.env_file == "splashdown.env"
    assert all("writer" not in spec for spec in recipe.resources.values())


def test_init_env_file_persists_the_destination(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    report = sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    recipe = sd.Recipe.load(tmp_path / "splashdown.toml")
    assert recipe.project["env_file"] == ".env"
    assert recipe.env_file == ".env"
    assert report.env_file == ".env"


def test_init_env_file_accepts_a_nested_destination(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file="apps/web/.env"))

    assert sd.Recipe.load(tmp_path / "splashdown.toml").env_file == "apps/web/.env"


@pytest.mark.parametrize("given", ["./.env", ".env ", "./././.env"])
def test_init_env_file_persists_one_canonical_spelling(tmp_path, given):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    report = sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=given))

    assert sd.Recipe.load(tmp_path / "splashdown.toml").project["env_file"] == ".env"
    assert report.env_file == ".env"


def test_init_env_file_with_a_dot_prefix_wires_mise_once(tmp_path):
    (tmp_path / "mise.toml").write_text('[tools]\nnode = "22"\n')
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file="./.env"))
    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file="./.env", overwrite=True))

    assert (tmp_path / "mise.toml").read_text().count(".env") == 1


def test_init_env_file_with_a_dot_prefix_reuses_a_user_direnv_directive(tmp_path):
    (tmp_path / ".envrc").write_text("dotenv_if_exists .env\n")
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file="./.env"))

    assert (tmp_path / ".envrc").read_text() == "dotenv_if_exists .env\n"


def test_deinit_unwires_a_dot_prefixed_env_file_from_mise(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "mise.toml").write_text('[tools]\nnode = "22"\n')
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file="./.env"))

    sd.main(["--cwd", str(tmp_path), "deinit"])

    assert ".env" not in (tmp_path / "mise.toml").read_text()


@pytest.mark.parametrize("bad", ["../escape.env", "/tmp/escape.env", "", "C:\\escape.env"])
def test_init_env_file_rejects_escaping_paths_before_writing(tmp_path, bad):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    with pytest.raises(ValueError, match="--env-file"):
        sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=bad))

    assert not (tmp_path / "splashdown.toml").exists()
    assert not (tmp_path.parent / "escape.env").exists()


def test_init_reports_destination_and_managed_keys_without_values(tmp_path, capsys):
    (tmp_path / ".env").write_text("PORT=3000\nDATABASE_URL=postgres://secret\n")
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    report = sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    err = capsys.readouterr().err
    assert "env output\t→ .env" in err
    assert "PORT" in report.managed_keys
    assert ".env already sets PORT" in err
    assert "3000" not in err
    assert "postgres://secret" not in err


def test_init_reports_the_destination_in_json(tmp_path, capsys):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"), output_format="json")

    payload = json.loads(capsys.readouterr().out)
    assert payload["output"]["env_file"] == ".env"
    assert "PORT" in payload["output"]["managed"]


def test_init_rejects_an_ambiguous_duplicate_key_in_the_destination(tmp_path):
    (tmp_path / ".env").write_text("PORT=3000\nPORT=3001\n")
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    with pytest.raises(ValueError, match="assigns `PORT` more than once"):
        sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    assert not (tmp_path / "splashdown.toml").exists()


def test_init_ignores_a_custom_destination_and_not_the_default(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    text = (tmp_path / ".gitignore").read_text()
    assert "/.env" in text
    assert "splashdown.env" not in text
    assert "updated .gitignore (+/splashdown.local.toml, +/.env)" in capsys.readouterr().err


def test_init_reuses_an_effective_rule_for_the_destination(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("*.env\n")
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    text = (tmp_path / ".gitignore").read_text()
    assert text.count(".env") == 1
    assert "/.env" not in text
    assert "/splashdown.local.toml" in text


def test_init_is_idempotent_across_repeated_runs(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))
    first = (tmp_path / ".gitignore").read_text()
    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env", overwrite=True))

    assert (tmp_path / ".gitignore").read_text() == first


def test_init_reports_a_tracked_destination_without_untracking_it(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".env").write_text("")
    subprocess.run(["git", "add", ".env"], cwd=tmp_path, check=True)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    assert ".env is tracked by git" in capsys.readouterr().err
    tracked = subprocess.check_output(["git", "ls-files"], cwd=tmp_path, text=True).split()
    assert tracked == [".env"]


def test_init_reports_when_git_cannot_answer(tmp_path, capsys):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    err = capsys.readouterr().err
    assert "git could not report ignore status (not a git repository)" in err
    assert "/.env" in (tmp_path / ".gitignore").read_text()


def test_init_loader_none_configures_the_destination_and_wires_nothing(tmp_path, capsys):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"), loader_override="none")

    assert sd.Recipe.load(tmp_path / "splashdown.toml").env_file == ".env"
    assert not (tmp_path / "mise.toml").exists()
    assert not (tmp_path / ".envrc").exists()
    assert not (tmp_path / "devbox.json").exists()
    assert "no shell loader — .env is generated" in capsys.readouterr().err


def test_init_wires_mise_to_the_chosen_destination(tmp_path):
    (tmp_path / "mise.toml").write_text('[tools]\nnode = "22"\n')
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    text = (tmp_path / "mise.toml").read_text()
    assert '".env"' in text
    assert "splashdown.env" not in text


def test_init_wires_direnv_to_the_chosen_destination(tmp_path):
    (tmp_path / ".envrc").write_text("use node\n")
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    text = (tmp_path / ".envrc").read_text()
    assert "dotenv_if_exists .env" in text
    assert "use node" in text
    assert "splashdown.env" not in text


def test_init_wires_devbox_to_the_chosen_destination(tmp_path):
    (tmp_path / "devbox.json").write_text('{"packages":[]}')
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    text = (tmp_path / "devbox.json").read_text()
    assert "source .env" in text
    assert "splashdown.env" not in text


def test_init_reuses_a_user_directive_that_already_names_the_destination(tmp_path, capsys):
    (tmp_path / ".envrc").write_text("dotenv_if_exists .env\n")
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    assert (tmp_path / ".envrc").read_text() == "dotenv_if_exists .env\n"
    assert "reusing the .envrc directive for .env" in capsys.readouterr().err


def test_none_loader_wire_is_noop(tmp_path):
    assert sd.LOADERS["none"].detect(tmp_path) is False
    sd.LOADERS["none"].wire(tmp_path, sd.ENV_FILE_NAME)
    assert not (tmp_path / "mise.toml").exists()
    assert not (tmp_path / ".envrc").exists()


def test_profile_registry_exists_and_is_dict_of_str_to_profile():
    assert isinstance(sd.PROFILES, dict)
    for name, p in sd.PROFILES.items():
        assert isinstance(name, str)
        assert isinstance(p, sd.Profile)


def test_scanner_falls_back_to_unknown_when_no_profile_matches(tmp_path):
    inv = sd.Scanner().scan(tmp_path)
    assert all(app.profile == "unknown" for app in inv.apps)


def test_vite_profile_detects_vite_config_ts(tmp_path):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    p = sd.PROFILES["vite"]
    assert p.detect(tmp_path) is True


def test_vite_profile_detects_vite_config_js(tmp_path):
    (tmp_path / "vite.config.js").write_text("module.exports = {}")
    assert sd.PROFILES["vite"].detect(tmp_path) is True


def test_vite_profile_does_not_detect_without_config(tmp_path):
    assert sd.PROFILES["vite"].detect(tmp_path) is False


def test_vite_profile_emits_web_dev_port_resource(tmp_path):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    res = sd.PROFILES["vite"].resources(app)
    assert "WEB_DEV_PORT" in res
    assert res["WEB_DEV_PORT"]["type"] == "port"
    assert res["WEB_DEV_PORT"]["range"] == [5174, 5200]


def test_vite_profile_emits_api_dev_port_when_proxy_present(tmp_path):
    (tmp_path / "vite.config.ts").write_text(
        'export default { server: { proxy: { "/api": "http://localhost:9081" } } }'
    )
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    res = sd.PROFILES["vite"].resources(app)
    assert "API_DEV_PORT" in res
    assert res["API_DEV_PORT"]["type"] == "template"
    assert res["API_DEV_PORT"]["template"] == "{{ PORT }}"


def test_vite_profile_skips_api_dev_port_when_no_proxy(tmp_path):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    res = sd.PROFILES["vite"].resources(app)
    assert "API_DEV_PORT" not in res


def test_vite_wiring_check_accepts_loadenv_inherited_values(tmp_path):
    (tmp_path / "vite.config.ts").write_text("""
import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "");
  return { server: { port: Number(env.WEB_DEV_PORT ?? 5173) } };
});
""")
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    checks = sd.PROFILES["vite"].wiring_checks(app, "splashdown.env")
    check = next(c for c in checks if c.id == "vite-port-wired")
    status, _ = check.detect(tmp_path)
    assert status == "ok"


def test_vite_wiring_check_autofix_swaps_loadenv_for_process_env(tmp_path):
    (tmp_path / "vite.config.ts").write_text("""\
import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "VITE_");
  const webPort = Number(env.WEB_DEV_PORT ?? 5173);
  return { server: { port: webPort } };
});
""")
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    check = next(
        c
        for c in sd.PROFILES["vite"].wiring_checks(app, "splashdown.env")
        if c.id == "vite-port-wired"
    )
    check.autofix(tmp_path)
    text = (tmp_path / "vite.config.ts").read_text()
    assert "process.env.WEB_DEV_PORT" in text
    status, _ = check.detect(tmp_path)
    assert status == "ok"


_VITE_LOAD_ENV_CONFIG = """\
import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "");
  return { server: { port: Number(env.WEB_DEV_PORT ?? 5173) } };
});
"""


def _vite_process_env_check(tmp_path, env_file: str):
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    return next(
        c for c in sd.PROFILES["vite"].wiring_checks(app, env_file) if c.id == "vite-port-wired"
    )


def test_vite_loadenv_accepts_inherited_values_with_a_dotenv_destination(tmp_path):
    (tmp_path / "vite.config.ts").write_text(_VITE_LOAD_ENV_CONFIG)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path) == (
        "ok",
        "server.port consumes WEB_DEV_PORT from the inherited environment or native loadEnv",
    )

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == _VITE_LOAD_ENV_CONFIG


def test_vite_loadenv_accepts_inherited_values_for_a_destination_vite_does_not_load(tmp_path):
    (tmp_path / "vite.config.ts").write_text(_VITE_LOAD_ENV_CONFIG)
    check = _vite_process_env_check(tmp_path, "splashdown.env")

    assert check.detect(tmp_path)[0] == "ok"

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == _VITE_LOAD_ENV_CONFIG


def test_vite_loadenv_with_vites_default_prefix_is_still_rewritten(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace(', import.meta.dirname, ""', ", import.meta.dirname")
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path)[0] == "problem"

    check.autofix(tmp_path)
    assert "process.env.WEB_DEV_PORT" in (tmp_path / "vite.config.ts").read_text()


def test_vite_loadenv_from_process_cwd_accepts_inherited_values(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace("import.meta.dirname", "process.cwd()")
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path) == (
        "ok",
        "server.port consumes WEB_DEV_PORT from the inherited environment or native loadEnv",
    )

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_loadenv_through_path_resolve_accepts_inherited_values(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace("import.meta.dirname", "path.resolve(__dirname)")
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path) == (
        "ok",
        "server.port consumes WEB_DEV_PORT from the inherited environment or native loadEnv",
    )

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_loadenv_through_a_local_binding_accepts_inherited_values(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace(
        "export default defineConfig",
        "const envDir = process.cwd();\nexport default defineConfig",
    ).replace("loadEnv(mode, import.meta.dirname,", "loadEnv(mode, envDir,")
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path) == (
        "ok",
        "server.port consumes WEB_DEV_PORT from the inherited environment or native loadEnv",
    )

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_loadenv_through_a_binding_naming_another_directory_accepts_inherited_values(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace(
        "export default defineConfig",
        'const envDir = path.resolve(__dirname, "config");\nexport default defineConfig',
    ).replace("loadEnv(mode, import.meta.dirname,", "loadEnv(mode, envDir,")
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path)[0] == "ok"

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_loadenv_from_another_directory_accepts_inherited_values(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace("import.meta.dirname", '"./config"')
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path)[0] == "ok"

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_loadenv_from_a_subdirectory_of_the_root_accepts_inherited_values(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace("import.meta.dirname", 'path.resolve(__dirname, "env")')
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env")

    assert check.detect(tmp_path)[0] == "ok"

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_loadenv_inherits_independently_of_a_mode_specific_destination(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace("import.meta.dirname", "process.cwd()")
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env.production")

    assert check.detect(tmp_path)[0] == "ok"

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_loadenv_inherits_independently_of_a_development_mode_destination(tmp_path):
    config = _VITE_LOAD_ENV_CONFIG.replace("import.meta.dirname", "process.cwd()")
    (tmp_path / "vite.config.ts").write_text(config)
    check = _vite_process_env_check(tmp_path, ".env.development")

    assert check.detect(tmp_path) == (
        "ok",
        "server.port consumes WEB_DEV_PORT from the inherited environment or native loadEnv",
    )

    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == config


def test_vite_wiring_check_preserves_process_env_fallback_chain(tmp_path):
    # `process.env.X || env.X` is a deliberate shell-then-dotenv fallback. The
    # autofix used to rewrite the second term into a duplicate of the first,
    # silently deleting the dotenv layer.
    original = """\
import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "");
  const webPort = Number(process.env.WEB_DEV_PORT || env.WEB_DEV_PORT || 5173);
  return { server: { port: webPort } };
});
"""
    (tmp_path / "vite.config.ts").write_text(original)
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    check = next(
        c
        for c in sd.PROFILES["vite"].wiring_checks(app, "splashdown.env")
        if c.id == "vite-port-wired"
    )
    status, _ = check.detect(tmp_path)
    assert status == "ok"
    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_text() == original


def test_vite_wiring_check_preserves_unrelated_proxy_env_access(tmp_path):
    (tmp_path / "vite.config.ts").write_text("""\
import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "");
  const webPort = Number(process.env.WEB_DEV_PORT || env.WEB_DEV_PORT || 5173);
  const apiPort = Number(env.API_DEV_PORT ?? 8080);
  return { server: { port: webPort, proxy: { "/api": `http://localhost:${apiPort}` } } };
});
""")
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    check = next(
        c
        for c in sd.PROFILES["vite"].wiring_checks(app, "splashdown.env")
        if c.id == "vite-port-wired"
    )
    assert check.detect(tmp_path)[0] == "ok"
    check.autofix(tmp_path)
    text = (tmp_path / "vite.config.ts").read_text()
    assert "process.env.WEB_DEV_PORT || env.WEB_DEV_PORT" in text
    assert "env.API_DEV_PORT ?? 8080" in text
    assert check.detect(tmp_path)[0] == "ok"


def test_vite_port_wired_check_flags_config_that_never_names_the_port(tmp_path):
    # No server.port wiring at all — the allocated port goes unused, so reporting
    # "ok" would prove absence rather than presence.
    (tmp_path / "vite.config.ts").write_text(
        'import { defineConfig } from "vite";\nexport default defineConfig({ plugins: [] });\n'
    )
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    check = next(
        c
        for c in sd.PROFILES["vite"].wiring_checks(app, "splashdown.env")
        if c.id == "vite-port-wired"
    )
    status, detail = check.detect(tmp_path)
    assert status == "problem"
    assert "WEB_DEV_PORT" in detail
    before = (tmp_path / "vite.config.ts").read_bytes()
    assert check.autofix is not None
    check.autofix(tmp_path)
    assert (tmp_path / "vite.config.ts").read_bytes() == before


@pytest.mark.parametrize(
    "body",
    [
        'export default { server: { port: Number(process.env["WEB_DEV_PORT"]) || 5173 } };\n',
        "const { WEB_DEV_PORT } = process.env;\nexport default { server: { port: WEB_DEV_PORT } };\n",
        "export default { server: { port: Number(process.env.WEB_DEV_PORT) || 5173 } };\n",
    ],
)
def test_vite_checks_pass_on_correctly_wired_configs(tmp_path, body):
    # Bracket access and destructuring are correct wiring; flagging them made
    # `doctor --fix` fail permanently on a working project.
    (tmp_path / "vite.config.ts").write_text(body)
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    for check in sd.PROFILES["vite"].wiring_checks(app, "splashdown.env"):
        assert check.detect(tmp_path)[0] == "ok", check.id
    (tmp_path / sd.RECIPE_NAME).write_text('[project]\nframework = "vite"\n')
    assert sd.cmd_doctor(tmp_path, fix=True) == 0


def test_vite_autofix_repairs_managed_read_and_preserves_proxy(tmp_path):
    (tmp_path / "vite.config.ts").write_text("""\
import { defineConfig, loadEnv } from "vite";
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "VITE_");
  const a = Number(env.WEB_DEV_PORT ?? 1);
  const b = Number(env.API_DEV_PORT ?? 2);
  return { server: { port: a, proxy: { "/api": `http://localhost:${b}` } } };
});
""")
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    check = next(
        c
        for c in sd.PROFILES["vite"].wiring_checks(app, "splashdown.env")
        if c.id == "vite-port-wired"
    )
    check.autofix(tmp_path)
    text = (tmp_path / "vite.config.ts").read_text()
    assert "const a = Number((process.env.WEB_DEV_PORT ?? env.WEB_DEV_PORT) ?? 1);" in text
    assert "const b = Number(env.API_DEV_PORT ?? 2);" in text


def test_vite_wiring_check_idempotent(tmp_path):
    (tmp_path / "vite.config.ts").write_text(
        "export default { server: { port: Number(process.env.WEB_DEV_PORT ?? 5173) } };\n"
    )
    app = sd.AppInventory(name="web", path=tmp_path, profile="vite")
    check = next(
        c
        for c in sd.PROFILES["vite"].wiring_checks(app, "splashdown.env")
        if c.id == "vite-port-wired"
    )
    status, _ = check.detect(tmp_path)
    assert status == "ok"


def test_loader_registry_exists_with_mise():
    assert isinstance(sd.LOADERS, dict)
    assert "mise" in sd.LOADERS
    assert isinstance(sd.LOADERS["mise"], sd.Loader)


def test_mise_loader_wire_creates_mise_toml(tmp_path):
    sd.LOADERS["mise"].wire(tmp_path, sd.ENV_FILE_NAME)
    assert (tmp_path / "mise.toml").exists()
    assert "splashdown.env" in (tmp_path / "mise.toml").read_text()


def test_mise_loader_wire_is_idempotent(tmp_path):
    sd.LOADERS["mise"].wire(tmp_path, sd.ENV_FILE_NAME)
    first = (tmp_path / "mise.toml").read_text()
    sd.LOADERS["mise"].wire(tmp_path, sd.ENV_FILE_NAME)
    assert (tmp_path / "mise.toml").read_text() == first


_TWO_VARIANT_RECIPE = (
    '[targets.simulator.default]\nmodel = "iPhone 17"\n'
    '[targets.simulator.large-screen]\nmodel = "iPhone 17 Pro Max"\n'
)


def test_resolve_variant_for_cli_prefix_resolves(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    (tmp_path / sd.RECIPE_NAME).write_text(_TWO_VARIANT_RECIPE)
    variant, spec, _ = sd.target_commands._resolve_variant_for_cli(tmp_path, "simulator", "lar")
    assert variant == "large-screen"
    assert spec["model"] == "iPhone 17 Pro Max"


def test_resolve_variant_for_cli_prefix_disabled_errors(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg" / "splashdown"
    cfg.mkdir(parents=True)
    (cfg / "config.toml").write_text("[settings]\nprefix_match = false\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    (tmp_path / sd.RECIPE_NAME).write_text(_TWO_VARIANT_RECIPE)
    with pytest.raises(sd.DeviceError, match="no variant `lar`"):
        sd.target_commands._resolve_variant_for_cli(tmp_path, "simulator", "lar")


def test_resolve_variant_for_cli_short_variant_prefix_resolves(tmp_path):
    # `splash run d` in a sim-only project: `d` stays a variant token (not the
    # `device` type) and resolves the `default` variant by prefix.
    (tmp_path / sd.RECIPE_NAME).write_text('[targets.simulator.default]\nmodel = "iPhone 17"\n')
    variant, _, _ = sd.target_commands._resolve_variant_for_cli(tmp_path, "simulator", "d")
    assert variant == "default"


def test_declared_target_types_lists_declared(tmp_path):
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[targets.simulator.default]\nmodel = "iPhone 17"\n[targets.emulator.default]\n'
    )
    assert sorted(sd.target_commands._declared_target_types(tmp_path)) == [
        "emulator",
        "simulator",
    ]


def test_deinit_round_trips_init(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    sd.cmd_init(tmp_path)
    assert (tmp_path / "splashdown.toml").exists()
    assert sd.main(["--cwd", str(tmp_path), "trust"]) == 0
    hook = tmp_path / ".git" / "hooks" / "post-checkout"
    assert hook.exists()
    rc = sd.main(["--cwd", str(tmp_path), "deinit"])
    assert rc == 0
    assert not (tmp_path / "splashdown.toml").exists()
    assert not (tmp_path / "splashdown.local.toml").exists()
    assert not (tmp_path / "mise.toml").exists()
    assert hook.exists()
    assert not (tmp_path / ".gitignore").exists()


def test_deinit_keeps_user_rules_and_the_rule_for_a_retained_local_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    registry = sd.Registry()
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text("node_modules\n*.log\n")
    sd.cmd_init(tmp_path)
    (tmp_path / "splashdown.local.toml").write_text("[settings]\nprefix_match = false\n")

    assert sd.cmd_deinit(tmp_path, registry) == 0

    assert (tmp_path / ".gitignore").read_text() == (
        "node_modules\n*.log\n\n"
        "# >>> splashdown >>>\n/splashdown.local.toml\n# <<< splashdown <<<\n"
    )


def test_deinit_keeps_the_rule_for_a_destination_it_did_not_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    (tmp_path / ".env").write_text("DATABASE_URL=postgres://local\n")
    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))
    sd.main(["--cwd", str(tmp_path)])

    sd.main(["--cwd", str(tmp_path), "deinit"])

    assert (tmp_path / ".env").exists()
    assert "/.env" in (tmp_path / ".gitignore").read_text()
    assert "/splashdown.local.toml" not in (tmp_path / ".gitignore").read_text()


def test_deinit_deletes_generated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    sd.cmd_init(tmp_path)
    sd.main(["--cwd", str(tmp_path)])
    assert (tmp_path / "splashdown.env").exists()
    sd.main(["--cwd", str(tmp_path), "deinit"])
    assert not (tmp_path / "splashdown.env").exists()


def test_deinit_removes_a_destination_holding_undeclared_splashdown_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "splashdown.toml").write_text(
        '[project]\nloader = "none"\n\n'
        '[resources.PORT]\ntype = "port"\nrange = [18801, 18810]\n\n'
        '[resources.DB_NAME]\ntype = "template"\ntemplate = "app_db"\n'
    )
    sd.main(["--cwd", str(tmp_path)])
    assert "DB_NAME=app_db" in (tmp_path / "splashdown.env").read_text()

    (tmp_path / "splashdown.toml").write_text(
        '[project]\nloader = "none"\n\n[resources.PORT]\ntype = "port"\nrange = [18801, 18810]\n'
    )
    sd.main(["--cwd", str(tmp_path), "deinit"])

    assert not (tmp_path / "splashdown.env").exists()


def test_init_ignores_the_default_destination(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path)

    err = capsys.readouterr().err
    assert "updated .gitignore (+/splashdown.local.toml, +/splashdown.env)" in err
    assert (tmp_path / ".gitignore").read_text() == (
        "# >>> splashdown >>>\n/splashdown.local.toml\n/splashdown.env\n# <<< splashdown <<<\n"
    )


def test_deinit_keeps_unrelated_content_in_a_shared_destination(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    (tmp_path / ".env").write_text("DATABASE_URL=postgres://local\n")
    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))
    sd.main(["--cwd", str(tmp_path)])

    sd.main(["--cwd", str(tmp_path), "deinit"])

    assert (tmp_path / ".env").read_text() == "DATABASE_URL=postgres://local\n"


def test_deinit_clears_registry_rows(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    registry.allocate_port(str(co), "METRO", 18081, 18100)
    registry.set_kv(str(co), "ID", "abc")
    registry.allocate_port(str(other), "METRO", 18081, 18100)
    (co / "splashdown.toml").write_text('[project]\nloader = "none"\n')
    sd.cmd_deinit(co, registry)
    assert registry.all_for(str(co)) == {}
    assert registry.all_for(str(other)) != {}


def test_deinit_claim_cleanup_releases_owned_claims_and_addressed_notices(
    tmp_path, registry, capsys
):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / sd.RECIPE_NAME).write_text('[project]\nloader = "none"\n')
    owner = str(checkout.resolve())
    registry.attempt_claim(
        sd.PhysicalClaim(
            "recipe:/repo:device:pixel",
            "android",
            "PXL1234",
            "pixel",
            owner,
            "2026-08-26T09:00:00+00:00",
        )
    )
    registry.add_claim_notices(
        [
            sd.ClaimNotice(
                owner,
                "recipe:/repo:device:iphone",
                "iphone",
                "release",
                "/checkouts/releaser",
                "2026-08-26T10:00:00+00:00",
                "2099-09-25T10:00:00+00:00",
            )
        ]
    )

    assert sd.cmd_deinit(checkout, registry) == 0

    assert registry.all_claims() == ()
    assert registry.consume_claim_notices(owner) == ()
    assert "released 2 registry entries" in capsys.readouterr().err


def test_gc_claim_cleanup_counts_dead_claims_and_dead_or_expired_notices(
    tmp_path, registry, capsys
):
    dead_owner = tmp_path / "dead-owner"
    live_owner = tmp_path / "live-owner"
    dead_owner.mkdir()
    live_owner.mkdir()
    registry.attempt_claim(
        sd.PhysicalClaim(
            "recipe:/repo:device:pixel",
            "android",
            "PXL1234",
            "pixel",
            str(dead_owner),
            "2026-08-26T09:00:00+00:00",
        )
    )
    registry.add_claim_notices(
        [
            sd.ClaimNotice(
                str(dead_owner),
                "recipe:/repo:device:pixel",
                "pixel",
                "transfer",
                str(live_owner),
                "2026-08-26T10:00:00+00:00",
                "2099-09-25T10:00:00+00:00",
            ),
            sd.ClaimNotice(
                str(live_owner),
                "recipe:/repo:device:iphone",
                "iphone",
                "release",
                str(live_owner),
                "2000-01-01T00:00:00+00:00",
                "2000-01-31T00:00:00+00:00",
            ),
            sd.ClaimNotice(
                str(live_owner),
                "recipe:/repo:device:tablet",
                "tablet",
                "transfer",
                str(live_owner),
                "2026-08-26T10:05:00+00:00",
                "2099-09-25T10:05:00+00:00",
            ),
        ]
    )
    dead_owner.rmdir()

    assert sd.target_commands.cmd_gc(registry) == 0

    assert registry.all_claims() == ()
    remaining = registry.consume_claim_notices(str(live_owner))
    assert [notice.target_label for notice in remaining] == ["tablet"]
    assert "gc: removed 3 registry entries" in capsys.readouterr().err


def test_deinit_destroys_simulator_by_udid(tmp_path, registry, monkeypatch):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text('[project]\nloader = "none"\n')
    # The simulator row stores the real UDID in the udid column; teardown must
    # destroy by that UDID, not pass it to a by-name lookup that finds nothing.
    registry.set_device(str(co), "simulator", "default", "ABCD-UDID", "iPhone 17", "18.0")
    destroyed = []
    monkeypatch.setattr(sd.devices, "_ios_udid_exists", lambda u: True)
    monkeypatch.setattr(sd.devices, "ios_shutdown", lambda u: destroyed.append(("shutdown", u)))
    monkeypatch.setattr(sd.devices, "ios_destroy", lambda u: destroyed.append(("destroy", u)))
    sd.cmd_deinit(co, registry)
    assert ("destroy", "ABCD-UDID") in destroyed
    assert registry.devices_for(str(co)) == []


def test_deinit_destroys_emulator_by_name(tmp_path, registry, monkeypatch):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text('[project]\nloader = "none"\n')
    # The emulator row stores the AVD name in the udid column.
    registry.set_device(str(co), "emulator", "default", "pixel_avd", "pixel_9", "android-34")
    destroyed = []
    monkeypatch.setattr(sd.devices, "_android_avd_exists", lambda n: True)
    monkeypatch.setattr(sd.devices, "android_shutdown", lambda n: destroyed.append(("shutdown", n)))
    monkeypatch.setattr(sd.devices, "android_destroy", lambda n: destroyed.append(("destroy", n)))
    sd.cmd_deinit(co, registry)
    assert ("destroy", "pixel_avd") in destroyed
    assert registry.devices_for(str(co)) == []


def test_deinit_continues_when_device_destroy_fails(tmp_path, registry, monkeypatch):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text(
        '[project]\nloader = "none"\n[resources.X]\ntype = "template"\ntemplate = "1"\n'
    )
    (co / "splashdown.env").write_text("X=1\n")
    registry.set_device(str(co), "simulator", "default", "ABCD-UDID", "iPhone 17", "18.0")

    def boom(_u):
        raise sd.DeviceError("simctl exploded")

    monkeypatch.setattr(sd.devices, "ios_shutdown", boom)
    monkeypatch.setattr(sd.devices, "ios_destroy", boom)
    rc = sd.cmd_deinit(co, registry)
    assert rc == 0
    assert not (co / "splashdown.env").exists()
    assert registry.devices_for(str(co)) == []


def test_deinit_proceeds_on_unparseable_recipe(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    # A broken/legacy recipe must not abort the one command meant to clean it up.
    (co / "splashdown.toml").write_text("this is not = valid toml ===\n")
    registry.set_kv(str(co.resolve()), "X", "1")
    (co / "splashdown.env").write_text("X=1\n")
    rc = sd.cmd_deinit(co, registry)
    assert rc == 0
    assert not (co / "splashdown.env").exists()
    assert not (co / "splashdown.toml").exists()


def test_deinit_on_an_invalid_recipe_clears_its_configured_destination(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text('[project]\nenv_file = ".env"\nunknown_key = 1\n')
    registry.set_kv(str(co.resolve()), "X", "1")
    (co / ".env").write_text("X=1\nMINE=keep\n")
    (co / "splashdown.env").write_text("STALE=1\n")

    assert sd.cmd_deinit(co, registry) == 0

    assert (co / ".env").read_text() == "MINE=keep\n"
    assert (co / "splashdown.env").read_text() == "STALE=1\n"


def test_deinit_on_an_unreadable_recipe_keeps_lines_it_did_not_write(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text("this is not = valid toml ===\n")
    registry.set_kv(str(co.resolve()), "X", "1")
    (co / "splashdown.env").write_text("X=1\nMINE=keep\n")

    assert sd.cmd_deinit(co, registry) == 0

    assert (co / "splashdown.env").read_text() == "MINE=keep\n"


def test_deinit_destroys_devices(tmp_path, registry, monkeypatch):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text('[project]\nloader = "none"\n')
    registry.set_device(str(co), "simulator", "default", "ABCD-UDID", "iPhone 17", "18.0")
    monkeypatch.setattr(sd.devices, "ios_shutdown", lambda u: None)
    monkeypatch.setattr(sd.devices, "ios_destroy", lambda u: None)
    sd.cmd_deinit(co, registry)
    assert registry.devices_for(str(co)) == []


_ENVFILE_RECIPE = (
    '[project]\nloader = "none"\n\n'
    '[resources.WEB_DEV_PORT]\ntype = "port"\nrange = [5174, 5200]\n'
    'writer = "envfile=apps/web/.env"\n'
)


def test_deinit_strips_splashdown_keys_from_envfile_writer(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text(_ENVFILE_RECIPE)
    envf = co / "apps" / "web" / ".env"
    envf.parent.mkdir(parents=True)
    envf.write_text("USER_KEY=keep\nWEB_DEV_PORT=5174\n")
    sd.cmd_deinit(co, registry)
    text = envf.read_text()
    assert "WEB_DEV_PORT" not in text
    assert "USER_KEY=keep" in text


def test_deinit_removes_envfile_when_only_splashdown_keys(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text(_ENVFILE_RECIPE)
    envf = co / "apps" / "web" / ".env"
    envf.parent.mkdir(parents=True)
    envf.write_text("WEB_DEV_PORT=5174\n")
    sd.cmd_deinit(co, registry)
    assert not envf.exists()


def test_deinit_reports_leaving_an_unparseable_destination_alone(tmp_path, registry, capsys):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text(_ENVFILE_RECIPE)
    envf = co / "apps" / "web" / ".env"
    envf.parent.mkdir(parents=True)
    original = 'WEB_DEV_PORT=5174\nNOTE="line one\nline two\n'
    envf.write_text(original)

    sd.cmd_deinit(co, registry)

    assert envf.read_text() == original
    assert "left apps/web/.env alone" in capsys.readouterr().err


def test_deinit_strips_splashdown_keys_from_envrc_writer(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text(
        '[project]\nloader = "none"\n\n'
        '[resources.API_PORT]\ntype = "port"\nrange = [9000, 9100]\n'
        'writer = "envrc"\n'
    )
    envrc = co / ".envrc.local"
    envrc.write_text("export USER_VAR=keep\nexport API_PORT=9000\n")
    sd.cmd_deinit(co, registry)
    text = envrc.read_text()
    assert "API_PORT" not in text
    assert "export USER_VAR=keep" in text


def test_deinit_keeps_modified_local(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text('[project]\nloader = "none"\n')
    (co / "splashdown.local.toml").write_text('[targets.simulator.mine]\nmodel = "iPhone 16"\n')
    sd.cmd_deinit(co, registry)
    assert not (co / "splashdown.toml").exists()
    assert (co / "splashdown.local.toml").exists()


def test_deinit_loader_none_is_noop(tmp_path, registry):
    co = tmp_path / "co"
    co.mkdir()
    (co / "splashdown.toml").write_text('[project]\nloader = "none"\n')
    sd.cmd_deinit(co, registry)
    assert not (co / "splashdown.toml").exists()


def test_cmd_init_reports_the_loader_and_how_it_was_selected(tmp_path, capsys):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / ".envrc").write_text("use nix\n")
    report = sd.cmd_init(tmp_path)
    assert report.selection.name == "direnv"
    assert report.selection.selected_by == "detected"
    assert "shell loader\t→ direnv (detected .envrc)" in capsys.readouterr().err


def test_cmd_init_reports_the_files_it_changed(tmp_path, capsys):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    report = sd.cmd_init(tmp_path, loader_override="mise")
    assert report.changed == [
        "splashdown.toml",
        "splashdown.local.toml",
        ".gitignore",
        "mise.toml",
    ]
    assert (
        "changed: splashdown.toml, splashdown.local.toml, .gitignore, mise.toml"
        in capsys.readouterr().err
    )


def test_cmd_init_reuses_an_existing_loader_directive_without_writing(tmp_path, capsys):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / ".envrc").write_text("use nix\ndotenv_if_exists splashdown.env\n")
    before = (tmp_path / ".envrc").read_bytes()
    report = sd.cmd_init(tmp_path)
    assert report.loader_status == "reused"
    assert ".envrc" not in report.changed
    assert (tmp_path / ".envrc").read_bytes() == before
    assert "reusing the .envrc directive for splashdown.env" in capsys.readouterr().err


def test_cmd_init_json_reports_the_selection_and_the_changed_files(tmp_path, capsys):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / "mise.toml").write_text('[tools]\nnode = "20"\n')
    sd.cmd_init(tmp_path, output_format="json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["loader"] == {
        "name": "mise",
        "selected_by": "detected",
        "reason": "detected mise.toml",
        "configs": ["mise.toml"],
        "wiring": "updated",
    }
    assert payload["changed"] == [
        "splashdown.toml",
        "splashdown.local.toml",
        ".gitignore",
        "mise.toml",
    ]


def test_cmd_init_json_reports_a_reused_integration_as_unchanged(tmp_path, capsys):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / "mise.toml").write_text('[env]\n_.file = "splashdown.env"\n')
    sd.cmd_init(tmp_path, output_format="json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["loader"]["wiring"] == "reused"
    assert payload["changed"] == ["splashdown.toml", "splashdown.local.toml", ".gitignore"]


def test_cmd_init_says_an_unmarked_mise_directive_stays_the_users(tmp_path, capsys):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / "mise.toml").write_text('[env]\n_.file = "splashdown.env"\n')
    assert sd.cmd_init(tmp_path).loader_status == "reused"
    assert (
        "that directive is unmarked, so `splash deinit` will leave it. "
        "If splashdown wrote it, remove the splashdown.env entry from `_.file` in "
        "mise.toml (the whole line when it names nothing else) and re-run "
        "`splash init` to have it marked."
    ) in capsys.readouterr().err


def test_cmd_init_says_nothing_about_marking_a_directive_naming_another_file(tmp_path, capsys):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / "mise.toml").write_text('[env]\n_.file = "other.env"\n')
    report = sd.cmd_init(tmp_path)
    assert report.loader_status == "updated"
    assert "mise.toml" in report.changed
    assert "unmarked" not in capsys.readouterr().err


def test_cmd_deinit_leaves_an_unmarked_mise_directive_in_place(tmp_path, registry):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    original = '[env]\n_.file = "splashdown.env"\n'
    (tmp_path / "mise.toml").write_text(original)
    sd.cmd_init(tmp_path)
    assert sd.cmd_deinit(tmp_path, registry) == 0
    assert (tmp_path / "mise.toml").read_text() == original


def test_cmd_init_reports_completed_effects_when_a_later_write_fails(tmp_path, capsys, monkeypatch):
    (tmp_path / "vite.config.ts").write_text("export default {}")

    def boom(_cwd, _recipe):
        raise ValueError("guidance write failed")

    monkeypatch.setattr(sd.commands, "sync_agent_guidance", boom)
    with pytest.raises(ValueError):
        sd.cmd_init(tmp_path, loader_override="mise", output_format="json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"] == "guidance write failed"
    assert payload["changed"] == [
        "splashdown.toml",
        "splashdown.local.toml",
        ".gitignore",
        "mise.toml",
    ]


def test_cmd_init_reports_completed_effects_when_an_effect_raises_oserror(
    tmp_path, capsys, monkeypatch
):
    (tmp_path / "vite.config.ts").write_text("export default {}")

    def boom(_cwd, _paths):
        raise PermissionError(13, "Permission denied", ".gitignore")

    monkeypatch.setattr(sd.commands, "_ensure_gitignore", boom)
    with pytest.raises(PermissionError):
        sd.cmd_init(tmp_path, loader_override="mise", output_format="json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "Permission denied" in payload["error"]
    assert payload["changed"] == ["splashdown.toml", "splashdown.local.toml"]


def test_cmd_init_stops_on_a_loader_conflict_before_writing_the_recipe(tmp_path):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / "mise.toml").write_text("[env]\n_.file = 3\n")
    with pytest.raises(sd.LoaderConflictError):
        sd.cmd_init(tmp_path)
    assert not (tmp_path / "splashdown.toml").exists()
    assert (tmp_path / "mise.toml").read_text() == "[env]\n_.file = 3\n"


def test_cmd_init_overwrite_does_not_bypass_a_loader_conflict(tmp_path):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    sd.cmd_init(tmp_path, loader_override="none")
    recipe = (tmp_path / "splashdown.toml").read_bytes()
    (tmp_path / "mise.toml").write_text("[env]\n_.file = 3\n")
    with pytest.raises(sd.LoaderConflictError):
        sd.cmd_init(tmp_path, options=sd.InitOptions(overwrite=True))
    assert (tmp_path / "splashdown.toml").read_bytes() == recipe
    assert (tmp_path / "mise.toml").read_text() == "[env]\n_.file = 3\n"


def test_cmd_init_loader_none_performs_no_loader_edits(tmp_path):
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / ".envrc").write_text("use nix\n")
    sd.cmd_init(tmp_path, loader_override="none")
    assert (tmp_path / ".envrc").read_text() == "use nix\n"
    assert not (tmp_path / "mise.toml").exists()
    assert not (tmp_path / "devbox.json").exists()


@pytest.mark.parametrize(
    ("name", "existing"),
    [
        ("mise.toml", '[env]\n_.file = "splashdown.env"\n'),
        (".envrc", "use nix\ndotenv_if_exists splashdown.env\n"),
        (
            "devbox.json",
            '{\n  "shell": {\n    "init_hook": ["set -a; source splashdown.env; set +a"]\n  }\n}',
        ),
    ],
)
def test_deinit_keeps_a_user_authored_integration_init_reused(tmp_path, registry, name, existing):
    co = tmp_path / "co"
    co.mkdir()
    (co / "vite.config.ts").write_text("export default {}")
    (co / name).write_text(existing)
    report = sd.cmd_init(co)
    assert report.loader_status == "reused"
    assert sd.cmd_deinit(co, registry) == 0
    assert (co / name).read_text() == existing


def _rn_project_with_xcode_env(tmp_path, content: str) -> None:
    (tmp_path / "package.json").write_text('{"dependencies":{"react-native":"0.83"}}')
    (tmp_path / "ios").mkdir()
    (tmp_path / "ios" / ".xcode.env").write_text(content)


def _working_xcode_wiring(env_file: str) -> str:
    return (
        "export NODE_BINARY=node\n"
        f'if [ -z "${{RCT_METRO_PORT:-}}" ] && [ -f "${{SRCROOT}}/../{env_file}" ]; then\n'
        "  export RCT_METRO_PORT=\"$(grep '^RCT_METRO_PORT=' "
        f'"${{SRCROOT}}/../{env_file}" | cut -d= -f2)"\n'
        "fi\n"
    )


def test_init_wires_the_xcode_env_to_the_configured_destination(tmp_path):
    _rn_project_with_xcode_env(tmp_path, "export NODE_BINARY=$(command -v node)\n")

    report = sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    text = (tmp_path / "ios" / ".xcode.env").read_text()
    assert "export NODE_BINARY=$(command -v node)" in text
    assert '"${SRCROOT}/../.env"' in text
    assert "splashdown.env" not in text
    assert "ios/.xcode.env" in report.changed
    assert sd._rn_xcode_detect(tmp_path, ".env") == (
        "ok",
        "ios/.xcode.env reads RCT_METRO_PORT from .env",
    )


def test_init_leaves_a_working_xcode_integration_byte_identical(tmp_path):
    content = _working_xcode_wiring(".env")
    _rn_project_with_xcode_env(tmp_path, content)
    before = (tmp_path / "ios" / ".xcode.env").read_bytes()

    report = sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    assert (tmp_path / "ios" / ".xcode.env").read_bytes() == before
    assert "ios/.xcode.env" not in report.changed


def test_init_reports_xcode_wiring_that_names_another_file(tmp_path, capsys):
    content = _working_xcode_wiring("other.env")
    _rn_project_with_xcode_env(tmp_path, content)

    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file=".env"))

    err = capsys.readouterr().err
    assert "rn-xcode-env: ios/.xcode.env reads ${SRCROOT}/../other.env" in err
    assert "not the configured .env" in err
    assert "Edit ios/.xcode.env" in err
    assert (tmp_path / "ios" / ".xcode.env").read_text() == content


def _stub_init_report():
    return sd.InitReport(
        selection=sd.LoaderSelection("none", "unconfigured", ()),
        loader_status="nothing",
    )


def test_init_reports_a_wiring_autofix_that_did_not_resolve_the_problem(tmp_path, capsys):
    config = tmp_path / "wired.conf"
    config.write_text("unwired\n")
    detects = iter([("problem", "not wired"), ("problem", "still not wired")])
    check = sd.WiringCheck(
        id="stubborn",
        description="a check whose autofix changes nothing",
        applies=lambda _cwd: True,
        detect=lambda _cwd: next(detects),
        autofix=lambda _cwd: None,
        manual_instructions=lambda _cwd: "Wire it by hand.",
        files=lambda cwd: (cwd / "wired.conf",),
    )
    report = _stub_init_report()

    sd.commands._apply_init_wiring_check(check, tmp_path, tmp_path, report)

    err = capsys.readouterr().err
    assert "stubborn: still not wired" in err
    assert "Wire it by hand." in err
    assert config.read_text() == "unwired\n"
    assert report.changed == []


def test_init_reports_a_wiring_check_whose_detect_raises(tmp_path, capsys):
    def detect(_cwd):
        raise sd.DeviceError("vite.config.* not found")

    check = sd.WiringCheck(
        id="exploding",
        description="a check that cannot inspect the project",
        applies=lambda _cwd: True,
        detect=detect,
        autofix=None,
        manual_instructions=lambda _cwd: "Wire it by hand.",
    )
    report = _stub_init_report()

    sd.commands._apply_init_wiring_check(check, tmp_path, tmp_path, report)

    err = capsys.readouterr().err
    assert "exploding: inspection incomplete: vite.config.* not found" in err
    assert "Wire it by hand." in err


def test_init_reports_a_wiring_recheck_whose_detect_raises(tmp_path, capsys):
    results = iter([("problem", "not wired")])

    def detect(_cwd):
        try:
            return next(results)
        except StopIteration:
            raise sd.DeviceError("vite.config.* disappeared") from None

    check = sd.WiringCheck(
        id="vanishing",
        description="a check whose target disappears during the fix",
        applies=lambda _cwd: True,
        detect=detect,
        autofix=lambda _cwd: None,
        manual_instructions=lambda _cwd: "Wire it by hand.",
        files=lambda cwd: (cwd / "config",),
    )
    report = _stub_init_report()

    sd.commands._apply_init_wiring_check(check, tmp_path, tmp_path, report)

    err = capsys.readouterr().err
    assert "vanishing: repair or recheck incomplete: vite.config.* disappeared" in err
    assert "Wire it by hand." in err


def test_init_reports_the_file_a_failed_wiring_autofix_rewrote(tmp_path, capsys):
    config = tmp_path / "wired.conf"
    config.write_text("unwired\n")
    detects = iter([("problem", "not wired"), ("problem", "still not wired")])

    def autofix(cwd):
        (cwd / "wired.conf").write_text("half wired\n")

    check = sd.WiringCheck(
        id="halfway",
        description="a check whose autofix edits the file without finishing the job",
        applies=lambda _cwd: True,
        detect=lambda _cwd: next(detects),
        autofix=autofix,
        manual_instructions=lambda _cwd: "Finish it by hand.",
        files=lambda cwd: (cwd / "wired.conf",),
    )
    report = _stub_init_report()

    sd.commands._apply_init_wiring_check(check, tmp_path, tmp_path, report)

    assert "halfway: still not wired" in capsys.readouterr().err
    assert report.changed == ["wired.conf"]


_WRITER_RECIPE = (
    '[project]\nloader = "none"\n\n'
    '[resources.PORT]\ntype = "port"\nrange = [19100, 19110]\n\n'
    '[resources.API_TOKEN]\ntype = "uuid"\nwriter = "envfile=apps/api/.env"\n'
)


def _sync_with_writer_recipe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "splashdown.toml").write_text(_WRITER_RECIPE)
    return sd.main(["--cwd", str(tmp_path)])


def test_sync_reports_a_hand_added_destination_that_stays_visible(tmp_path, monkeypatch, capsys):
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text(
        f"{sd.hooks.GITIGNORE_BEGIN}\n/splashdown.local.toml\n/splashdown.env\n"
        f"{sd.hooks.GITIGNORE_END}\n"
    )

    assert _sync_with_writer_recipe(tmp_path, monkeypatch) == 0

    err = capsys.readouterr().err
    assert (tmp_path / "apps" / "api" / ".env").read_text().startswith("API_TOKEN=")
    assert "apps/api/.env is not ignored (no rule matches)" in err


def test_sync_leaves_gitignore_untouched_while_reporting(tmp_path, monkeypatch, capsys):
    _git_init(tmp_path)
    original = (
        f"{sd.hooks.GITIGNORE_BEGIN}\n/splashdown.local.toml\n/splashdown.env\n"
        f"{sd.hooks.GITIGNORE_END}\n"
    )
    (tmp_path / ".gitignore").write_text(original)

    _sync_with_writer_recipe(tmp_path, monkeypatch)

    capsys.readouterr()
    assert (tmp_path / ".gitignore").read_text() == original


def test_sync_says_nothing_when_every_destination_is_ignored(tmp_path, monkeypatch, capsys):
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text(
        f"{sd.hooks.GITIGNORE_BEGIN}\n/splashdown.local.toml\n/splashdown.env\n"
        f"{sd.hooks.GITIGNORE_END}\n/apps/api/.env\n"
    )

    assert _sync_with_writer_recipe(tmp_path, monkeypatch) == 0

    assert "is still not ignored" not in capsys.readouterr().err


def test_sync_reports_the_visible_destination_once_per_write(tmp_path, monkeypatch, capsys):
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text(
        f"{sd.hooks.GITIGNORE_BEGIN}\n/splashdown.local.toml\n/splashdown.env\n"
        f"{sd.hooks.GITIGNORE_END}\n"
    )

    assert _sync_with_writer_recipe(tmp_path, monkeypatch) == 0
    assert "apps/api/.env is not ignored" in capsys.readouterr().err

    assert sd.main(["--cwd", str(tmp_path)]) == 0
    assert "is still not ignored" not in capsys.readouterr().err


def test_init_overwrite_keeps_the_configured_destination(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file="config/.env"))
    sd.main(["--cwd", str(tmp_path)])
    capsys.readouterr()

    report = sd.cmd_init(tmp_path, options=sd.InitOptions(overwrite=True))

    err = capsys.readouterr().err
    assert report.env_file == "config/.env"
    assert sd.Recipe.load(tmp_path / "splashdown.toml").env_file == "config/.env"
    assert "/config/.env" in (tmp_path / ".gitignore").read_text()
    assert "updated .gitignore" not in err


def test_init_overwrite_moves_the_destination_when_env_file_is_restated(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    sd.cmd_init(tmp_path, options=sd.InitOptions(env_file="config/.env"))

    report = sd.cmd_init(tmp_path, options=sd.InitOptions(overwrite=True, env_file="other/.env"))

    assert report.env_file == "other/.env"
    assert sd.Recipe.load(tmp_path / "splashdown.toml").env_file == "other/.env"
    ignored = (tmp_path / ".gitignore").read_text()
    assert "/other/.env" in ignored
    assert "/config/.env" not in ignored


def test_cmd_init_reports_every_file_it_wrote(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / ".pre-commit-config.yaml").write_text("repos:\n")
    (tmp_path / "AGENTS.md").write_text("# Project\n")

    report = sd.cmd_init(tmp_path, loader_override="mise")

    assert report.changed == [
        "splashdown.toml",
        "splashdown.local.toml",
        ".gitignore",
        "mise.toml",
        ".pre-commit-config.yaml",
        "AGENTS.md",
    ]


def test_cmd_init_json_reports_the_hook_and_guidance_files(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "vite.config.ts").write_text("export default {}")
    (tmp_path / ".pre-commit-config.yaml").write_text("repos:\n")
    (tmp_path / "AGENTS.md").write_text("# Project\n")

    sd.cmd_init(tmp_path, loader_override="none", output_format="json")

    changed = json.loads(capsys.readouterr().out)["changed"]
    assert ".gitignore" in changed
    assert ".pre-commit-config.yaml" in changed
    assert "AGENTS.md" in changed


def test_init_reports_a_read_only_directory_through_its_own_envelope(tmp_path, capsys):
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    tmp_path.chmod(0o555)
    try:
        with pytest.raises(ValueError) as failure:
            sd.cmd_init(tmp_path, output_format="json")
    finally:
        tmp_path.chmod(0o755)

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"] == str(failure.value)
    assert "splashdown.toml" in str(failure.value)


@pytest.mark.parametrize(
    ("loader", "config", "original"),
    [
        ("mise", "mise.toml", '[tools]\nnode = "22"\n'),
        ("direnv", ".envrc", "use nix\n"),
        ("devbox", "devbox.json", '{\n  "packages": [\n    "nodejs@22"\n  ]\n}\n'),
    ],
)
def test_deinit_restores_the_loader_config_byte_for_byte(
    tmp_path, registry, monkeypatch, loader, config, original
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    (tmp_path / config).write_text(original)

    sd.cmd_init(tmp_path, loader_override=loader)
    assert sd.cmd_deinit(tmp_path, registry) == 0

    assert (tmp_path / config).read_text() == original


def test_deinit_removes_a_gitignore_it_created(tmp_path, registry, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')

    sd.cmd_init(tmp_path, loader_override="none")
    assert (tmp_path / ".gitignore").exists()
    assert sd.cmd_deinit(tmp_path, registry) == 0

    assert not (tmp_path / ".gitignore").exists()


def test_deinit_keeps_a_gitignore_the_user_wrote(tmp_path, registry, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    (tmp_path / ".gitignore").write_text("node_modules/\n")

    sd.cmd_init(tmp_path, loader_override="none")
    assert sd.cmd_deinit(tmp_path, registry) == 0

    assert (tmp_path / ".gitignore").read_text() == "node_modules/\n"


def test_deinit_reports_the_values_it_could_not_chase(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[resources.API_PORT]\ntype = "port"\nrange = [18990, 18995]\n'
        'writer = "envfile=apps/api/.env"\n'
    )
    sd.main(["--cwd", str(tmp_path)])
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[resources.WEB_PORT]\ntype = "port"\nrange = [18996, 18999]\n'
    )
    capsys.readouterr()

    assert sd.main(["--cwd", str(tmp_path), "deinit"]) == 0

    err = capsys.readouterr().err
    assert (
        "note: no destination this recipe declares carried API_PORT; if a writer sent "
        "those values to another file, remove them there yourself" in err
    )
    assert "API_PORT=" in (tmp_path / "apps" / "api" / ".env").read_text()


def test_deinit_says_nothing_about_values_it_cleaned(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    (tmp_path / sd.RECIPE_NAME).write_text(
        '[resources.WEB_PORT]\ntype = "port"\nrange = [18996, 18999]\n'
    )
    sd.main(["--cwd", str(tmp_path)])
    capsys.readouterr()

    assert sd.main(["--cwd", str(tmp_path), "deinit"]) == 0

    assert "no destination this recipe declares carried" not in capsys.readouterr().err


def test_deinit_names_the_hook_entry_it_preserves(tmp_path, registry, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _git_init(tmp_path)
    (tmp_path / "package.json").write_text('{"dependencies":{"next":"16"}}')
    (tmp_path / ".pre-commit-config.yaml").write_text("repos:\n")
    sd.cmd_init(tmp_path, loader_override="none")
    capsys.readouterr()

    assert sd.cmd_deinit(tmp_path, registry) == 0

    assert (
        "note: left splashdown's post-checkout entry in .pre-commit-config.yaml (pre-commit)"
        in capsys.readouterr().err
    )


def test_deinit_names_the_outdated_lefthook_entry_it_preserves(tmp_path, registry, capsys):
    _git_init(tmp_path)
    hook = tmp_path / "lefthook.yml"
    config = (
        "post-checkout:\n  commands:\n    splashdown:\n"
        "      run: 'TOP=$PWD; SPLASH=$(command -v splash) || exit 0; "
        'case "$SPLASH" in /*) ;; *) SPLASH="$TOP/$SPLASH";; esac; '
        'case "$SPLASH" in "$TOP"/*) echo "post-checkout: refusing checkout-controlled '
        'splash executable" >&2; exit 0;; esac; '
        '"$SPLASH" hook post-checkout "{1}" "{2}" "{3}" >&2 || true\'\n'
    )
    hook.write_text(config)

    assert sd.cmd_deinit(tmp_path, registry) == 0

    assert hook.read_text() == config
    assert (
        "note: left splashdown's post-checkout entry in lefthook.yml (lefthook)"
        in capsys.readouterr().err
    )


def test_init_detection_failure_never_repairs(tmp_path, capsys):
    path = tmp_path / "config"
    path.write_text("original")

    def detect(_):
        raise ValueError("unreadable")

    check = sd.WiringCheck(
        "unsafe",
        "unsafe",
        lambda _: True,
        detect,
        lambda _: path.write_text("changed"),
        lambda _: "Inspect manually.",
        files=lambda _: (path,),
    )
    report = _stub_init_report()
    sd.commands._apply_init_wiring_check(check, tmp_path, tmp_path, report)
    assert path.read_text() == "original"
    assert report.changed == []
    assert "inspection incomplete: unreadable" in capsys.readouterr().err


def test_init_accounts_partial_edit_and_isolates_guidance_failure(tmp_path, capsys):
    path = tmp_path / "config"
    path.write_text("original")

    def repair(_):
        path.write_text("partial")
        raise ValueError("repair failed")

    def guidance(_):
        raise ValueError("guidance failed")

    check = sd.WiringCheck(
        "partial",
        "partial",
        lambda _: True,
        lambda _: ("problem", "broken"),
        repair,
        guidance,
        files=lambda _: (path,),
    )
    report = _stub_init_report()
    sd.commands._apply_init_wiring_check(check, tmp_path, tmp_path, report)
    assert report.changed == ["config"]
    assert path.read_text() == "partial"
    assert "guidance incomplete" in capsys.readouterr().err


def test_init_final_resource_names_reach_repeated_app_checks(tmp_path, monkeypatch):
    for name in ("first", "second"):
        path = tmp_path / "apps" / name
        path.mkdir(parents=True)
        (path / "astro.config.mjs").write_text("export default {};\n")
        (path / "package.json").write_text('{"dependencies":{"astro":"*"}}')
    (tmp_path / "package.json").write_text('{"workspaces":["apps/*"]}')
    sd.cmd_init(tmp_path, loader_override="none")
    recipe = sd.Recipe.load(tmp_path / sd.RECIPE_NAME)
    assert len(recipe.apps) == 2
    assert all(app["resources"] == [] for app in recipe.apps.values())
    assert all(
        (tmp_path / app["path"] / "astro.config.mjs").read_text() == "export default {};\n"
        for app in recipe.apps.values()
    )
    assert sd.doctor.run_doctor(tmp_path).exit_code == 0
    configured = ""
    for index, (name, app) in enumerate(recipe.apps.items()):
        port = f"CUSTOM_{index}"
        configured += f'[resources.{port}]\ntype="port"\nrange=[4300,4400]\n'
        configured += (
            f'[apps.{name}]\npath="{app["path"]}"\nprofile="astro"\nresources=["{port}"]\n'
        )
    (tmp_path / sd.RECIPE_NAME).write_text(configured)
    result = sd.doctor.run_doctor(tmp_path, fix=True)
    assert result.exit_code == 0
    for index, app in enumerate(recipe.apps.values()):
        assert (
            f"process.env.CUSTOM_{index}"
            in (tmp_path / app["path"] / "astro.config.mjs").read_text()
        )


def test_init_wiring_uses_final_parsed_resources_after_pruning(tmp_path, monkeypatch):
    (tmp_path / "vite.config.ts").write_text(
        "export default { server: {port: Number(process.env.WEB_DEV_PORT)}, proxy: {} };"
    )
    seen = []
    profile = sd.PROFILES["vite"]
    checks = profile.wiring_checks

    def record(app, destination):
        seen.append(app.managed_resources)
        return checks(app, destination)

    monkeypatch.setattr(profile, "wiring_checks", record)
    sd.cmd_init(tmp_path, loader_override="none")
    parsed = sd.Recipe.load(tmp_path / sd.RECIPE_NAME)
    assert [resource.name for resource in seen[0]] == ["WEB_DEV_PORT"]
    assert parsed.apps["main"]["resources"] == ["WEB_DEV_PORT"]
    assert set(parsed.resources) == {"WEB_DEV_PORT"}


def test_init_interrupted_enumeration_keeps_known_changed_file(tmp_path):
    path = tmp_path / "config"
    path.write_text("original")
    calls = 0

    def files(_):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise KeyboardInterrupt
        return (path,)

    check = sd.WiringCheck(
        "partial",
        "partial",
        lambda _: True,
        lambda _: ("problem", "broken"),
        lambda _: path.write_text("changed"),
        None,
        files=files,
    )
    report = _stub_init_report()
    with pytest.raises(KeyboardInterrupt):
        sd.commands._apply_init_wiring_check(check, tmp_path, tmp_path, report)
    assert report.changed == ["config"]
