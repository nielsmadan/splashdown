---
title: Running and managing devices
description: Run, boot, refresh, and manage per-checkout simulators, emulators, and physical devices.
---

# Running and managing devices

```sh
splash run     [type] [variant]    # reconcile + start + build + launch
splash start   [type] [variant]    # reconcile + start (no build/launch)
splash stop    [type] [variant]    # shut down the device (preserves it)
splash destroy [type] [variant]    # delete the device + its registry entry
```

Both `type` and `variant` are optional. `type` is inferred when exactly one project target type is declared. An explicit, exact variant name also infers its type when that name exists under only one type in the merged project, local, and global catalog, so `splash run iphone17` can select a global physical device from a simulator-enabled project. A name shared by multiple types requires an explicit `simulator`, `emulator`, or `device`. Canonical type names and enabled project type prefixes win over same-named variants in the first slot. Name the type explicitly to select such a variant. Without an explicit variant, it defaults to `default`, then to the only declared variant if there's just one, else errors with the list of choices.

With a `splashdown.toml` present, `splash run` provisions the checkout's resources and refreshes
generated environment files before claiming or booting a device. It passes the resolved values
directly to the framework or custom launcher, overriding stale values inherited from the shell.
You can run it immediately after changing the recipe without reloading your shell environment.

For an iOS simulator, `splash start` and `splash run` open Xcode's Device Hub even if the simulator
is already booted. If the Device Hub app cannot be found, Splashdown opens Simulator.
See [Settings](settings.md) to supply a machine-wide custom simulator UI launcher.

## Platform support

| Target | macOS | Linux |
| --- | --- | --- |
| iOS simulator/device | Xcode required | Unsupported. Explicit commands return an actionable error |
| Android emulator/device | Android SDK required | Android SDK required |
| Ports, environment, and config | Supported | Supported |

An explicit unsupported target returns exit 1 with the missing host or tool requirement and no
traceback. Commands that inspect or reconcile both platforms, including `target refresh`, `target
prune`, `gc`, and status inspection, warn once, skip the unavailable platform, and continue
supported work. Status labels skipped targets `unavailable`. It does not report them as missing or
stale.

**Prefix matching** (on by default): you can abbreviate both `type` and `variant` to any unambiguous prefix: `splash run sim` resolves the simulator type, `splash run sim low` the `lowest-supported` variant. A prefix that matches more than one variant errors with the candidates. A type prefix wins over an identically-prefixed variant name. Toggle it off in [Settings](settings.md).

```sh
splash run                            # one type, one variant, no args needed
splash run simulator                  # picks `default`
splash run sim                        # prefix → simulator
splash run sim low                    # prefix → simulator / lowest-supported
splash run simulator lowest-supported
splash run iphone17                   # exact unique variant → its target type

splash target                         # show every declared variant + its live sim state
splash target claims                  # inspect machine-wide physical claims
splash stop    simulator              # shut down the running sim
splash destroy simulator small-screen # delete that variant's sim
splash target remove simulator repro-bug      # strip a local variant (and destroy its sim)
splash target remove simulator repro-bug --keep-instance   # toml-only edit
```

`target remove` only accepts variants declared in `splashdown.local.toml`. Recipe-owned or missing
variants and malformed config are rejected before any simulator or emulator is touched. If the
lifecycle step reports an error, the local declaration and registry row remain intact. If the
configured name changed after provisioning, removal still deletes the instance recorded in the
registry. An instance that is already absent does not block config cleanup.

Use `--keep-instance` when the SDK is unavailable or you intentionally want a config-only removal.
It removes the local declaration but leaves any instance and registry row untouched. If a row
exists, a later `splash target refresh` sees it as undeclared and destroys the retained instance.
Global removal is configuration-only and tells you to run refresh to reap instances that become
undeclared. `--global --keep-instance` is rejected because those two flags request the same
config-only behavior. Physical `device` targets have no managed instance, so their removal also
rejects `--keep-instance` instead of accepting an ineffective flag.

Framework auto-detected for `run`:

