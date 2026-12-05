# Documentation

Map of the `docs/` tree. `README.md` (repo root) is the authoritative user-facing manual;
`AGENTS.md` holds agent/contributor guidance. These docs go deeper, split by
**audience and format**.

## Two audiences

- **Using splashdown** (you run `splash`): start at `README.md`; deeper walkthroughs in
  [`user/`](user/index.md). Verbose, task-oriented, example-driven.
- **Building splashdown** (contributors + coding agents): [`features/`](features/overview.md)
  for *what* each feature does (a terse behavior reference) and [`tech/`](tech/overview.md) for
  *how* it's implemented. Concise and symbol-first, without brittle numeric source anchors.

Open work (backlog, review findings) is tracked as tasks in the `splashdown` cadet project, not in
these docs.

## Sections
- [user/](user/index.md): how-to guides for people using the tool (e.g. monorepo setup).
  README links here. Human-format; agents don't load these by default.
- [features/](features/overview.md): what each feature does, kept in sync with the code. The
  behavior reference for contributors and agents. Owned by the `doc` skill.
- [tech/](tech/overview.md): module internals, data flow, cross-cutting patterns (re-export hub,
  import order, hot-path discipline, the TSV registry). Owned by the `doc` skill.
- [decisions/](decisions/overview.md): append-only records of cross-cutting choices and their
  tradeoffs. Current behavior remains in `features/` and `tech/`.
- [product/](product/overview.md): personas, jobs-to-be-done, dated product reviews (the
  why / for-whom layer). Owned by the `review-product` skill.
- [tests/](tests/qa-1.0/README.md): repeatable manual QA procedures and dated run records for
  scenarios the unit suite must not depend on (real external tooling, real Git events, real
  hardware). Automated coverage stays in `tests/` at the repo root.

## Layering
`product/` (who & why) → `features/` (what it does, tracks code) → `tech/` + source in
`src/splashdown/` (how). `user/` is the human-facing view of the same behavior, in walkthrough
form. `decisions/` records why cross-cutting constraints were adopted, and `docs/tests/` records
what a manual run actually observed. `doc --update` keeps
`features/` and `tech/` in sync with code; `review-product` checks `product/` ↔ `features/`.
