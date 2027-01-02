# Technical / Architecture

How splashdown is built — module internals, the data flow, and the cross-cutting patterns
that constrain the whole package. This is the implementation layer; for what each feature
does for the user, see [`../features/overview.md`](../features/overview.md). `AGENTS.md` (repo root)
is the canonical contributor summary. These docs go deeper, per subsystem.

## Module docs
- [registry.md](registry.md) — `registry.py`: the machine-wide `fcntl`-locked TSV coordinator
  (ports/kv/devices), port allocation, lazy GC, row-forgery prevention.
- [slots.md](slots.md) — `slot_types.py` + `slot_backend.py` + `slots.py`: machine-wide
  capacity-limited VM slot pools, Tart inspection, PID start-time liveness, FIFO wait queue, and
  read-only inspection.
- [provisioning.md](provisioning.md) — `provisioning.py`: `provision()` resource resolution and
  the output writers.
- [recipe-and-templates.md](recipe-and-templates.md) — `recipe.py` + `tomlio.py`: recipe/local/global
  parsing, the AST-sandbox template engine, topo sort, and comment-preserving TOML writes.
- [scanning-and-extension.md](scanning-and-extension.md) — `scanner.py` + `profile_core.py` +
  `profiles*.py` + `agentdocs.py` + `loaders.py`: project detection, extension points, and
  generated agent guidance.
- [devices.md](devices.md) — `devices.py`: cross-platform lifecycle policy;
  `device_ios.py`/`device_android.py`: platform adapters; `device_tools.py`: finite subprocess
  deadlines; `device_discovery.py` and `device_onboarding.py`: observed phone state and guided
  setup; `target_authoring.py`: safe direct/guided target creation; `launching.py`: framework selection and launch dispatch.
- [wiring.md](wiring.md) — `wiring.py`: framework-wiring checks and autopatches;
  `yamltext.py`: the comment-stripping and YAML value-region readers both the checks and the
  hook-configuration editors use; `jsontext.py`: the byte-preserving JSON member splicer they and
  the loader wiring share; `doctor.py` owns check selection, execution, and repair accounting.
  `cli_output.py` renders its shared results.
- [cli-and-commands.md](cli-and-commands.md) — `cli.py` + `commands.py` + `status.py` +
  `cli_output.py` + `results.py` + `interaction.py` + `project_selection.py`: parser/dispatch,
  shared result and confirmation boundaries, recipe-free selection, and legacy output ownership.
  `terminal.py` supplies control-character escaping for diagnostics and the interactive picker.
  The same guide covers `hooks.py`, `hook_configs.py`, and quiet `completion.py` integration.
  Port-owner snapshots live in `port_inspection.py`; tool prerequisites, Pods consistency,
  bounded Watchman checks, and device-network hints live in `runtime_checks.py`. Doctor composes
  diagnostics; launch orchestration uses the contextual device-network hints.
- [platform-capabilities.md](platform-capabilities.md) — host support, capability errors, and the
  audited subprocess-failure contract.
- [bootstrap.md](bootstrap.md) — clone trust, worktree completion, lifecycle locking, and the
  creation-only post-checkout execution path.
- [release.md](release.md) — versioning, changelog generation, release tags, GitHub publishing,
  and the Homebrew tap update.

## Data flow (end to end)
`scanner.py` (detect → `ProjectInventory`) → categorized `profiles_*.py` implementations
assembled by `profiles.py` into `catalog.py` →
`recipe.py` (parse + template engine) → `provisioning.py` (`provision()` resolves resources) →
`registry.py` (machine-wide allocation). Alongside: `loaders.py` wires the env loader, `devices.py`
reconciles target state through the platform adapters, `launching.py` dispatches app launchers,
`wiring.py` defines framework checks,
`doctor.py` orchestrates them, and `agentdocs.py` derives and
synchronizes sentinel-managed `AGENTS.md`/`CLAUDE.md` guidance during init and deinit.
`hooks.py` owns git-hook detection, the marked `.gitignore` block for local and generated files,
and mise-directive wiring, and is consumed directly
by `loaders.py`, `wiring.py`, and `commands.py`; `hook_configs.py` sits below it and holds the
per-manager post-checkout configuration editors. `cli.py`/`commands.py` are the entry + orchestration.
`bootstrap.py` owns Git-scoped trust/completion state and coordinates its lifecycle locks.
`results.py` validates shared outcomes, `interaction.py` enforces terminal confirmation, and
`project_selection.py` selects identity without parsing recipes. `status.py` gathers shared command results, `status_targets.py` caches read-only target observations,
and `cli_output.py` renders command output. AI, env inspection, and status use the shared result boundary; trust/bootstrap
and the hidden hook keep their early, command-specific boundary.
`src/splashdown/__init__.py` is the seam that ties them together.