- `pubspec.yaml` → `flutter run -d <id>`
- `package.json` with `react-native` → `npx react-native run-ios --udid` (simulator) or `--device` (physical device) / `run-android --deviceId`. Optional `[project.ios] scheme`/`mode` and `[project.android] mode` forward `--scheme`/`--mode` to select the Xcode scheme / build variant (e.g. a `*Dev` scheme that copies `.env.development`).
- `package.json` with `expo` + `app.json` → `npx expo run:ios --device` / `run:android --device`, with explicit `--port` when `RCT_METRO_PORT` is set
- `*.xcodeproj` / `*.xcworkspace` at root (no JS/Flutter signals) → `xcodebuild build` → `xcrun simctl install`/`launch` (or `xcrun devicectl` for a physical device). Set `[project.ios] scheme` in the recipe. Without it, `splash run` builds the only shared scheme in the Xcode project, and stops before touching a simulator when there is none or more than one.
- `build.gradle*` + `settings.gradle*` at root (no JS/Flutter signals) → `./gradlew :module:installVariant` → `adb shell am start`. Conventional modules such as `include(":app")` are detected automatically. After installation, splashdown reads the selected variant's application ID from AGP's build metadata. `[project.android] application_id` is only needed for non-standard builds. `module`, `variant`, and `launch_activity` are also configurable there.
- Override via `[project] framework = "..."`

For the built-in React Native Android launcher, `splash run` passes `--active-arch-only` when
`[project.android] mode` is omitted or ends in `Debug` (case-insensitive). The React Native CLI
uses the selected device's architecture for these development builds. Explicit release modes
and other custom modes keep their configured architecture set. A custom `[project] run` command
is used as written.

React Native apps can use Expo modules without using Expo's launcher. When the `start`, `ios`,
or `android` package scripts invoke the React Native CLI, Splashdown selects React Native even
with `expo` installed and an `app.json` present.

`splash run` stays attached to the framework or custom launcher and leaves its standard streams connected, so interactive controls continue to work. Splashdown does not redact launcher output. Disable third-party SDK logging that prints credentials or tokens before running in shared terminals, recorded sessions, CI logs, or agent transcripts.

## Custom run command

Set `[project] run` when the built-in launcher isn't what you want: a different package manager (`yarn`/`pnpm` instead of `npx`), a monorepo subdir, `expo start --dev-client`, or any custom wrapper. It **replaces** the framework launcher (and skips framework detection), so it also works on a project splashdown doesn't recognize. splashdown still reconciles and boots the declared `[targets.*]` first. Your command is the launch step, run in a shell at the repo root.

`run` is either a single string (shared) or a `[project.run]` table with `ios`/`android` keys when they differ:

```toml
# Flutter, one command for both platforms:
[project]
run = "flutter run -d {device_id}"

# React Native with yarn, per platform:
[project.run]
ios     = "yarn react-native run-ios --udid {device_id}"
android = "yarn react-native run-android --deviceId {device_id}"
```

A `[project.run]` table may set only one platform, the other falls back to auto-detection. So `[project.run] ios = "..."` alone customizes iOS and leaves `splash run android` on the built-in launcher.

Placeholders substituted before the command runs (device values are shell-quoted, unknown `{...}` are left untouched):

| Placeholder | Value |
| --- | --- |
| `{device_id}` | the booted device's UDID (iOS) or adb serial (Android) |
| `{device_name}` | the sim / AVD / device name |
| `{platform}` | `ios` or `android` |

The command runs via a shell, so pipes, `&&`, `$ENV`, and `cd` work. In a monorepo, point it at the app: `[project.run] ios = "yarn --cwd apps/mobile react-native run-ios --udid {device_id}"`.

Write placeholders as standalone, unquoted arguments, such as `--device {device_id}`.
Splashdown adds the shell quoting needed for device names containing spaces or apostrophes.
Quoted, escaped, and embedded forms such as `"{device_name}"` or `--device={device_id}` are
rejected before provisioning or claiming a device.

For commands using placeholders, put shell substitutions (`$(...)`, `${...}`, or backticks),
compound expressions, special dollar quoting, comments, here-documents, and line continuations
in a script. Pass the device values to that script as arguments:

```toml
[project]
run = "./scripts/run-device.sh {device_id} {device_name}"
```

