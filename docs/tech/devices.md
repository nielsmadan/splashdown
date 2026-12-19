# Device lifecycle and platform adapters

> Tech doc: how the code works. For the user-facing model (TOML schema, `splash run`, the
> `latest` vs pinned distinction), see `docs/features/device-targets.md` — that and `README.md` are
> authoritative for *behavior*; this file documents *internals*.

## Contents

- [Purpose](#purpose)
- [How it works (current state)](#how-it-works-current-state)
  - [Naming: one sim per checkout per variant](#naming-one-sim-per-checkout-per-variant)
  - [iOS via xcrun simctl](#ios-via-xcrun-simctl)
  - [Android via the SDK toolchain](#android-via-the-sdk-toolchain)
  - [Capability boundaries](#capability-boundaries)
  - [Physical discovery and claim selection](#physical-discovery-and-claim-selection)
  - [ensure_fresh_sim: reconcile-on-drift](#ensure_fresh_sim-reconcile-on-drift)
  - [The launch-destination contract](#the-launch-destination-contract)
  - [Framework launch](#framework-launch)
- [Key entry points](#key-entry-points)
- [Gotchas](#gotchas)
- [Why](#why)
- [Related](#related)

## Purpose

The device layer resolves each `[targets.<dtype>.<variant>]` table to a concrete launch
destination. `devices.py` owns cross-platform discovery, reconciliation, health, and typed
dispatch. `device_ios.py` owns Xcode, `simctl`, and `devicectl`; `device_android.py` owns the
Android SDK, AVD, emulator, and ADB operations. `device_tools.py` supplies the shared finite-call
deadline boundary. Simulators and emulators are *created/destroyed/reconciled* and tracked in the
managed-device registry. Physical hardware is only *discovered* and never persisted as a managed
device; checkout ownership is persisted separately as a claim.

Target catalog writers live in `targets.py`, while lifecycle and fleet command composition lives
in `target_commands.py`. Compatibility re-exports remain in this module for existing extensions.
Status report construction lives in `status.py`; text and JSON rendering live in `cli_output.py`.

## How it works (current state)

### Naming: one sim per checkout per variant

The instance name is the isolation key. `_default_sim_name` in `devices.py` builds
`<parent>/<basename>/<variant>-<path-hash>` from the checkout's `cwd` — for example,
`wrksp/dev1/default-352e9e09`. The readable prefix identifies the checkout, and the first eight
hexadecimal SHA-256 characters of `str(cwd.resolve())` keep matching path tails under different
roots distinct. The variant lets one checkout own several configs (default, lowest-supported, …).
`_resolve_device_name`
picks the name: an explicit `name` field on the variant wins (rendered as a template if it
contains `{{`), else the path default. For `emulator` targets the result is passed through
`_sanitize_avd_name` (`device_android.py`) because `avdmanager` only accepts `[A-Za-z0-9._-]`; the
`/` separators become `_`. A leading `-` is rejected by `_resolve_device_name` so the name can
never be parsed as a CLI flag by `simctl`/`avdmanager create`.

The suffix changed the generated identity for existing installations. Registry rows for iOS store
the stable UDID rather than the display name, so a healthy old simulator is not renamed
automatically. Destroy and recreate each default-named target once after upgrading. Explicit
`name` overrides are unaffected.

### iOS via xcrun simctl

Every iOS read goes through `_xcrun_json` in `device_ios.py`, a thin wrapper that first requires macOS, runs
`xcrun simctl … -j`, and parses the result. A missing or non-executable `xcrun` becomes a typed
`CapabilityError`; a `simctl` process that starts and exits nonzero remains a command failure.
On top of it:

- `_ios_find_device_by_name` scans every runtime bucket of
  `simctl list devices -j` for an `isAvailable` device with the given name, returning
  `(udid, state)`.
- Version selection: `_ios_latest_runtime` and `_ios_latest_runtime_version` sort available
  runtimes by `_version_tuple` — which splits `"18.5"` into `(18, 5)` so `19.0 > 9.0`
  numerically, falling back to `(0,)` on a non-numeric string — and take the max. The
  `_version` variant returns the human string (`"18.5"`); the other returns the runtime
  identifier. `_ios_runtime_identifier` maps a pinned version back to the
  CoreSimulator identifier (`18.5` → `…SimRuntime.iOS-18-5`).
- `_ios_device_type_identifier` resolves the `model` field, or defaults to
  the lexically-last `iPhone … Pro` device type when none is given.
- `ios_x86_64_target` walks runtimes newest-first for one whose `supportedArchitectures`
  includes `x86_64`, then picks a model from that same runtime's `supportedDeviceTypes`,
  preferring a name ending in ` Pro`. It returns `(version, model)` — both, because device types
  are per-runtime, so pinning `ios` alone against a newer default model fails creation. Returns
  `None` when no installed runtime carries an x86_64 slice.
- `_ios_create_hint` explains a rejected creation: when the requested `model` is absent from
  `_ios_runtime_models(runtime)` it names the models that runtime does have. It returns an empty
  string when the model is valid, so unrelated `simctl` failures keep their original error.
- `ios_ensure` is find-or-create: returns the existing sim's `(udid, state)`
  if present, otherwise `simctl create` and returns `(udid, "Shutdown")` — creation never boots.
- `ios_boot` / `ios_shutdown` / `ios_destroy` wrap
  `boot`/`shutdown`/`delete`. Boot tolerates the benign "current state: Booted" race from a
  concurrent boot. On fresh boots and already-booted devices it invokes the machine-wide
  `simulator_ui_command` without arguments when configured, otherwise `open -b com.apple.dt.Devices`.
  Only a missing Device Hub bundle triggers the Simulator fallback with `--args -CurrentDeviceUDID`
  and the selected sim's UDID. Boot then blocks on `simctl bootstatus -b` before returning.
  `cmd_start` and `cmd_run` load settings before provisioning or device lifecycle changes and retain
  that snapshot through boot. Shutdown first
  checks `_ios_current_state` to skip the noisy 405 simctl raises when the sim is already
  shut down.

### Android via the SDK toolchain

`_android_home` in `device_android.py` resolves the SDK root from
`$ANDROID_HOME`/`$ANDROID_SDK_ROOT` or the platform defaults, and `_android_bin` locates each tool
(`avdmanager`, `sdkmanager`, `emulator`, `adb`) across the known SDK layout directories.
Missing SDK roots and tools raise `CapabilityError("android", ...)` with the setting or package to
install. The same implementation supports macOS and Linux.

- `_android_avd_exists` parses `avdmanager list avd -c`.
- `_android_latest_image` parses `sdkmanager --list_installed`, picks the
  highest installed `system-images;android-N;…` by API level, and falls back to a hard-coded
  known-good image name when nothing is installed.
- `android_ensure` is find-or-create via `avdmanager create avd … --force`,
  feeding `\n` on stdin to decline the custom-hardware-profile prompt; defaults `device` to
  `pixel_9` and `image` to the latest.
- Boot is async: `android_boot` first looks for an existing serial and otherwise spawns
  `emulator -avd <name>` detached (`start_new_session=True`, output to a per-AVD log under the
  calling `Registry.state_dir`). Its 60-second deadline is wall-clock based, including discovery
  and readiness subprocesses. The matcher is the load-bearing bit — there is no AVD→serial map,
  so it lists `adb devices`, then asks each `emulator-*` serial for its AVD name. Once matched, the
  serial is retained and polled directly unless ADB reports a transport failure. Transport
  visibility is not readiness: `_android_boot_ready` also requires `sys.boot_completed=1` and the
  package service before Gradle can install an app.
- `android_shutdown` / `android_destroy` issue `adb emu kill` and
  `avdmanager delete avd`.

### Capability boundaries

`capabilities.py` owns the dependency-free boundary shared by device and launcher code.
`require_macos` rejects Apple operations before process launch, while `translate_tool_errors`
converts only launch-time `OSError` into `CapabilityError`. The error carries a stable capability
key used by `warn_capability` to deduplicate aggregate warnings.

`device_tools.py` bounds finite external operations: discovery/list/status calls get 30 seconds,
and create/install/delete/shutdown calls get 120 seconds. A timeout becomes a `DeviceError` that
names the operation. The per-emulator ADB name probe keeps its 2-second ceiling, while emulator
boot uses a 60-second wall-clock deadline and caps every discovery/readiness subprocess by the
remaining budget. Native iOS post-build settings discovery also uses the 120-second budget because
concurrent Xcode work can serialize it behind another build. Framework builds, attached launchers,
and user-authored commands remain unbounded when they are intentionally long-running.

Explicit operations propagate the error to the CLI, which prints `error: ...` and exits 1.
Fleet operations catch it per row or platform, warn once, and continue supported work. A skipped
registry row is preserved so cleanup can be retried later on a capable host. See
[platform-capabilities.md](platform-capabilities.md) for the complete subprocess audit.

### Physical discovery and claim selection

Physical hardware cannot be created/booted/destroyed. The platform adapters expose immutable
`PhysicalObservation` records for onboarding and filtered dictionaries for existing launch/claim
callers. `device_discovery.py` combines bounded platform probes, preserving inspection errors in
`DiscoverySnapshot.issues` and blocked devices in its observations. On macOS, default discovery
probes both platforms concurrently; other hosts default to Android. Explicit iOS selection on an
unsupported host reports the capability problem.

The iOS adapter reads the current `properties` groups when present, otherwise the Xcode 15-era
property groups. It excludes `hardware.reality == simulated` before considering pairing, and
leaves unfamiliar device kinds unselectable. It requires `pairingState == paired` and a recognized usable tunnel state. A paired
`disconnected` tunnel remains selectable because wireless tunnels normally connect at launch.
Unpaired, unavailable, unknown-state and missing-ID records remain visible to onboarding. Hardware
UDID deduplication prefers a selectable record.

Android parses `adb devices -l`, preserving spaces in mDNS service names, excludes emulator rows and retains unauthorized/offline/permission
states for the guide. For ready rows it uses the reported ADB transport ID when available to read
`ro.serialno`, falling back to `ro.boot.serialno`. Up to four identity probes run concurrently
under the discovery deadline, each with a two-second ceiling. Results retain inventory order
before connection deduplication. Empty, placeholder or malformed identities remain unselectable
with USB guidance. Connections group by hardware ID. A sole metadata-confirmed USB connection wins
over Wi-Fi unless their metadata conflict. Verified Wi-Fi endpoints with consistent model metadata
collapse to one deterministic endpoint, ordered by endpoint and transport token. Unresolved duplicate connections produce an ambiguous
record. The launch snapshot carries that ID with an error so matching that phone fails without
blocking unrelated ready phones.

Onboarding additionally reads Android manufacturer, device name and vendor marketing-name
properties in one bounded query per selected phone. These optional labels fall back to the ADB
model on failure and never change the saved hardware ID. Label queries share the discovery
deadline and run only after connection deduplication, so claims and launch avoid this extra work.

`physical_match_snapshot` requires an exact hardware `id` and applies an optional platform filter.
It raises `PhysicalAmbiguityError` for multiple matches or an ambiguous record.
`resolve_physical_snapshot` is the shared pure destination resolver for `ensure_physical` and
claim matching. `physical_status` translates ambiguity into its observation value, while
acquisition rejects it. An Android destination uses `transport_id` when present, while claims
persist the target's hardware ID. The current endpoint never replaces the saved hardware binding.
It also carries the ephemeral numeric `adb_transport_id` when ADB supplies one. Before acquisition,
`revalidate_physical_target` verifies both that token (`adb -t`) and the selected current endpoint
(`adb -s`) against the expected hardware ID. iOS revalidation requires the selected UDID still be
paired and usable, including a paired idle wireless tunnel. `cmd_run` repeats the bounded check
after launch preflight and before dispatch. Failure stops the operation without choosing another
phone, replacing its identity or retrying the acquisition automatically.
`physical_discover` tolerates missing unrequested platform capabilities with a warning; an explicit
platform request propagates its capability error.

`target_authoring.py` owns direct and guided creation. It validates a local recipe and editable
local config, or the independent global destination, before opening the guide. `device_onboarding.py`
prints scanning progress and offers blocked-state help, explicit rescans, naming and final save
confirmation. Completed menus collapse into action summaries. Setup instructions separate USB
and Wi-Fi, and blocked phones appear in their own group. `picker.py` uses qwerty shortcuts and
CSI/SS3 arrows with Enter. It limits visible options to the terminal height and clips labels by
display width so redraws do not wrap through earlier output. Unsupported key
sequences are consumed as a unit. Name entry supports Backspace, Escape/EOF cancellation and
Ctrl+C. It restores terminal attributes on every exit. `terminal.py` escapes device-provided
control characters for display. Guided requests require text output plus terminal stdin/stderr.
Direct named `--id` authoring needs no discovery or SDK. The final local save takes the checkout
operation lock; global writes use a stable config sidecar lock and atomic replacement. Both re-read
and validate their destination before a create-only edit. No locks span user prompts, and add
never claims hardware, prepares resources or grants trust.

Bare `splash target` uses the claim-aware inventory path instead. It runs one concurrent iOS and
Android snapshot under the shared interactive deadline, matches every configured physical target
against that snapshot, and renders connection state independently from registry ownership. A
configured target with no match renders `disconnected`; it can still render `claimed` when its
catalog identity has a persisted claim. A platform capability failure renders that platform's
targets `unavailable` without discarding the other platform's snapshot.
Connection type is observation metadata, never registry state. iOS maps `transportType` values
`wired` and `localNetwork` to `usb` and `network`; Android uses ADB's `usb` metadata or a network
endpoint. Missing, unknown or non-string transport metadata remains unset without blocking
discovery. The inventory uses `physical_match_snapshot` to keep that metadata from the same
selected observation. Text renders
connected phones as `USB` or `Wi-Fi/LAN`, falling back to `connected`; JSON preserves `connection`
and adds nullable `connection_type`. Unavailable states and managed simulator/emulator states
remain independent of transport.
Status consumes the adapters' full observations, preserving blocked states and probe errors.
An unmatched target is unavailable when unidentified observations prevent establishing absence.
A known ready peer remains healthy. Unknown iOS connection states are unavailable, and status
includes the inspection error in its platform diagnostic.

Claim-aware allocation lives in `device_claims.py`. `configured_physical_targets` builds the only
eligible catalog from recipe, local, then global declarations, preserving declaration order within
each source. It assigns a catalog identity scoped to the Git common directory for recipe targets,
the checkout for local targets, and the global config path for global targets. Discovered hardware
that has no configured target is never considered.

Named claim/release and available-device allocation allow an absent recipe, retaining local/global
catalog entries and directory-scoped ownership. An existing recipe, including a dangling symlink,
must still load successfully. Available-device allocation validates the catalog before discovery.
These operations do not depend on generated env output.

`discover_physical_snapshot` invokes each requested platform once. An `any` request runs iOS and
Android discovery concurrently under one deadline. Interactive claims and physical runs use the
normal 30-second discovery budget. The worktree hook passes a five-second total budget.
`match_physical_target` matches each candidate's hardware ID and optional platform against the
shared snapshot and returns a typed destination only for exactly one usable match.

Specific selection calls `Registry.attempt_claim` after matching. Generic selection reads one
claim snapshot, walks the configured catalog, skips disconnected, ambiguous, busy, and
already-owned candidates, and tries later candidates from the same device snapshot when it loses a
claim race. Device discovery never runs under the claims-file lock. Registry transactions enforce
both catalog-identity and `(platform, hardware_id)` conflicts, so aliases cannot allocate the same
phone and recipe targets collide across linked worktrees.
An existing address-based claim retains its catalog ownership without blocking other targets.
See [Physical claims and notices](registry.md#physical-claims-and-notices) for identity validation
and conflict rules.

### Doctor observation boundary

Doctor reads `RegistrySnapshot` without constructing `Registry`, retaining both usable rows and
`RegistryReadError` diagnostics. Its scope is recipe/local declarations plus claims owned by the
canonical checkout path. Claims already carry platform and exact hardware identity, so resolving
them does not require enumerating global configuration. Saved simulator/emulator identifiers remain
visible, but live existence and running-state observation is explicitly unsupported here.

`device_discovery.observe_existing_adb` sends only the framed `host:devices-l` query to an existing
server. It uses one three-second connect/send/read deadline and the protocol's four-hex-digit payload
limit. It honors `ADB_SERVER_SOCKET` before address/port environment settings. Numeric TCP endpoints,
localhost, absolute filesystem sockets and Linux abstract sockets are supported. Hostname DNS and
other socket forms are unsupported without falling back. Refused connections and absent Unix sockets
mean idle; timeouts, access failures, malformed framing/rows and server rejection remain failures.
Both successful snapshots and failures are cached once per doctor invocation.

Host inventory cannot verify the hardware properties checked by normal Android discovery. Its
`PhysicalObservation` rows keep `hardware_id=None` and `selectable=False`, preserving transport IDs,
reported states and USB/network metadata. A matching USB transport string is labeled transport-only,
not proof of the saved phone's state. An unidentified network connection never proves another saved
phone absent. No device shell, ADB client, connection mutation or identity/property request occurs.

The existing iOS `simctl`/`devicectl` discovery adapters offer no no-start guarantee. Doctor does not
invoke them and marks that live coverage unsupported. Status and launch retain their existing
adapters, exact hardware matching, pairing information and paired-idle usability rules.

### ensure_fresh_sim: reconcile-on-drift

`device_health` is the shared, read-only reconciliation query. It returns `healthy`, `missing`,
`orphan`, `drifted`, or `undeclared`, and is consumed by the actuator. Status uses
`status_targets.TargetObservations` to preserve successful observation meanings while distinguishing
failed discovery from confirmed absence. Its inventories and failed probes are invocation-local. `ensure_fresh_sim` is the mutation entry point and
dispatches on `dtype`:

- `device` → delegates to `ensure_physical` (no managed-device row and no reconcile). Physical
  `run` uses the claim-aware path in `device_claims.py` instead.
- `simulator` / `emulator` → resolve the target OS image (`latest` expands to the live latest
  via `_ios_latest_runtime_version` / `_android_latest_image`; an explicit value is taken
  verbatim, i.e. *pinned*). It reads the registry row for `(checkout, dtype, variant)` and
  asks `device_health` for the shared result. Simulator drift compares runtime and model;
  emulator drift compares AVD name, image, and device profile. A missing underlying instance
  is `orphan`, while a missing registry row is `missing`. The registry codec exposes the
  legacy columns as platform-specific simulator/emulator records.

When not stale, it returns the cached `info` unchanged. When stale, it routes the registry row
through `device_destroy_row`, which shuts down any running instance before deleting it. The same
operation handles dead-checkout GC and undeclared rows during fleet refresh, so every registered
device follows one teardown policy. Reconciliation then recreates the device via
`ios_ensure` / `android_ensure` and writes a `SimulatorRecord` or `EmulatorRecord`. **The recreated sim is
left Shutdown** — `ios_ensure` returns `"Shutdown"` and `ensure_fresh_sim` never boots it; booting
is a separate, explicit step. A pinned variant's OS does not drift merely because a newer runtime
or image is installed; edits to its model, device profile, or emulator name can still require
recreation. `latest` variants additionally drift when Xcode/SDK moves the floor.

### The launch-destination contract

Every resolve path returns a discriminated `IOSDestination` or `AndroidDestination`, which is
the handoff to the launcher. Both expose `platform`, `name`, `identifier`, and `owned`; their
types narrow the native identifier and rule out cross-platform key combinations.

- iOS simulator → `IOSDestination(name, udid, owned=True)`
- Android emulator before boot → `AndroidDestination(name, None, owned=True)`; boot returns a
  replacement carrying the resolved ADB serial
- physical hardware → the platform destination with `owned=False`

Compatibility mapping access still accepts `kind`/`udid`/`serial` for callers of the old internal
helpers, but production consumers use the typed attributes.

### Framework launch

`detect_framework` (`launching.py`) honors a `[project] framework` override (`"auto"` means the
same as omitting it), else probes every registered `Profile.detect` in `PROFILES` insertion order.
Runner validation later rejects a detected profile that is not runnable. Failing root detection,
it falls back to the recipe's declared app profiles: exactly one app with a profile other than
`"unknown"` wins, and two or more raise
`DeviceError` naming each app and its profile. The fallback keys on app *name*, not the set of
profiles — two apps sharing a profile are still two apps, and collapsing them would resolve an
ambiguous workspace as if it were unambiguous.

`resolve_app_dir` (`launching.py`) then answers *where* that framework lives: `cwd` when the
root itself matches, else the single declared app's `path`. `device_run`
resolves it before launching in the app directory. Doctor independently visits every configured
app path/profile and does not use launch selection.

Runnable profiles structurally implement `RunnableProfile`; web/backend profiles do not expose a
`run` method. `cmd_run` checks this capability (or a matching custom `[project] run`) before device
reconciliation or boot, then calls `Profile.validate_run` for the resolved app directory and the
destination kind. That hook is a no-op by default and is where a profile rejects a launch it cannot
configure: `IosNativeProfile` rejects a non-iOS destination and resolves its Xcode scheme there, so
an impossible destination, an absent scheme, or an ambiguous one fails before provisioning,
claiming, or booting. It writes the resolved scheme back into `recipe.project["ios"]["scheme"]`,
and `_ios_native_run` reads that configured value, so discovery runs at most once per run. When a recipe exists, it provisions resources and writes configured
outputs under the checkout operation lock before physical claiming or managed-device creation.
It overlays resolved resources on a copy of `os.environ` and passes that environment through
`device_run`, the Profile, and `runners.py` to build, install, and launch subprocesses. Custom
shell commands receive the same overlay. The operation lock is released before the app process.
`launching.device_run` repeats the capability check as a defensive boundary, then
delegates to the selected Profile's `run` — the per-profile launcher consumes the typed destination above
(`flutter run -d <udid/serial>`, `xcodebuild`/`simctl`, `gradle`, etc.). The generic
`device_status` / `device_shutdown` / `device_destroy` dispatchers in `devices.py` drive the
`splash start/stop/destroy` subcommands by `dtype`.

The fixed launchers in `runners.py` use the same capability boundary for Flutter, `npx`,
`xcodebuild`, `xcrun`, Gradle/`gradlew`, and `adb`. Native iOS builds require macOS before project
validation or launch; product lookup, simulator install, and simulator launch use the mutation
deadline. Android-native launch reads the selected variant's `applicationId` from AGP's
`output-metadata.json`, with the Gradle properties query retained as a fallback. Unless
`launch_activity` is configured, it resolves the installed package's LAUNCHER component through
`cmd package resolve-activity` and passes that component to `am start -n`. User-authored
`[project] run` commands remain shell boundaries and return the shell's exit status.
`_validate_run_placeholders` rejects quoted, escaped, or embedded placeholders before resource
provisioning and device claiming. Substitution accepts standalone unquoted arguments and applies
`shlex.quote` to device values. Commands using placeholders are restricted to simple shell
syntax: substitutions, compound expressions, special dollar quoting, comments, here-documents,
and line continuations belong in a separate script that receives those arguments.

Expo adds `--port` from the launch environment's `RCT_METRO_PORT` for both iOS and Android.
React Native's post-launch Metro warning also reads that environment, so a stale ambient port
cannot redirect the probe.
The built-in React Native Android launcher passes `--active-arch-only` for the default or a
case-insensitive `*Debug` mode, alongside `--deviceId` for the selected serial. React Native
detects that target's ABI. Explicit release and other unrecognized custom modes omit the flag.

`device_run_preflight` in `launching.py` calls the advisory parsers in `runtime_checks.py` only
for physical destinations. Loopback detection scans resolved resource values and emits variable
names without their values. Physical iOS React Native/Expo runs additionally inspect
`ios/*/Info.plist` and `ios/Info.plist`, excluding the immediate `Pods` and `build` directories.
Extension plists and bundles identified as `BNDL` or `FMWK` are skipped, so XCTest targets do not
receive application permission advice.
With no native plist, Expo falls back to `app.json` unless `app.config.*` is present. Plist parsing
supports XML and binary data. Missing or blank `NSLocalNetworkUsageDescription`, build-variable
substitution, dynamic Expo config, and unreadable or unrecognized data produce manual-verification
warnings. These source checks neither inspect the built app nor query signing or granted Local
Network permission, and never block the launcher.

## Key entry points

- `ensure_fresh_sim` — `devices.py` — the reconcile/allocate path; the only registry writer.
- `ensure_physical` — `devices.py` — physical-device resolution → destination.
- `_default_sim_name` / `_resolve_device_name` — `devices.py` — naming.
- `ios_ensure` / `android_ensure` — `device_ios.py` / `device_android.py` — find-or-create.
- `physical_discover` — `devices.py` — toolchain-tolerant cross-platform discovery.
- `configured_physical_targets` / `discover_physical_snapshot` / `match_physical_target` —
  `device_claims.py` — configured catalog, one-snapshot discovery, and matching.
- `claim_configured_target` / `claim_available_target` — `device_claims.py` — specific and generic
  physical allocation orchestration.
- `PhysicalClaim` / `ClaimNotice` / `ClaimAttempt` / `ClaimRelease` — `device_types.py` —
  dependency-free storage and orchestration records.
- `CapabilityError` / `require_macos` / `translate_tool_errors` — `errors.py` and
  `capabilities.py` — typed host/tool availability boundary.
- `_xcrun_json` / `_devicectl_json` — `device_ios.py` — subprocess JSON wrappers.
- `_android_avd_names` / `_android_running_serial` — `device_android.py` — AVD discovery.
- `run_finite` / `check_output_finite` — `device_tools.py` — finite-operation deadlines.
- `device_status` / `device_shutdown` / `device_destroy` — `devices.py` — typed dispatch.
- `detect_framework` / `resolve_app_dir` / `device_run` — `launching.py`.
- `target_add` / `target_remove` — `targets.py` — local-file variant writers, re-exported here for compatibility.

## Gotchas

- **A reconciled `latest` sim is Shutdown, never booted.** `ensure_fresh_sim` returns after
  create; nothing in this module boots it. If a caller assumes "fresh sim" means "running sim",
  it is wrong.
- **Android has no identifier until boot.** Its destination uses `identifier=None` between
  reconciliation and boot; launch runners reject an unresolved destination rather than passing an
  empty device id to a tool.
- **`_resolve_device_name` renders name templates with an EMPTY resources scope.** It calls
  `_make_scope(cwd, branch, {})`, so a template like
  `{{ SLUG }}-{{ VARIANT }}` works but anything referencing a resource (`{{ PORT }}`) raises —
  device names are resolved before resources exist.
- **Duplicate-named sims resolve to the first match.** `_ios_find_device_by_name` returns the
  first `isAvailable` device with that name across all runtime buckets; if two sims share a name
  (e.g. created manually) the later one is invisible to status/shutdown/destroy.
- **The TSV stays backward compatible.** Its historical `udid/model/ios` slots still encode
  simulator identifier/model/runtime or emulator name/device/image. Only the registry codec sees
  that layout; lifecycle code receives `SimulatorRecord` or `EmulatorRecord`.
- **Android boot has no map; it brute-forces.** `_android_running_serial` bounds `adb devices` at
  30 seconds, then queries each emulator serial individually with a 2-second ceiling. During boot,
  both limits are capped by the remaining wall-clock budget.
- **Orphan vs stale are different.** `_is_orphan_device` in `devices.py` flags a registry row
  whose underlying sim/AVD a user deleted by hand; `ensure_fresh_sim` treats a missing UDID/AVD
  as one trigger of `stale` and silently recreates.

## Why

**Auto-recreate on `latest`** exists so an Xcode or Android SDK update doesn't silently leave a
checkout pinned to a now-old OS while the developer thinks they are on the newest. The registry
row records what was created; when the live latest drifts past it, the stale sim is torn down and
rebuilt. Pinned variants encode an intentional version (e.g. "lowest supported OS, committed to
version control"), so they are explicitly exempt from this churn.

**Physical hardware is not lifecycle-owned** because Splashdown cannot meaningfully create or
destroy it. Hardware is discovered fresh and its native ID is passed straight to the launcher.
The separate claim registry persists checkout ownership because process lifetime, reboots, and
temporary disconnects must not let another live worktree silently take the same configured phone.

## Related

- `docs/features/device-targets.md` — user-facing device-target model and TOML schema (authoritative
  for behavior).
- `docs/tech/registry.md` — the machine-wide TSV coordinator; `DeviceRow`, `get_device`,
  `set_device`, and the `devices.tsv` schema that `ensure_fresh_sim` reads and writes.
- `docs/tech/platform-capabilities.md` — host support and subprocess failure classification.