## Cross-cutting patterns (read before editing any module)
- **Re-export hub.** `src/splashdown/__init__.py` re-exports the path/name constants from
  `constants.py` (`RECIPE_NAME`, `LOCAL_NAME`, `ENV_FILE_NAME`, registry paths) and nearly every
  symbol — including private `_`-prefixed helpers — so tests reach internals as `sd.<name>` and
  monkeypatch them. Consequence: renaming a private helper is a breaking change to the hub list
  and the test suite.
- **Acyclic internal imports.** Internal modules never import the package root. Dependency-free
  `constants.py`, `catalog.py`, and `inventory.py` provide shared seams; `launching.py` sits above
  runners/profiles, and `doctor.py` sits above profiles/wiring. Pylint's `cyclic-import` checker
  analyzes the whole package and fails CI if a backward edge is introduced. `__init__.py` still
  imports the `profiles.py` facade first so its explicit ordered catalog is populated before
  public consumers are re-exported, but no submodule depends back on it.
- **Hot-path discipline.** Bare `splash` and the post-checkout event handler use the read and
  provision path, which only *reads* TOML via stdlib `tomllib`. `tomlkit` (TOML *writing*) is imported at
  `tomlio.py` top level, but `tomlio` itself is lazy-imported by its callers and never re-exported,
  so the read path never loads it. `__version__` and other costly lookups are lazy in `__init__.py`.
  Keep the read path light. Runtime dependencies are `argcomplete`, `tomlkit`, and `pyflyrail`
  from PyPI (imported as `flyrail`). Flyrail owns agent-guidance lifecycle and loads only in
  `agentdocs.py` lifecycle helpers, so CLI import, help, completion, post-checkout handling, and
  pure guidance rendering leave it unloaded. It shares the existing TOML parser dependency, while
  its read path also avoids importing that parser.
- **Lexical YAML seams.** `yamltext.py` holds `_strip_hash_comment_lines`, `_strip_hash_comments`,
  `_yaml_flow_value`, and `_yaml_key_regions`. It depends only on `constants.py`, so `wiring.py`,
  the `profiles_*` checks, and `hook_configs.py` all read value slots the same flow-aware,
  comment-stripped way without an import cycle. Splashdown ships no YAML parser: any shape these
  helpers cannot place exactly is reported as unrecognized rather than guessed at.
- **One line splitter.** `constants.split_lines` splits on the text's own `newline_for` ending and
  nothing else. `str.splitlines` also breaks on vertical tab, form feed, the information
  separators, NEL, and the Unicode separators, so an editor that rewrote from it would promote any
  of those to a real line break and splice its own block through the value carrying one. Every
  reader of a project file, a destination, or a registry row goes through it; only subprocess
  output and in-tree constant strings may use `str.splitlines`.
- **One JSON editing policy.** `jsontext.py` splices a project-owned JSON document: it locates the
  member splashdown owns and replaces only those bytes, so hand formatting, tab indentation, and
  every nested literal survive. A whole-document `json.dumps` is for a document splashdown
  creates; the loader wiring falls back to one only when a splice cannot be read back as the data
  it intended, and the framework autofixes decline to write rather than reflow. `hook_configs.py`,
  `wiring.py`, and `loaders.py` all edit through it.
- **Safe editable files.** `safe_files.py` is the dependency-free seam for framework autofixes,
  hook repairs, and local target changes. It rejects symlinked path components and non-regular
  destinations, opens existing files without following the final link where the platform supports
  it, and atomically replaces the directory entry while preserving mode and requested text
  conventions.
- **TSV registry contract.** All machine-wide state is flat TSV, protected by stable sidecar
  `fcntl` locks and committed with same-directory atomic replacement. Checkout-scoped operation
  locks use a bounded hash-shard set to serialize registry changes, output-file writes, target
  edits, and device lifecycle side effects. The format has **no escaping** — `_tsv_field` rejects
  tab plus every line-break lookalike to prevent row forgery. See registry.md.

## Why this shape
Python for zero install friction (brew vendors `python@3.13`); a flat TSV + `fcntl` instead of a
DB so the registry is dependency-free and inspectable; an AST-walking template sandbox (not `eval`)
because clone trust covers recipes from future refs processed by the post-checkout hook.