## Auto-upgrade: no more manual `mksim`/`simctl delete` after Xcode updates

Variants with `ios = "latest"` (the default) reconcile on every `splash run`. If the registered sim's iOS is older than the current latest, splashdown destroys the old sim and creates a new one in place. A healthy pinned variant such as `ios = "17.0"` is not upgraded. If its registered instance is missing, refresh recreates it at that declared runtime.

Some apps *require* a pinned older runtime: a pod that excludes arm64 for the simulator (e.g. Google ML Kit) only builds on an x86_64 sim, which only iOS ≤ 18.x provides. Against the default (newest, arm64-only) sim, `xcodebuild` fails with an opaque "Unable to find a destination". On a failed `react-native` iOS run, splash detects the exclusion and prints a ready-to-paste pin. Copy **both** values it gives you, `model` and `ios`, because a device model is runtime-specific: pinning an old runtime while leaving the model at the current default makes `simctl create` fail even though the runtime is installed. If no installed runtime has an x86_64 slice, the hint tells you to add an iOS 18.x runtime from Xcode > Settings > Components first.

```sh
splash gc                           # drop dead-checkout entries (ports, vars, sims)
splash target refresh               # reconcile registered devices, including undeclared/dead rows
splash target prune [ios|android]   # destroys every sim/AVD splashdown did NOT create
                                    # (the Xcode default-template pile, hand-made sims, etc.)
```

`target refresh` checks all registered checkouts, not only the current one. It removes undeclared
and dead-checkout instances without confirmation. Use `status all` first when you want a
fleet preview.

## iOS sim management

Backed by `xcrun simctl`. Default device type: latest iPhone Pro. Default runtime: latest installed. Sim name defaults to `<parent-dir>/<checkout-name>/<variant>-<path-hash>` so different worktrees, clones, and variants never collide. The hash is the first eight SHA-256 characters of the resolved checkout path. Override per-variant with `model = "..."` and `ios = "18.5"` in the recipe (or in `splashdown.local.toml` for an add-only variant).

## Android emulator management

Backed by `avdmanager` / `sdkmanager` / `emulator` / `adb` from `$ANDROID_HOME`. Default device profile: `pixel_9`. Default system image: latest installed, falling back to a known-good Android 34 image. AVD is created if missing, then booted detached. `splash` polls `adb` for the serial to appear.

For `splash target add emulator`, `--device` selects this Android hardware profile. It does not
select a connected physical device. Use `splash target add device` for guided phone setup, or
provide a target name and `--id` for a known phone. `--platform` is optional.

After upgrading from a version that generated names without the path hash, recreate each
default-named sim or emulator once with `splash destroy TYPE VARIANT --yes` followed by
`splash start TYPE VARIANT`. Existing healthy iOS rows keep using their recorded UDID until this
explicit recreation. Targets with an explicit `name` are unchanged.

## Physical devices

`splash run pixel` resolves a configured connected phone, claims it for this checkout, then builds
and launches. Discovery uses `xcrun devicectl` for iOS with Xcode 15 or later and `adb devices` for
Android. Splashdown matches the saved hardware ID, then passes the current native destination to
the framework launcher. For Android over Wi-Fi, that destination can differ from the hardware ID.

### Add a phone

For personal test devices shared across projects, run:

```sh
splash target add device --global
```

Omit `--global` to save in this checkout's `splashdown.local.toml`. Local addition requires a valid
`splashdown.toml`, so run `splash init` first. Global addition works independently of project
configuration. Add `--platform android` or `--platform ios` to limit discovery and setup guidance.

The guide scans physical phones and tablets, excluding simulators and emulators. Android entries
use the manufacturer and device name when available, with marketing names or model codes as a
fallback. The hardware ID remains the identity saved in config. Multiple verified Wi-Fi
connections to one phone appear as one entry.

Connection problems such as Android `unauthorized` or `offline` appear under **Phones needing
attention**, with the next step to take. Missing SDK tools appear under **Discovery problems**.
Choose **Set up an unlisted phone** even when another phone is already visible. The guide gives
USB and Wi-Fi instructions, including Xcode's pairing controls and separate Android pairing and
connection ports. Choose
**Phone setup complete · scan again** when ready.

