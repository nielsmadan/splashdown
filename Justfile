# Splashdown — per-checkout resource provisioner.
# `just` task runner: https://github.com/casey/just

[private]
default:
    @just --list

# Prepare this checkout for work: dependencies, hooks, then verify.
setup:
    @uv sync
    @lefthook install
    @just doctor

# Verify the tools and checkout state this repo needs.
doctor:
    #!/usr/bin/env bash
    set -uo pipefail
    fail=0
    need() {
        if command -v "$1" >/dev/null 2>&1; then
            printf '  ok       %s\n' "$1"
        else
            printf '  MISSING  %-12s install: %s\n' "$1" "$2"; fail=1
        fi
    }
    need uv "https://docs.astral.sh/uv/getting-started/installation/"
    need lefthook "brew install lefthook"
    if [ -f "$(git rev-parse --git-path hooks/pre-commit)" ]; then
        printf '  ok       git hooks\n'
    else
        printf '  MISSING  %-12s run: just setup\n' 'git hooks'; fail=1
    fi
    [ "$fail" -eq 0 ] && printf 'Everything in place.\n'
    exit $fail

# --- Dev ---

test:
    @uv run pytest tests/ scripts/ -q

test-verbose:
    @uv run pytest tests/ scripts/ -v

# Networked compatibility canary: latest Vite + real init + worktree hook + two servers.
# Not part of `check`; use SPLASH_SMOKE_KEEP=1 to retain its temporary workspace and logs.
smoke-first-use:
    @bash tests/smoke/first-use-vite.sh

# Run tests with the coverage gate (fail_under in pyproject.toml); reports in htmlcov/ and coverage.xml.
coverage:
    #!/usr/bin/env bash
    set -euo pipefail
    base=$(mktemp -d)
    trap 'rm -rf "$base"' EXIT
    uv run pytest tests/ scripts/ -q --cov --cov-report=term-missing --cov-report=html \
        --cov-report=xml --basetemp="$base/pytest"

# Lint with ruff.
lint:
    @uv run ruff check

# Check the package for circular imports with Pylint.
lint-imports:
    @uv run pylint src/splashdown

# Format the codebase with ruff.
format:
    @uv run ruff format

# Type-check src/splashdown and scripts with mypy.
typecheck:
    @uv run mypy

# Lint, format check, import cycles and type check, without the test suite.
check-static:
    @uv run ruff check
    @uv run ruff format --check
    @uv run pylint src/splashdown
    @uv run mypy

# check-static plus the test suite.
check: check-static
    @uv run pytest tests/ scripts/ -q

# Build sdist, then the wheel from that sdist, into ./dist
build:
    @rm -rf dist build *.egg-info
    @uv build --sdist
    @uv build --wheel dist/splashdown-*.tar.gz

# Build the sdist and wheel, then install each into a fresh environment and smoke-test it.
check-dist: build
    #!/usr/bin/env bash
    set -euo pipefail
    version=$(uv version --short)
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    for archive in "dist/splashdown-${version}-py3-none-any.whl" "dist/splashdown-${version}.tar.gz"; do
        if [ ! -f "$archive" ]; then
            echo "check-dist: $archive was not built" >&2
            exit 1
        fi
        env_dir="$work/$(basename "$archive")-env"
        uv venv --quiet --python 3.13 "$env_dir"
        uv pip install --quiet --python "$env_dir/bin/python" "$archive"
        reported=$(cd "$work" && "$env_dir/bin/splash" --version)
        if [ "$reported" != "splashdown $version" ]; then
            echo "check-dist: $archive reports '$reported', expected 'splashdown $version'" >&2
            exit 1
        fi
    done

# Generate and verify the Homebrew runtime resources into .cache/release/bundle/splashdown.rb; source_sha defaults to HEAD's archive.
check-homebrew-resources source_sha="":
    #!/usr/bin/env bash
    set -euo pipefail
    sha={{quote(source_sha)}}
    if [ -z "$sha" ]; then
        version=$(uv version --short)
        sha=$(git archive --format=tar.gz --prefix="splashdown-${version}/" HEAD | shasum -a 256 | cut -d' ' -f1)
    fi
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    mkdir -p .cache/release/bundle
    uv run python {{quote(justfile_directory() / "scripts" / "homebrew_resources.py")}} \
        --source-sha "$sha" --cache "$work/resources" --verify-install "$work/venv" \
        --output .cache/release/bundle/splashdown.rb
    ruby -c .cache/release/bundle/splashdown.rb

# Install the current source as the global `splash` binary via uv.
install:
    @uv tool install --reinstall --force .
    @echo "Installed: $(which splash)"

install-editable:
    @uv tool install --reinstall --force --editable .
    @echo "Installed (editable): $(which splash)"

# Remove the locally-installed splash binary.
uninstall:
    @uv tool uninstall splashdown

clean:
    @rm -rf dist build *.egg-info .pytest_cache htmlcov .coverage coverage.xml site

# --- Docs ---
#
# User docs site (Zensical), published to splashdown.dev. Config in mkdocs.yml,
# pages in docs/user/. Zensical is a dev-only dependency (the `docs` group).

# Build the docs site into ./site (strict: fails on broken links/nav).
build-docs:
    @uv run --group docs zensical build -f mkdocs.yml --strict

# Serve the docs locally with live reload (http://localhost:8000).
serve-docs:
    @uv run --group docs zensical serve -f mkdocs.yml

# Needs `vhs` (brew install vhs) + `splash` on PATH; runs in a throwaway temp
# project with an isolated registry, so your real state is untouched.
# Record docs/user/assets/demo.gif from demo/demo.tape, then overlay captions + arrows
# (pillow/numpy pulled ephemerally via uv, so no project dep is added).
demo:
    @command -v vhs >/dev/null || { echo "install vhs first: brew install vhs"; exit 1; }
    @vhs demo/demo.tape
    @uv run --with pillow --with numpy python demo/annotate.py
    @echo "→ wrote docs/user/assets/demo.gif"

# --- Release ---

[positional-arguments]
release *args:
    @curtains "$@"
