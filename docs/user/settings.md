---
title: Settings
description: Configure splashdown command behavior and machine-wide target defaults.
---

# Settings

Behavior settings live in a `[settings]` table. You can set them in these locations:

1. **Per-checkout**: `[settings]` in this checkout's `splashdown.local.toml` (gitignored).
2. **Machine-wide**: `~/.config/splashdown/config.toml` (honors `$XDG_CONFIG_HOME`).

For `prefix_match`, a per-checkout value wins over the global one, which wins over the built-in
default. `simulator_ui_command` is a machine-wide setting.

```toml
# ~/.config/splashdown/config.toml — applies to every checkout on this machine
[settings]
prefix_match = false   # default true
```

| Setting | Default | Scope | Effect |
| --- | --- | --- | --- |
| `prefix_match` | `true` | Per-checkout or machine-wide | Resolve abbreviated `type`/`variant` args for `splash run`/`start`/`stop`/`destroy` by unique prefix (`splash run sim` → `simulator`). Off = exact names only. |
| `simulator_ui_command` | `""` | Machine-wide only | Executable name or absolute path to open the iOS simulator UI, called without arguments by `splash start` and `splash run`. With the default empty value, Splashdown opens Device Hub and falls back to Simulator if the Device Hub app cannot be found. Set this when a desktop integration handles opening the UI. |

Unknown keys or wrong value types in a `[settings]` table are a hard error, so a typo never silently no-ops. Setting `simulator_ui_command` in `splashdown.local.toml` produces an error directing you to the machine-wide config. `splashdown.local.toml` accepts only `[settings]` and `[targets.*]`. The global `config.toml` accepts `[settings]`, `[targets.*]`, and `[pools.*]`. The whole file is validated when read, before provisioning or generated-file changes.

The machine-wide `config.toml` can also hold `[targets.*]` variants shared across every project. See [machine-wide test devices](overrides.md#machine-wide-test-devices).

## Slot pools

Define machine-wide, capacity-limited slot pools under `[pools.<name>]` in `~/.config/splashdown/config.toml` (honors `$XDG_CONFIG_HOME`). Pool definitions are machine-wide only and are rejected in `splashdown.toml` and `splashdown.local.toml`.

```toml
# ~/.config/splashdown/config.toml
[pools.macos]
kind = "vm"
backend = "tart"
capacity = 2
```

| Field | Required | Values | Effect |
| --- | --- | --- | --- |
| `kind` | Yes | `"vm"` | Pool resource kind. |
| `backend` | For `kind = "vm"` | `"tart"` | Backend probed for running VM capacity accounting. |
| `capacity` | Yes | Positive integer | Maximum number of concurrently occupied slots in the pool. |

Pool names must match `[A-Za-z][A-Za-z0-9_-]*`. Unknown keys, unknown kinds or backends, boolean capacities, and non-positive capacities raise validation errors. See [slot pool commands](cli.md#slot-pools) for claiming, waiting, renewing, releasing, and inspecting slots.