Use the displayed letter shortcuts, starting with `q`, `w`, `e`, or use arrow keys and Enter.
Each completed menu is replaced by a summary of your choice. Long lists scroll within the
terminal height, and long labels are shortened to fit. The selected phone's full name and
hardware ID appear before saving.
After selecting a phone, type its command name, using Backspace to correct it, and review the
hardware ID and destination file.
Unsupported key combinations are ignored without entering stray characters or selecting a phone.
**Save target** creates the declaration. Escape or EOF cancels without saving, and Ctrl+C exits
with code 130. Adding a target does not claim it, prepare resources or grant project trust.

USB is the simplest first connection. Android setup requires USB debugging and accepting the
phone's debugging authorization prompt. iOS setup requires trusting and pairing with the Mac.
Developer Mode is needed to run development apps on iOS. The guide includes its Settings path,
restart and confirmation prompt, plus connection checks for both platforms. A discovered paired
phone may still need signing or installation setup.

For the full walkthrough, see [Prepare an iPhone](getting-started-mobile.md#prepare-an-iphone)
or [Prepare an Android device](getting-started-mobile.md#prepare-an-android-device). These cover
initial pairing, switching to Wi-Fi and what to do when the phone does not appear. The CLI guide
shows Android commands to run in another terminal. It does not exchange pairing codes itself.

If `splash status` cannot inspect a phone's identity or connection, it reports the target as
unavailable and includes the discovery error. Other phones with confirmed connections remain
visible. Retry after addressing the reported problem.

For scripts or a known hardware ID, supply the name and ID directly. Choose text or JSON output:

```sh
splash target add device pixel --platform android --id PXL1234 --global
splash target add device pixel --platform android --id PXL1234 --global --format json
```

Direct addition does not require a connected phone or installed SDK tools. The guide requires
terminal stdin and stderr and text output. Redirected stdin/stderr or JSON mode requires the
explicit named command. The saved name is the label for `splash run device pixel`, not a device-name
matcher. Duplicate target names are rejected without overwriting the existing declaration.

### Run and diagnose a phone

Before launch, Splashdown warns when resolved resource values contain loopback addresses such as
`localhost`, `127.0.0.1`, or `::1`. On a phone these refer to the phone itself. Use your development
machine's reachable LAN address for host services, or verify your port forwarding. The warning
names the affected variables without printing their values.

For React Native and Expo on a physical iPhone, it also checks discoverable app `Info.plist`
files for a nonempty `NSLocalNetworkUsageDescription`. For Expo without native plists, it checks
`expo.ios.infoPlist` in `app.json`. Dynamic config, build-variable descriptions, unreadable files,
and unfamiliar shapes require manual verification of the built app. These checks are advisory
and let the launch continue. They do not verify signing, network reachability, or the phone's
Local Network permission. Rebuild after changing the description and allow Local Network access
on the phone.

To keep an API host per checkout, use an explicit host resource and a template:

```toml
[resources.DEV_HOST]
type = "set"
default = "localhost"

[resources.API_BASE_URL]
type = "template"
template = "http://{{DEV_HOST}}:3000"
```

Before a phone run, set `DEV_HOST` to your computer's reachable LAN address, for example
`splash env set DEV_HOST=192.168.1.23`. The next `splash run` refreshes `API_BASE_URL` and the
generated files. Update the value after a network change. Use `splash env set DEV_HOST=localhost`
to restore localhost for an iOS simulator. Splashdown does not select a LAN interface automatically.

For a first iPhone build, open the app's Xcode workspace, select the intended scheme and phone,
and check Signing & Capabilities for the application target. Select the correct team and resolve
Xcode's certificate or provisioning-profile errors before a long CLI build. Splashdown currently
does not validate the selected signing identity or provisioning profile.

Declare physical targets in the committed recipe, the per-checkout local file, or the global
config. Targets from all three sources participate in claims. Undeclared phones discovered by
Xcode or ADB are never claimed or selected, even when only one phone is connected.

`splash target claim` and named `splash target release` work with global or local phone definitions
even when the selected directory has no `splashdown.toml` or `splashdown.env`. They do not run
preparation or generate those files. Claims belong to the selected directory. Existing invalid
or unreadable configuration still produces an error and preserves device ownership.

```toml
[targets.device.pixel]
platform = "android"
id = "PXL1234"
```

Every physical target requires an exact hardware `id`. `platform` is optional, and the table's
variant name is its convenient command label. Android discovery resolves the hardware serial
separately from the current USB or Wi-Fi connection. Do not save an `IP:port` or wireless discovery
service name as the ID. If Splashdown cannot establish the hardware identity, connect over USB
and rescan. A sole usable connection identified as USB by ADB takes precedence over Wi-Fi when both
identify the same phone. Multiple Wi-Fi endpoints with the same verified hardware ID and consistent
model information are combined into one phone. Conflicting models or unresolved duplicate
connections require reconnecting and rescanning.
Before claiming, and again after run's preflight checks, Splashdown verifies that the selected
connection still identifies the intended phone. A changed or unavailable connection stops the
command and asks you to reconnect and rerun it.

```sh
splash target                         # connection, claim, and concise owner state
splash target claims                  # machine-wide ownership, no device discovery
splash target claims --format json    # canonical owner paths for scripts

splash run pixel                      # claim if free, then build and launch
splash target claim pixel             # explicitly claim one configured target
device=$(splash target claim --available android)
splash target claim --available ios
splash target claim --available any
```

The `splash target` table shows `USB` or `Wi-Fi/LAN` for connected phones when the connection
type is known. Network connections share one label because the platform tools do not always
distinguish Wi-Fi from Ethernet. An unknown connection type still displays `connected`.
Disconnected, unavailable and ambiguous states take precedence over the connection type.
JSON keeps the state in `connection` and reports `connection_type` as `usb`, `network`, or `null`
when unknown or not applicable. The type describes the selected connection, so Android shows
`USB` when its usable USB connection takes precedence over a Wi-Fi connection to the same phone.

`claim --available` checks configured targets in recipe, local, then global order and prints only
the selected variant to stdout in text mode. Diagnostics use stderr. Add `--format json` to receive
`target`, `source`, `platform`, `hardware_id`, `owner`, `claimed_at`, and `status`.

A run against a free connected target claims it before any framework build, installation, or
launch. A target owned by this checkout is reused. A target owned by another live checkout fails
with its owner and claim time, and a disconnected configured target also fails before build. The
claim remains after the launcher exits or fails, so the owner can fix the problem and retry.

Claims belong to the checkout rather than to one process. Inspect and release them explicitly:

```sh
splash target release pixel           # release this checkout's target
splash target release --all           # release every claim owned by this checkout
splash target claim pixel --force     # transfer a live owner's claim to this checkout
splash target release pixel --force   # release a live owner's claim without taking it
```

Forced transfer and forced release warn the displaced checkout on its next ordinary
checkout-scoped `splash` command. The warning is consumed once. Completion, help, version output,
and the hidden post-checkout command do not consume it.

An older Android claim that stores a connection address still reserves its configured target.
It does not block claims for other targets. Update that target's definition to its hardware ID,
then run `splash target claim pixel` from the owning checkout to refresh its claim. The owner
and original claim time are preserved. Transferring it from another checkout still requires
`--force`.

Because Splashdown does not own the hardware, `start` only confirms connection and
`stop` or `destroy` does not control the phone. `splash stop device pixel` does not release the
claim. Claims are also removed by `splash deinit`, by `splash gc` after a checkout disappears, and
when another checkout explicitly forces a transfer or release.

### Claim one device for a new linked worktree

A project can opt into one best-effort allocation after a genuine linked worktree is created:

```toml
[project.worktree]
claim_device = "android" # ios | android | any
```

The hook provisions resources first, then runs a trusted bootstrap when configured, then attempts
the claim. It does not run for the primary checkout or ordinary branch and file checkouts. Device
discovery has a five-second total budget. No free connected match, missing platform tooling, and a
discovery timeout are non-fatal, so the completed worktree creation still succeeds. Retry the
command printed by the hook, for example:

```sh
splash target claim --available android
```

Declare test phones once with `splash target add device --platform ios --global` to make them
available in every project. See
[machine-wide test devices](overrides.md#machine-wide-test-devices).
