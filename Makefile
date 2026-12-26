MDLINT ?= markdownlint-cli2
# `make fmt` and `make check-fmt` call mdtablefix directly. `--git` selects the
# Markdown files Git tracks and `--include-untracked` adds the untracked files
# Git does not ignore, so a new document is formatted before it is staged.
# Both modes need mdtablefix 0.6.0 or later; CI pins the version at the
# install-mdtablefix step.
MDTABLEFIX ?= mdtablefix
MDTABLEFIX_SELECT = --git --include-untracked
MDTABLEFIX_EXTENSIONS = --md-exts md,markdown,mdx
MDTABLEFIX_RULES = --wrap --renumber --breaks --ellipsis --fences
MARKDOWN_GLOBS = '*.md' '*.markdown' '*.mdx'
NIXIE ?= nixie
YAMLLINT ?= yamllint
ACTIONLINT ?= actionlint
TOOLS = $(MDLINT) $(YAMLLINT) $(ACTIONLINT) uv
VENV_TOOLS = pytest ruff
RUST_DIR ?= rust
CARGO ?= cargo
# Rust 1.88.0 is Cuprum's published compatibility floor. It was 1.87.0 for the
# `std::io::pipe` constructor; `encoding_rs` 0.8.44, which now owns incremental
# UTF-8 replacement decoding, declares Rust 1.88 in its own manifest. The
# stable toolchain remains the required route for release, coverage, Whitaker,
# and the explicit `make msrv-check` run.
MSRV_TOOLCHAIN ?= 1.88.0
# A separately selected stable toolchain exercises Cargo's cache-friendly
# warning policy without changing the published source compatibility floor.
override MODERN_STABLE_TOOLCHAIN := 1.99.1
override MODERN_STABLE_TARGET_DIR := $(CURDIR)/$(RUST_DIR)/target/modern-stable
override MODERN_STABLE_RUSTFLAGS := -C codegen-units=1
DEV_FAST_TOOLCHAIN ?= nightly-2026-08-23
DEV_FAST_CRANELIFT_COMPONENT ?= rustc-codegen-cranelift
# Clippy is a separate rustup component from the backend, but `rust-lint` runs
# it through this same nightly, so the prerequisite gate must require it.
DEV_FAST_LINT_COMPONENT ?= clippy
# LLVM is the default backend (Cranelift disabled estate-wide on 14 November
# 2026; review 14 May 2027), so the gate does not require the Cranelift
# component. To opt in for one invocation, leaving the approved fragment
# unchanged, run with `CARGO_PROFILE_DEV_CODEGEN_BACKEND=cranelift` and
# `DEV_FAST_REQUIRED_COMPONENTS="rustc-codegen-cranelift clippy"`.
DEV_FAST_REQUIRED_COMPONENTS ?= $(DEV_FAST_LINT_COMPONENT)
# The selected Cargo fragment is repository-fixed state, not a caller input.
# `override` is load-bearing, not decoration: a plain or `?=` definition still
# yields to an ordinary environment variable, and any non-override definition
# yields to a command-line variable. With either, `make dev-build
# DEV_FAST_RUST_CONFIG=/tmp/other.toml` would run the accelerated route under a
# configuration the project never approved while `dev-fast-check` still passed.
# Both names need it: the second because a caller could otherwise replace the
# derived value directly. Anything needing a different Cargo configuration is
# outside this route and does not use it.
override DEV_FAST_CONFIG_RELATIVE := tools/dev-fast/config.toml
override DEV_FAST_RUST_CONFIG := ../$(DEV_FAST_CONFIG_RELATIVE)
DEV_FAST_MOLD_VERSION_FILE ?= tools/mold/VERSION
DEV_FAST_MOLD_VERSION := $(strip $(shell tr -d '\r\n' < $(DEV_FAST_MOLD_VERSION_FILE)))
DEV_FAST_MOLD_VERSION_PATTERN = $(subst .,\.,$(DEV_FAST_MOLD_VERSION))
DEV_FAST_CARGO_BRIDGE ?= tools/dev-fast/cargo
DEV_FAST_HOST_IS_LINUX := $(if $(filter Linux,$(shell uname -s)),yes)
# `CARGO` remains a caller-injectable single executable. Maturin can select
# that executable but cannot pass Cargo's configuration-file `--config` form.
DEV_FAST_CARGO_COMMAND = RUSTUP_TOOLCHAIN=$(DEV_FAST_TOOLCHAIN) $(CARGO) --config $(DEV_FAST_RUST_CONFIG)
MSRV_CARGO_COMMAND = RUSTUP_TOOLCHAIN=$(MSRV_TOOLCHAIN) $(CARGO)
override MODERN_STABLE_ENV = env -u RUSTC -u CARGO_ENCODED_RUSTFLAGS \
	-u CARGO_ENCODED_RUSTDOCFLAGS -u CARGO_BUILD_WARNINGS \
	RUSTUP_TOOLCHAIN=$(MODERN_STABLE_TOOLCHAIN) CARGO=$(CARGO) \
	CARGO_TARGET_DIR=$(MODERN_STABLE_TARGET_DIR) \
	RUSTFLAGS="$(MODERN_STABLE_RUSTFLAGS)"
override MODERN_STABLE_CARGO_ENV = $(MODERN_STABLE_ENV) CARGO_BUILD_WARNINGS=deny
override MODERN_STABLE_CARGO = $(MODERN_STABLE_CARGO_ENV) $(CARGO)
override MODERN_STABLE_RUSTDOC_CARGO = $(MODERN_STABLE_ENV) $(CARGO)
override MODERN_STABLE_TOOLCHAIN_CHECK_COMMAND = \
	components="$$(rustup component list --installed --toolchain "$(MODERN_STABLE_TOOLCHAIN)")" || { printf 'cannot inspect the components installed for %s\n' "$(MODERN_STABLE_TOOLCHAIN)" >&2; exit 1; }; \
	printf '%s\n' "$$components" | grep -q '^clippy' || { printf 'install clippy for %s before using modern-stable\n' "$(MODERN_STABLE_TOOLCHAIN)" >&2; exit 1; }; \
	rustc_output="$$(rustup run "$(MODERN_STABLE_TOOLCHAIN)" rustc -vV)" || { printf 'cannot run rustc with %s\n' "$(MODERN_STABLE_TOOLCHAIN)" >&2; exit 1; }; \
	cargo_output="$$(env -u RUSTC RUSTUP_TOOLCHAIN=$(MODERN_STABLE_TOOLCHAIN) $(CARGO) -V)" || { printf 'CARGO=%s does not honour rustup toolchain selection for %s\n' "$(CARGO)" "$(MODERN_STABLE_TOOLCHAIN)" >&2; exit 1; }; \
	rustc_release="$$(printf '%s\n' "$$rustc_output" | sed -n 's/^release: //p')"; \
	case "$$rustc_release" in "$(MODERN_STABLE_TOOLCHAIN)") ;; *) printf 'expected rustc %s, got %s\n' "$(MODERN_STABLE_TOOLCHAIN)" "$$rustc_release" >&2; exit 1 ;; esac; \
	case "$$cargo_output" in "cargo $(MODERN_STABLE_TOOLCHAIN) "*) ;; *) printf 'CARGO=%s does not honour rustup toolchain selection for %s (got: %s)\n' "$(CARGO)" "$(MODERN_STABLE_TOOLCHAIN)" "$$cargo_output" >&2; exit 1 ;; esac; \
	printf '%s\n' "$$rustc_output"; printf '%s\n' "$$cargo_output"
RUST_DEBUG_CARGO = $(if $(DEV_FAST_HOST_IS_LINUX),$(DEV_FAST_CARGO_COMMAND),$(CARGO))
RUST_DEBUG_PREREQUISITE = $(if $(DEV_FAST_HOST_IS_LINUX),dev-fast-check)
# Parse release spellings without re-parsing caller-provided flags in a shell.
maturin_release_profile = $(strip $(if $(1),$(if $(and $(filter --profile,$(firstword $(1))),$(filter release,$(word 2,$(1)))),yes,$(call maturin_release_profile,$(wordlist 2,$(words $(1)),$(1))))))
MATURIN_DEVELOP_IS_RELEASE := $(strip $(filter --release -r --profile=release,$(MATURIN_DEVELOP_FLAGS)) $(call maturin_release_profile,$(MATURIN_DEVELOP_FLAGS)))
DEVELOP_DEV_FAST_ENABLED := $(if $(DEV_FAST_HOST_IS_LINUX),$(if $(MATURIN_DEVELOP_IS_RELEASE),,yes))
DEVELOP_DEV_FAST_PREREQUISITE = $(if $(DEVELOP_DEV_FAST_ENABLED),dev-fast-check)
DEVELOP_DEV_FAST_ENV = $(if $(DEVELOP_DEV_FAST_ENABLED),RUSTUP_TOOLCHAIN=$(DEV_FAST_TOOLCHAIN) DEV_FAST_CARGO=$(CARGO) CARGO=$(DEV_FAST_CARGO_BRIDGE))
DEV_FAST_CHECK_COMMAND = test "$(DEV_FAST_HOST_IS_LINUX)" = yes || { printf '%s\n' 'dev-fast is supported only on Linux; use the stable backend on this host' >&2; exit 1; }; test -f "$(DEV_FAST_CONFIG_RELATIVE)" || { printf 'dev-fast configuration is missing: %s\n' "$(DEV_FAST_CONFIG_RELATIVE)" >&2; exit 1; }; command -v mold >/dev/null 2>&1 || { printf 'mold %s is required for Linux dev-fast builds\n' "$(DEV_FAST_MOLD_VERSION)" >&2; exit 1; }; mold --version | grep -q '^mold $(DEV_FAST_MOLD_VERSION_PATTERN)\($$\|[[:space:]]\)' || { printf 'mold %s is required for Linux dev-fast builds\n' "$(DEV_FAST_MOLD_VERSION)" >&2; exit 1; }; components="$$(rustup component list --installed --toolchain "$(DEV_FAST_TOOLCHAIN)")" || { printf 'cannot inspect the components installed for %s\n' "$(DEV_FAST_TOOLCHAIN)" >&2; exit 1; }; for component in $(DEV_FAST_REQUIRED_COMPONENTS); do printf '%s\n' "$$components" | grep -q "^$$component" || { printf 'install %s for %s before using dev-fast\n' "$$component" "$(DEV_FAST_TOOLCHAIN)" >&2; exit 1; }; done
DEV_FAST_TEST_RUSTFLAGS = $(TEST_RUSTFLAGS) $(if $(DEV_FAST_HOST_IS_LINUX),-Zthreads=8 -Clink-arg=-fuse-ld=mold)
DEV_FAST_TEST_COMMAND = if $(LOCAL_TOOL_ENV) command -v cargo-nextest >/dev/null 2>&1; then $(LOCAL_TOOL_ENV) cargo-nextest --version | head -1 | $(NEXTEST_VERSION_OK) || { $(NEXTEST_FLOOR_MESSAGE); }; cd $(RUST_DIR) && $(LOCAL_TOOL_ENV) RUSTFLAGS="$(DEV_FAST_TEST_RUSTFLAGS)" $(DEV_FAST_CARGO_COMMAND) nextest run $(NEXTEST_FLAGS) $(BUILD_JOBS); else echo "cargo-nextest not found; falling back to cargo test." >&2; cd $(RUST_DIR) && RUSTFLAGS="$(DEV_FAST_TEST_RUSTFLAGS)" $(DEV_FAST_CARGO_COMMAND) test $(TEST_FLAGS) $(BUILD_JOBS) -- --test-threads=$(TEST_JOBS); fi
RUSTFMT_TOOLCHAIN ?= nightly-2026-05-28
RUSTFMT_CARGO ?= $(CARGO) +$(RUSTFMT_TOOLCHAIN)
WHITAKER ?= whitaker
BUILD_JOBS ?=
RUST_FLAGS ?= -D warnings
RUSTDOC_FLAGS ?= --cfg docsrs -D warnings
DOCTEST_RUSTDOC_FLAGS = $(RUSTDOC_FLAGS) $(if $(DEV_FAST_HOST_IS_LINUX),-Zunstable-options --display-doctest-warnings --doctest-build-arg=-D --doctest-build-arg=warnings)
CARGO_FLAGS ?= --all-targets --all-features
CLIPPY_FLAGS ?= $(CARGO_FLAGS) -- $(RUST_FLAGS)
# The test-thread count, for nextest and for the `cargo test` fallback alike. It
# is never a Cargo build limit: `cargo test --jobs` would cap compilation and
# ignore a caller's `CARGO_BUILD_JOBS`. One by default so a developer's laptop
# keeps a core for the editor; CI raises it to the vCPU count of the runner the
# job is billed for, and never above it.
TEST_JOBS ?= 1
TEST_FLAGS ?= $(CARGO_FLAGS)
NEXTEST_FLAGS ?= $(TEST_FLAGS) --test-threads $(TEST_JOBS)
# The oldest nextest that understands `global-timeout`, the whole-run budget
# `rust/.config/nextest.toml` declares. Nextest warns about keys it does not
# recognize and keeps going, so an older release drops that tier silently
# while the suite still passes; rust/.config/nextest.toml declares the same
# floor for any nextest from 0.9.55, and this check covers the older releases
# that ignore the declaration too.
NEXTEST_MIN_VERSION ?= 0.9.100
# Standard input is the version lines to test, so one awk program serves
# every tool rather than one sort-and-grep pipeline per site. `sort -V` is
# not portable, and MSYS sort has no version ordering at all. The version is
# the first dotted-numeric field, matched by shape rather than by position:
# `cargo-nextest 0.9.133 (65e806bd5 2026-04-14)` puts it in $2, and a build
# that omits the parenthesized parts would shift any fixed position.
#
# The `END` guard rejects empty input, which is the one input that must not
# pass: a version check whose subject never arrived has nothing to certify.
# `command -v` can find a `cargo-nextest` that the subsequent call cannot
# run -- the probe resolves against LOCAL_TOOL_ENV's PATH, so a tool in
# ~/.local/bin passes it on a host whose ambient PATH lacks that directory.
# The call then fails with 127 and prints nothing, and without the guard
# that empty stream reads as a version above the floor. The call sites
# therefore carry LOCAL_TOOL_ENV as well, so both see one PATH; the guard
# keeps the check honest for any other way the output can go missing.
NEXTEST_VERSION_OK = awk -v min="$(NEXTEST_MIN_VERSION)" 'NR == 1 { for (i = 1; i <= NF; i++) if ($$i ~ /^[0-9]+([.][0-9]+)+$$/) { split($$i, found, "."); split(min, floor, "."); for (j = 1; j <= 3; j++) { if (found[j] + 0 > floor[j] + 0) exit 0; if (found[j] + 0 < floor[j] + 0) exit 1 } exit 0 } exit 1 } END { if (NR == 0) exit 1 }'
NEXTEST_FLOOR_DIAGNOSTIC = printf 'cargo-nextest %s or newer is required: its version probe was empty, unparsable, or below the global-timeout support floor in rust/.config/nextest.toml\n' "$(NEXTEST_MIN_VERSION)" >&2
NEXTEST_FLOOR_MESSAGE = $(NEXTEST_FLOOR_DIAGNOSTIC); exit 1
DOCTEST_FLAGS ?= --workspace --doc --all-features $(BUILD_JOBS)
TEST_RUSTFLAGS ?= $(RUST_FLAGS) -C codegen-units=1
WHITAKER_RUSTFLAGS ?= $(RUST_FLAGS) -C codegen-units=1
# Whitaker's `--all` selects its lint libraries, rather than Cargo packages.
# Keep the package boundary explicit and Makefile-owned so every Rust member is
# checked even when the wrapper's library-selection semantics change.
override WHITAKER_PACKAGES := cuprum-rust cuprum-streams cuprum-native-io
# Both the package list and the flags built from it are `override`n. Marking
# only the list would leave the derived flags caller-writable, and a caller
# could pass `WHITAKER_PACKAGE_FLAGS=--package evil` to displace every audited
# package while the list itself still looked intact.
override WHITAKER_PACKAGE_FLAGS := $(foreach package,$(WHITAKER_PACKAGES),--package $(package))
# The audited Whitaker command is Makefile-owned end to end. It does not forward
# `CARGO_FLAGS`: that variable is caller-overridable, so a caller could pass
# `--config ../tools/dev-fast/config.toml` after Whitaker's `--` separator and
# quietly acquire the development fragment on a route that must stay
# fragment-free. The flags below are the whole of what Whitaker may receive.
override WHITAKER_CARGO_FLAGS := $(WHITAKER_PACKAGE_FLAGS) \
	--all-targets --all-features
# Extra flags for the `maturin develop` invocation in the `develop` target.
# Empty by default: a debug build is what contributors and the extension-tests
# job want. The benchmark ratchet needs an optimized build, and an optimized
# build is the *only* thing it needs differently, so it passes `--release`
# here rather than restating the three-step build sequence inline.
MATURIN_DEVELOP_FLAGS ?=
# Modern-stable development calls Maturin directly through the project venv.
MATURIN ?= $(UV_RUN_ENV) $(GUARDED_UV) run $(UV_RUN_FLAGS) maturin
# Extra flags for the dependency sync performed by the `build` target. The
# benchmark uses this to omit lint-only tooling from its paid runner.
UV_SYNC_FLAGS ?=
# Extra flags for the `uv run` commands in the `develop` target. The benchmark
# uses `--no-sync` after preparing its narrower development environment.
UV_RUN_FLAGS ?=
# The Windows arm of the extension's `cfg` branches. `make lint` only ever sees
# the host's arm, and the Windows wheel build compiles without `-D warnings`,
# so warn-level regressions behind `#[cfg(windows)]` — dead code left by a
# `#[cfg(unix)]` gate, most of all — would reach main unremarked.
WINDOWS_TARGET ?= x86_64-pc-windows-msvc
# PyO3 cannot probe an interpreter for the target platform, so the ABI version
# must be stated. Keep it in step with the `python-version` the Windows job in
# .github/workflows/build-wheels.yml builds against.
WINDOWS_PYTHON_VERSION ?= 3.13
PYTEST_RUSTFLAGS ?= -C codegen-units=1
# Keep pytest serial by default: a session that finds no built extension
# compiles it, and parallel workers would contend on one Cargo lock to do so.
# CI runs `make develop` once first and then passes `PYTEST_WORKERS=auto`, and
# a contributor can do the same after building the extension.
PYTEST_WORKERS ?= 0
# Three batches run under xdist: the in-package unit tests, the
# `tests/test_ci_*` workflow contracts and the pytest-bdd behaviour modules.
# They spend most of their time waiting on timeouts and child processes rather
# than on the CPU, so four workers beat two even on two vCPUs. `loadfile` keeps
# each module's fixtures on one worker. Set `PYTEST_PURE_WORKERS=0` to run them
# serially.
#
# The three unit modules that build when the Rust toolchain is present are
# excepted, because `loadfile` keeps a module's tests together but does not keep
# a module to itself. Two of them can therefore compile at once, and both stage
# their cdylib at `rust/target/maturin/`, so each can delete the file the other
# is about to audit. Issue #799 measured it: six of six serial runs passed, and
# three of six four-worker runs failed with `failed to open file
# .../rust/target/maturin/lib_rust_backend_native.so`, naming
# `test_maturin_build.py` twice and `test_rust_pump_debug_abort.py` once. They
# run as one serial session of their own, which is the fresh build ADR-0030's
# decision driver requires.
PYTEST_PURE_WORKERS ?= 4
PYTEST_PURE_DIST ?= loadfile
PYTEST_BUILDING_UNIT_TARGETS ?= cuprum/unittests/test_cargo_build_warnings_contract.py \
  cuprum/unittests/test_maturin_build.py \
  cuprum/unittests/test_rust_pump_debug_abort.py
# The worker count is pinned, not inherited from `PYTEST_WORKERS`: CI passes
# `auto`, which would fan them out again, and `0` is the whole point.
PYTEST_BUILDING_UNIT_WORKERS ?= 0
# The `cuprum/unittests/test_*.py` glob collects these modules too, so every
# other session drops them by name; otherwise the xdist session would run them
# beside each other again. `--deselect` is the argument the recipe passes and
# the `-` prefix is the same claim in a layout.
PYTEST_BUILDING_UNIT_DESELECT = \
  $(foreach target,$(PYTEST_BUILDING_UNIT_TARGETS),--deselect $(target))
# The parser half of the workflow integration harness. Deliberately separate
# from ACT_SCENARIO_TARGETS: this half is pure string handling over recorded
# `act` output, so it runs in the default suite on every machine. Only the
# scenarios need a container runtime and a few minutes.
ACT_PARSER_TARGETS ?= tests/integration/test_act_stream_parsing.py
# The scenario half, run by `test-act` rather than by `test-python`.
ACT_SCENARIO_TARGETS ?= tests/integration/test_workflow_integration.py \
  tests/integration/test_extension_typecheck_integration.py
PYTEST_TARGETS ?= cuprum/unittests/test_*.py \
  $(PYTEST_BUILDING_UNIT_TARGETS) \
  tests/test_ci_*.py \
  tests/test_distribution_artefacts.py \
  tests/test_distribution_build.py \
  tests/test_import_time_benchmark.py \
  tests/test_import_time_child_process.py \
  tests/test_import_time_cli.py \
  tests/test_macos_lifecycle_manifest.py \
  tests/test_native_sdist.py \
  tests/test_native_pipeline_hand_off_support.py \
  tests/test_native_pipeline_liveness.py \
  tests/test_native_pipeline_liveness_runner.py \
  tests/test_native_pipeline_stall_diagnostic.py \
  tests/test_native_pipeline_stall_properties.py \
  tests/test_native_pipeline_stdout_capture.py \
  tests/test_process_state_degradations.py \
  tests/test_process_state_helper.py \
  tests/test_py_typed_marker.py \
  tests/test_required_outcomes_guard.py \
  tests/test_rust_pump_writer_handoff_terminal_paths.py \
  tests/test_running_command_children_contract.py \
  scripts/tests/test_bench_timeout_completion.py \
  scripts/tests/test_boundary_*.py \
  scripts/tests/test_cargo_diagnostics.py \
  scripts/tests/test_cargo_preparation.py \
  scripts/tests/test_cargo_state.py \
  scripts/tests/test_cargo_seeding.py \
  scripts/tests/test_cargo_snapshot_key.py \
  scripts/tests/test_cargo_snapshot_root.py \
  scripts/tests/test_cargo_workspace_state.py \
  scripts/tests/test_check_fmt_import_order_contract.py \
  scripts/tests/test_check_kani_inventory.py \
  scripts/tests/test_check_kani_inventory_validation.py \
  scripts/tests/test_install_pypy312.py \
  scripts/tests/test_prepare_cargo_state.py \
  scripts/tests/test_pytest_*.py \
  scripts/tests/test_rust_lint_baseline_contract.py \
  scripts/tests/test_sync_tool_pins.py \
  tests/behaviour/test_[a-h]*.py \
  tests/behaviour/test_[i-r]*.py \
  tests/behaviour/test_[s-z]*.py \
  $(ACT_PARSER_TARGETS)
# Packaging consumers share session-scoped builds, so run them in one pytest process.
PYTEST_GROUPED_TARGETS ?= tests/test_native_sdist.py tests/test_py_typed_marker.py \
  cuprum/unittests/test_doctest_warning_contract.py
# Modules the individual loop leaves out. The grouped list is a set of
# build-sharing modules; the building unit list is the modules that must not
# build beside one another (issue #799). Both keep their own session.
PYTEST_INDIVIDUAL_TARGETS = $(filter-out $(PYTEST_GROUPED_TARGETS) \
  $(PYTEST_BUILDING_UNIT_TARGETS),$(PYTEST_TARGETS))
PYTEST_SELECTED_TARGETS = $(sort $(foreach target,$(PYTEST_TARGETS),$(wildcard $(target))))
PYTEST_GROUPED_DESELECT = $(foreach target,$(PYTEST_GROUPED_TARGETS),--deselect $(target))
# Modules a caller keeps out of a session, as `--deselect` arguments. The matrix
# legs build the extension first and use this to leave out `test_pipeline.py`,
# which aborts the interpreter with the extension installed (issue #124); the
# coverage job runs it without the extension.
PYTEST_EXTRA_DESELECT ?=
# The modules gated on the compiled extension. Deliberately not the whole
# suite: with the extension installed, test_pipeline.py trips the descriptor
# close race in issue #124 and aborts the interpreter. One definition here,
# consumed by both the extension-tests CI job and the documented local command.
# A module listed here runs on the Windows runner too, so anything POSIX-only
# must carry its own platform skip rather than relying on the job's platform:
# `test_pipeline_post_exit_deadline.py` is one such module.
EXTENSION_TEST_TARGETS ?= cuprum/unittests/test_live_byte_streams.py \
  cuprum/unittests/test_live_byte_stream_api.py \
  cuprum/unittests/test_live_byte_stream_cancellation.py \
  cuprum/unittests/test_live_byte_stream_capture.py \
  cuprum/unittests/test_live_byte_stream_platform.py \
  cuprum/unittests/test_rust_streams.py \
  cuprum/unittests/test_rust_consume_stream.py \
  cuprum/unittests/test_rust_streams_boundary_property.py \
  cuprum/unittests/test_rust_streams_roundtrip_property.py \
  cuprum/unittests/test_rust_extension.py \
  cuprum/unittests/test_rust_splice.py \
  cuprum/unittests/test_rust_errno.py \
  cuprum/unittests/test_rust_errno_windows.py \
  cuprum/unittests/test_rust_stream_native_order.py \
  cuprum/unittests/test_loom_model_conformance.py \
  cuprum/unittests/test_backend.py \
  cuprum/unittests/test_extension_requirement_guard.py \
  cuprum/unittests/test_pipeline_post_exit_deadline.py \
  tests/helpers/test_consume_boundary_oracle.py \
  tests/helpers/test_consume_boundary_pipe.py \
  tests/behaviour/test_rust_streams_behaviour.py \
  tests/behaviour/test_rust_streams_errors_behaviour.py \
  tests/behaviour/test_streams_rs_adapter_contract_behaviour.py \
  tests/behaviour/test_rust_extension_behaviour.py \
  tests/behaviour/test_stream_backend_pipeline.py \
  cuprum/unittests/test_native_pump_early_close_release_extension.py
shell_quote = '$(subst ','"'"',$(1))'
# Standard `make` idioms for emitting a literal space, needed to join and split
# selector lists into the layout's `|`- and `+`-separated form.
empty :=
space := $(empty) $(empty)
UV_ENV = UV_CACHE_DIR=.uv-cache UV_TOOL_DIR=.uv-tools
UV ?= uv
# Every uv command runs through the worktree environment guard. The guard is a
# standard-library launcher (see scripts/environment_lock.py) that takes one
# exclusive lock per worktree before it starts the command, so concurrent Make
# gates cannot replace .venv while another gate is using it. The lock is
# reentrant for descendants, which is what lets a nested Make invocation driven
# by a test run without deadlocking.
# Resolve the host interpreter at parse time, excluding any activated project
# environment. A guard interpreter inside .venv would be a running executable
# when clean removes the directory, which Windows cannot do. A recipe may also
# run with a restricted PATH (the nextest fallback contract does), so the
# resolution must not depend on that recipe's PATH.
# Git Bash on Windows may spell the activated environment as a POSIX path
# (/d/.../.venv/Scripts) while CURDIR is a drive path. Exclude both spellings.
UV_GUARD_WIN_CURDIR := $(shell command -v cygpath >/dev/null 2>&1 && cygpath -u "$(CURDIR)" 2>/dev/null)
UV_GUARD_EXCLUDES = -e "$(CURDIR)/.venv" $(if $(UV_GUARD_WIN_CURDIR),-e "$(UV_GUARD_WIN_CURDIR)/.venv")
UV_GUARD_PATH = $$(printf '%s' "$$PATH" | tr ':' '\n' | grep -v -F $(UV_GUARD_EXCLUDES) | paste -sd:)
ifeq ($(OS),Windows_NT)
UV_GUARD_PYTHON ?= $(shell PATH="$(UV_GUARD_PATH)" command -v python 2>/dev/null || PATH="$(UV_GUARD_PATH)" command -v python3 2>/dev/null || printf '%s' python)
else
UV_GUARD_PYTHON ?= $(shell PATH="$(UV_GUARD_PATH)" command -v python3 2>/dev/null || PATH="$(UV_GUARD_PATH)" command -v python 2>/dev/null || printf '%s' python3)
endif
UV_GUARD_SCRIPT ?= $(CURDIR)/scripts/environment_lock.py
UV_GUARD_TIMEOUT ?= 3600
UV_GUARD = $(call shell_quote,$(UV_GUARD_PYTHON)) $(call shell_quote,$(UV_GUARD_SCRIPT)) \
	--worktree $(call shell_quote,$(CURDIR)) --timeout $(UV_GUARD_TIMEOUT) --
GUARDED_UV = $(UV_GUARD) $(UV)
# Grouped recipes run a guarded shell script that invokes uv itself. The
# launcher still validates the inherited environment and working directory,
# but cannot scan the script text as uv argv.
UV_GROUP_GUARD = $(call shell_quote,$(UV_GUARD_PYTHON)) $(call shell_quote,$(UV_GUARD_SCRIPT)) \
	--worktree $(call shell_quote,$(CURDIR)) --timeout $(UV_GUARD_TIMEOUT) --grouped --

# The CV-005 CodeScene contracts live in shared-actions and run from a full
# commit, so a fix is a pin bump. `.github/cv005.toml` holds this repository's
# only parameters.
CV005_CONTRACTS_REF ?= 3754876bc4e94dc65c83af3def37828934f8f65e
CV005_CONTRACTS = $(UV_ENV) $(GUARDED_UV) tool run --python 3.13 \
	--from 'git+https://github.com/leynos/shared-actions@$(CV005_CONTRACTS_REF)\#subdirectory=packages/cv005-contracts' \
	cv005-contracts

ifeq ($(OS),Windows_NT)
LOCAL_TOOL_ENV =
else
LOCAL_TOOL_PATH = $(HOME)/.local/bin:$(HOME)/.bun/bin:$(PATH)
LOCAL_TOOL_ENV = PATH="$(LOCAL_TOOL_PATH)"
endif
# Windows prepends no private tool directories, so its tool path is plain PATH.
LOCAL_TOOL_PATH ?= $(PATH)
UV_RUN_ENV = $(LOCAL_TOOL_ENV) $(UV_ENV)
RUFF_ENV = RAYON_NUM_THREADS=1
# Resolve Ruff's release from the canonical `ruff==` pin in pyproject.toml at
# the moment a Ruff recipe expands. The `?=` default is lazy: it runs the host
# interpreter already selected for the environment guard through the standard
# library reader, never uv and never an environment sync. A command-line
# RUFF_VERSION override bypasses the lookup, and a target that does not expand
# $(RUFF) never performs it. If the manifest declaration cannot be read, Make
# fails with the reader's diagnostic before invoking Ruff.
RUFF_VERSION ?= $(shell $(call shell_quote,$(UV_GUARD_PYTHON)) \
  $(call shell_quote,$(CURDIR)/scripts/read_tool_pin.py) \
  --root $(call shell_quote,$(CURDIR)) ruff)
RUFF_PIN = $(if $(strip $(RUFF_VERSION)),$(strip $(RUFF_VERSION)),\
  $(error Cannot read the ruff version from pyproject.toml; fix the dev-group pin or set RUFF_VERSION explicitly))
RUFF = $(RUFF_ENV) $(UV_RUN_ENV) $(GUARDED_UV) tool run --from $(call shell_quote,ruff==$(RUFF_PIN)) ruff
# Pin ty so `make` and CI invoke the same typechecker release. ty is pre-1.0
# and diagnostics shift between releases, so an unpinned install breaks the
# typecheck gate without any code change. Bump deliberately and fix new
# diagnostics in the same commit. Kept in sync with the `ty==` dev dependency
# in pyproject.toml and the TY_VERSION env in .github/workflows/ci.yml by the
# same contract test as the Ruff pin.
TY_VERSION ?= 0.0.74
TY = $(UV_RUN_ENV) $(GUARDED_UV) tool run --from $(call shell_quote,ty==$(TY_VERSION)) ty
PYTEST = $(UV_RUN_ENV) $(GUARDED_UV) run pytest
# Pin the colour environment for every pytest session `make test` runs. CPython
# 3.14 and later colour `argparse` help whenever the environment asks for it, so
# a test that compares captured help text with plain prose fails on the escape
# sequences, and `make test` stops at the first failing pytest session, hiding
# the rest of the suite. `NO_COLOR=1` covers tools that read the convention,
# including an interpreter started with `-E`, which ignores `PYTHON_COLORS`;
# `PYTHON_COLORS=0` is CPython's narrowest control and outranks both. `PY_COLORS`
# is unset rather than zeroed because pytest gives it the highest precedence.
# The prefix sits outside `$(PYTEST)` so a command-line `PYTEST` override keeps
# the policy. Each recipe writes the separating `;` itself, leaving the variable
# without a trailing one, so the prologue is its own shell command: the recipe
# readers in tests/helpers then still see `$(PYTEST)` as the program the suite
# invokes rather than a control prefix glued to it. Pass `PYTEST_COLOUR_ENV=` on
# the command line to opt out. See "Colour environment for the test gate" in
# docs/developers-guide.md.
PYTEST_COLOUR_ENV = unset FORCE_COLOR CLICOLOR_FORCE PY_COLORS; export NO_COLOR=1 PYTHON_COLORS=0
# The recipes read this name rather than the policy directly. An empty override
# (`PYTEST_COLOUR_ENV=`) is the documented opt-out, and the `;` each recipe
# writes would otherwise start a command list: `:` is the shell's no-op, so the
# opt-out runs the gate instead of stopping it with a syntax error. Keeping the
# name also means the recipe text still shows one command before the loop.
PYTEST_COLOUR_COMMAND = $(if $(strip $(PYTEST_COLOUR_ENV)),$(PYTEST_COLOUR_ENV),:)
# Interrogate the whole Python estate, not only the production package: tests,
# benchmarks, scripts, and the root conftest document their definitions too.
# The [tool.interrogate] section in pyproject.toml excludes overload signatures,
# whose shared implementation carries the required docstring.
INTERROGATE_TARGETS ?= benchmarks conftest.py cuprum scripts tests
INTERROGATE = $(UV_RUN_ENV) $(GUARDED_UV) run interrogate --fail-under 100 $(INTERROGATE_TARGETS)
# PyPy 8.0.0's Python 3.12 build is beta quality. uv's catalogue does not yet
# expose it, so obtain the official Linux x86_64 binary and verify its checksum
# before using its explicit executable path. The lint pass itself validates the
# interpreter identity, so a caller override cannot silently select PyPy 3.11.
PYPY312_VERSION ?= 8.0.0
PYPY312_PYTHON_VERSION ?= 3.12
PYPY312_ARCHIVE ?= pypy3.12-v8.0.0-linux64.tar.gz
PYPY312_URL ?= https://downloads.python.org/pypy/$(PYPY312_ARCHIVE)
PYPY312_SHA256 ?= a1b4851459c2b3dffccab71cb08989534fab0839deddd34f0e6bf18add256fd7
PYPY312_ROOT ?= .pypy/pypy3.12-v8.0.0-linux64
PYPY312_ARCHIVE_PATH ?= .pypy/$(PYPY312_ARCHIVE)
PYPY312_PYTHON ?= $(abspath $(PYPY312_ROOT)/bin/pypy3.12)
PYLINT_PYTHON ?= $(PYPY312_PYTHON)
# Include non-package test directories directly: Pylint's recursive walk only
# descends from a package directory, so the broad roots alone skip them.
PYLINT_TARGETS ?= benchmarks conftest.py cuprum cuprum/unittests scripts \
  scripts/tests tests tests/behaviour tests/features
# The 400-line module limit remains enforced for production and benchmark
# sources. The in-package test suite has 28 pre-existing larger modules, so
# analyse it in a separate invocation with only that one test-only exception.
PYLINT_TEST_TARGETS ?= cuprum/unittests scripts/tests tests/behaviour tests/features
PYLINT_STRICT_TARGETS = $(filter-out $(PYLINT_TEST_TARGETS),$(PYLINT_TARGETS))
# DF12 retains the established package-root discovery scope. The classic pass
# owns complete source coverage, including the non-package test roots above;
# the DF12 plugin remains a focused, separately versioned policy pass.
DF12_PYLINT_TARGETS ?= benchmarks conftest.py cuprum scripts tests
# Pin pylint: a new release would otherwise change lint behaviour without any
# repository change (same skew class as ruff above). Pylint 4.0.9 runs on PyPy
# without the former pylint-pypy-shim patch.
PYLINT_VERSION ?= 4.0.9
# Pylint 4.0.9 declares Astroid <=4.1.dev0. Astroid 4.3.1 is therefore a
# future upgrade once Pylint publishes a compatible release; pin the newest
# supported stack deliberately rather than forcing incompatible metadata.
ASTROID_VERSION ?= 4.0.4
PYLINT_CACHE ?= .cache/pylint/pypy312
DF12_PYLINT_CACHE ?= .cache/pylint/cpython314
PYLINT_ENV = PYLINTHOME=$(PYLINT_CACHE)
DF12_PYLINT_ENV = PYLINTHOME=$(DF12_PYLINT_CACHE)
PYLINT = $(PYLINT_ENV) $(UV_RUN_ENV) $(GUARDED_UV) tool run --python $(PYLINT_PYTHON) \
  --from 'pylint==$(PYLINT_VERSION)' --with 'astroid==$(ASTROID_VERSION)' \
  python -m pylint --jobs=0
TYPOS_CONFIG_BUILDER_VERSION ?= v0.1.3
TYPOS_CONFIG_BUILDER = $(UV_RUN_ENV) $(GUARDED_UV) tool run --python 3.14 --from \
  "git+https://github.com/leynos/typos-config-builder.git@$(TYPOS_CONFIG_BUILDER_VERSION)" \
  typos-config-builder
# Pin the commit that fixes duplicated messages under `--jobs` (no release tag
# carries it yet). Keep in step with the
# df12-python-lints dev dependency in pyproject.toml.
DF12_PYTHON_LINTS_REF ?= 390ab091270cc3f70ac013deee8ed16f5180d802
DF12_PYTHON_LINTS = git+https://github.com/leynos/df12-python-lints.git@$(DF12_PYTHON_LINTS_REF)
DF12_PYTHON ?= 3.14
DF12_PYLINT_MESSAGES = R9101,C9102,R9103,R9104,C9105,C9106,C9107,R9108,R9109,R9110,R9111,C9112,R9112
DF12_PYLINT = $(DF12_PYLINT_ENV) $(UV_RUN_ENV) $(GUARDED_UV) tool run \
  --python $(DF12_PYTHON) --from 'pylint==$(PYLINT_VERSION)' \
  --with 'astroid==$(ASTROID_VERSION)' --with '$(DF12_PYTHON_LINTS)' \
  python -m pylint --jobs=0 \
  --disable=all --load-plugins=df12_python_lints \
  --enable=syntax-error,$(DF12_PYLINT_MESSAGES)
# Snapshot leak scanning is a CPython 3.14 tool pass. Keep it out of the
# project virtual environment so linting never changes the application venv.
AMBRLEAKS = $(UV_RUN_ENV) $(GUARDED_UV) run --isolated --python $(DF12_PYTHON) ambrleaks
# The gates are the installed df12-skylos and df12-duplication commands. The
# package pin is separate from the DF12 Pylint tag above, so adopting the gates
# does not move the Pylint plugin. The `skylos` extra carries the one Skylos
# pin; Skylos parses source with its own runtime AST, so its tool environment
# runs Python 3.14. `[tool.nose] version` is the only detector pin.
DF12_GATES_SHA = 53468d808fb322146f084bc282a83d934c62ebc5
DF12_GATES = git+https://github.com/leynos/df12-python-lints.git@$(DF12_GATES_SHA)
SKYLOS = $(UV_RUN_ENV) $(GUARDED_UV) tool run --python 3.14 --from \
  'df12-python-lints[skylos] @ $(DF12_GATES)' df12-skylos
DUPLICATION = $(UV_RUN_ENV) $(GUARDED_UV) tool run --from \
  'df12-python-lints[duplication] @ $(DF12_GATES)' df12-duplication
# `git ls-files` covers tracked files and nonignored untracked files without
# traversing ignored paths. The shell filter keeps only regular non-symlink
# files, and prefixes a leading dash so the linter cannot parse it as an option.
MDLINT_FILES_FIND = bash -o pipefail -c 'git ls-files -z --cached --others --exclude-standard -- "$$@" | while IFS= read -r -d "" markdown_file; do if [ -f "$$markdown_file" ] && [ ! -L "$$markdown_file" ]; then case "$$markdown_file" in -*) printf "./%s\0" "$$markdown_file" ;; *) printf "%s\0" "$$markdown_file" ;; esac; fi; done' -- $(MARKDOWN_GLOBS)
MDLINT_FIX_COMMAND = unset FORCE_COLOR; $(LOCAL_TOOL_ENV) xargs -0 -r $(MDLINT) --fix < "$$markdown_files"
MDLINT_CHECK_COMMAND = unset FORCE_COLOR; $(LOCAL_TOOL_ENV) xargs -0 -r $(MDLINT) < "$$markdown_files"
.PHONY: help all clean build build-release lint python-lint pylint-classic \
        pylint-integration pypy312 verify-classic-pylint verify-df12-pylint \
        rust-lint lint-clippy lint-whitaker \
        github-actions-lint \
        lint-windows fmt check-fmt check-tool-pins sync-tool-pins \
        markdownlint spelling nixie test test-selection test-python test-rust loom test-act typecheck \
        test-extension test-markdown-format develop makeutil skylos skylos-allow \
        duplication duplication-allow \
        test-dev-fast-contract dev-fast-check dev-build dev-test msrv-check \
        modern-stable-toolchain-check modern-stable-cargo-check modern-stable-clippy \
        modern-stable-test modern-stable-doc modern-stable-doctest modern-stable-check \
        modern-stable-develop modern-stable-extension modern-stable \
        modern-stable-warning-controls test-modern-stable-contract \
        benchmark-micro benchmark-e2e benchmark-import delivery-bench \
        test-boundary-parity $(TOOLS) $(VENV_TOOLS) test-workflow-contracts
# Serialize the lint hierarchy. Each aggregate target lists its leaves as plain
# prerequisites, so a caller's `-f` override file is honoured directly by the
# one Make process that reads it, with no forwarding to get wrong.
#
# `.WAIT` would express the ordering in the prerequisite list itself, but it is
# GNU Make 4.4-only. `.NOTPARALLEL` is not: the prereq-less form dates from Make
# 3.79, and `.NOTPARALLEL` with prerequisites from 4.4. Naming the aggregates
# here therefore works on both, and degrades safely in the direction that
# matters: Make 4.3 ignores the prerequisites and serializes the whole run,
# while Make 4.4 serializes exactly the named aggregates. Both were verified
# against real 4.3 and 4.4 binaries, so the hosted runners' Make needs no pin.
#
# Leaves are deliberately not named here. Naming `lint` alone would leave
# `rust-lint`'s own prerequisites free to interleave under `-j`; naming both
# lint aggregates and `test` also keeps each aggregate's ordered prerequisites
# together without serializing unrelated work on Make 4.4.
.NOTPARALLEL: lint rust-lint test

.DEFAULT_GOAL := all

test-workflow-contracts: ## Check the CV-005 CodeScene workflow contracts
	$(CV005_CONTRACTS) check --repository .

all: build check-fmt lint typecheck test test-workflow-contracts

.venv: pyproject.toml
	$(UV_RUN_ENV) $(GUARDED_UV) venv --clear

BUILD_SCRIPT = set -eu; if [ ! -d .venv ] || [ pyproject.toml -nt .venv ]; then $(GUARDED_UV) venv --clear; fi; $(GUARDED_UV) sync --group dev $(UV_SYNC_FLAGS)

build: uv ## Build virtual-env and install deps
	$(UV_RUN_ENV) $(UV_GROUP_GUARD) sh -c $(call shell_quote,$(BUILD_SCRIPT))

# Why this exists and why `ensurepip` comes first: see "Building the
# extension for tests" in docs/developers-guide.md.
DEVELOP_SCRIPT = set -eu; $(UV_RUN_ENV) $(GUARDED_UV) run $(UV_RUN_FLAGS) python -m ensurepip --upgrade; $(DEVELOP_DEV_FAST_ENV) $(MATURIN) develop $(MATURIN_DEVELOP_FLAGS) --manifest-path $(RUST_DIR)/cuprum-rust/Cargo.toml

develop: build $(DEVELOP_DEV_FAST_PREREQUISITE) ## Build the native extension into the dev virtual-env
	$(UV_RUN_ENV) $(UV_GROUP_GUARD) sh -c $(call shell_quote,$(DEVELOP_SCRIPT))

build-release: ## Build artefacts (sdist & wheel)
	$(UV_GUARD) python -m build --sdist --wheel

# `clean` also removes the boundary harnesses' per-run evidence. Each
# `boundary-contract` and `boundary-faults` invocation keeps a copied workspace
# under `.cache` for diagnostics, so repeated local runs accumulate them. The
# harnesses deliberately do not prune during a run: a concurrent invocation may
# be active, and the workflow archives the whole runs directory after its step
# completes.
clean: ## Remove build artefacts
	$(UV_GUARD) rm -rf build dist *.egg-info \
	  .mypy_cache .pytest_cache .coverage coverage.* \
	  lcov.info htmlcov .venv \
	  .cache/boundary-contract/runs .cache/boundary-faults/runs
	find . -type d -name '__pycache__' -print0 | xargs -0 -r rm -rf
	rm -f .typos-oxendict-base.json .typos-oxendict-base.toml
	cd $(RUST_DIR) && $(CARGO) clean

define ensure_tool
	@$(LOCAL_TOOL_ENV) command -v $(1) >/dev/null 2>&1 || { \
	  printf "Error: '%s' is required, but not installed\n" "$(1)" >&2; \
	  exit 1; \
	}
endef

define ensure_tool_venv
	@$(LOCAL_TOOL_ENV) $(UV_ENV) $(GUARDED_UV) run which $(1) >/dev/null; \
	status=$$?; \
	if [ "$$status" -eq 0 ]; then exit 0; fi; \
	if [ "$$status" -eq 75 ] || [ "$$status" -eq 78 ]; then exit "$$status"; fi; \
	printf "Error: '%s' is required in the virtualenv, but is not installed\n" "$(1)" >&2; \
	exit 1
endef

define run_markdownlint_files
	@markdown_files="$$(mktemp)" || exit $$?; \
	trap 'rm -f "$$markdown_files"' 0; \
	if ! $(MDLINT_FILES_FIND) > "$$markdown_files"; then \
		exit 1; \
	fi; \
	if [ -s "$$markdown_files" ]; then \
		$(1); \
	fi
endef

ifneq ($(strip $(TOOLS)),)
$(TOOLS): ## Verify required CLI tools
	$(call ensure_tool,$@)
endif


ifneq ($(strip $(VENV_TOOLS)),)
.PHONY: $(VENV_TOOLS)
$(VENV_TOOLS): ## Verify required CLI tools in venv
	$(call ensure_tool_venv,$@)
endif

fmt: ruff ## Format sources
	$(RUFF) format
	$(RUFF) check --select I --fix
	cd $(RUST_DIR) && $(RUSTFMT_CARGO) fmt --all
	$(LOCAL_TOOL_ENV) $(MDTABLEFIX) --in-place $(MDTABLEFIX_SELECT) $(MDTABLEFIX_EXTENSIONS) $(MDTABLEFIX_RULES)
	$(call run_markdownlint_files,$(MDLINT_FIX_COMMAND))

check-fmt: ruff ## Verify formatting
	$(RUFF) format --check
	$(RUFF) check --select I
	cd $(RUST_DIR) && $(RUSTFMT_CARGO) fmt --all -- --check
	$(LOCAL_TOOL_ENV) $(MDTABLEFIX) --check $(MDTABLEFIX_SELECT) $(MDTABLEFIX_EXTENSIONS) $(MDTABLEFIX_RULES)

# The pyproject dev group is the single authoritative pin declaration. These
# targets derive the Make, workflow and composite-action literals from it so a
# dependency update cannot leave one behind. uv.lock stays uv-owned: `check`
# reports the `uv lock` it needs rather than rewriting the lockfile.
check-tool-pins: ## Verify derived tool pins match pyproject.toml
	$(UV_ENV) $(GUARDED_UV) run --no-project --python 3.13 --with cyclopts \
		python -m scripts.sync_tool_pins check

sync-tool-pins: ## Rewrite derived tool pin literals from pyproject.toml
	$(UV_ENV) $(GUARDED_UV) run --no-project --python 3.13 --with cyclopts \
		python -m scripts.sync_tool_pins sync

test-markdown-format: ## Validate the Markdown formatting Makefile contract
	@PYTHONPATH=scripts $(UV_RUN_ENV) $(GUARDED_UV) run --no-project --python 3.13 \
		--with pytest==9.0.2 --with hypothesis==6.151.9 --with syrupy==6.0.0 \
		python -m pytest scripts/tests/test_markdown_format_makefile.py -c /dev/null \
		--rootdir=. -p no:cacheprovider

lint: python-lint rust-lint github-actions-lint ## Run Python, Rust, and GitHub Actions linters

$(PYPY312_PYTHON):
	PYPY312_URL="$(PYPY312_URL)" PYPY312_SHA256="$(PYPY312_SHA256)" \
		PYPY312_ARCHIVE_PATH="$(PYPY312_ARCHIVE_PATH)" PYPY312_ROOT="$(PYPY312_ROOT)" \
		PYPY312_PYTHON="$(PYPY312_PYTHON)" $(UV_RUN_ENV) \
		$(GUARDED_UV) run --no-project --python 3.13 -m scripts.install_pypy312

pypy312: $(PYPY312_PYTHON) ## Install the checksum-verified PyPy 8.0.0 Python 3.12 linter

verify-classic-pylint: ## Verify the exact PyPy and Pylint environment before linting
	@if test "$(PYLINT_PYTHON)" = "$(PYPY312_PYTHON)"; then $(MAKE) --no-print-directory pypy312; fi
	$(PYLINT_ENV) $(UV_RUN_ENV) $(GUARDED_UV) tool run --python $(PYLINT_PYTHON) \
		--from 'pylint==$(PYLINT_VERSION)' --with 'astroid==$(ASTROID_VERSION)' \
		python -c 'import astroid, pylint, sys; expected = ("pypy", (3, 12), (8, 0, 0)); actual = (sys.implementation.name, sys.version_info[:2], sys.pypy_version_info[:3]); assert actual == expected, f"classic pylint requires {expected}, got {actual}"; print(f"classic pylint: {sys.version}; pylint {pylint.__version__}; astroid {astroid.__version__}")'

verify-df12-pylint: ## Verify the CPython 3.14 DF12 environment before linting
	$(DF12_PYLINT_ENV) $(UV_RUN_ENV) $(GUARDED_UV) tool run --python $(DF12_PYTHON) \
		--from 'pylint==$(PYLINT_VERSION)' --with 'astroid==$(ASTROID_VERSION)' \
		--with '$(DF12_PYTHON_LINTS)' python -c 'import astroid, pylint, sys; expected = ("cpython", (3, 14)); actual = (sys.implementation.name, sys.version_info[:2]); assert actual == expected, f"DF12 pylint requires {expected}, got {actual}"; print(f"DF12 pylint: {sys.version}; pylint {pylint.__version__}; astroid {astroid.__version__}")'

pylint-integration: verify-classic-pylint verify-df12-pylint ## Exercise both isolated Pylint environments
	PYLINT_PYTHON="$(PYLINT_PYTHON)" PYLINT_VERSION="$(PYLINT_VERSION)" ASTROID_VERSION="$(ASTROID_VERSION)" \
		DF12_PYTHON="$(DF12_PYTHON)" DF12_PYTHON_LINTS="$(DF12_PYTHON_LINTS)" $(PYTEST) cuprum/unittests/test_pylint_runtime_contract.py

pylint-classic: verify-classic-pylint ## Run the baseline Pylint pass under PyPy 8.0.0 / Python 3.12
	$(PYLINT) $(PYLINT_STRICT_TARGETS)
	$(PYLINT) --disable=too-many-lines $(PYLINT_TEST_TARGETS)

python-lint: ruff uv pylint-integration pylint-classic verify-df12-pylint skylos duplication ## Run Ruff, interrogate, pylint, df12-python-lints, ambrleaks, and the dead-code and duplication gates
	$(RUFF) check && $(INTERROGATE)
	$(DF12_PYLINT) $(DF12_PYLINT_TARGETS)
	$(AMBRLEAKS) cuprum/unittests scripts/tests tests

rust-lint: lint-clippy lint-whitaker spelling ## Run Rust documentation, Clippy, Whitaker, and spelling checks

lint-clippy: $(RUST_DEBUG_PREREQUISITE) ## Run Rust documentation and Clippy
	cd $(RUST_DIR) && RUSTDOCFLAGS="$(RUSTDOC_FLAGS)" $(RUST_DEBUG_CARGO) doc --no-deps && $(RUST_DEBUG_CARGO) clippy $(CLIPPY_FLAGS)

lint-whitaker: ## Run Whitaker for every Rust workspace package
	cd $(RUST_DIR) && $(LOCAL_TOOL_ENV) RUSTFLAGS="$(WHITAKER_RUSTFLAGS)" $(WHITAKER) --all -- $(WHITAKER_CARGO_FLAGS)

# Accept FIRST/MEMBERS/REASON only from the make command line: an ambient
# environment variable must not be able to write an exception into
# pyproject.toml, and `NAME` in particular is already taken by WSL, which
# injects the hostname there. `$(value ...)` preserves the literal text so
# shells, quotes and `$$` survive into the gate's argv uninterpreted.
cli_value = $(if $(filter command line,$(origin $(1))),$(value $(1)))

skylos: ## Detect dead production code
	$(SKYLOS) check --repository .

duplication: ## Run the blocking code-duplication gate
	$(DUPLICATION) install
	$(DUPLICATION) check

# `MEMBERS` carries every location past the first as one whitespace-separated
# value, each forwarded as its own `--second`. GNU Make overwrites a repeated
# command-line variable with its last occurrence, which is why the interface
# has no repeated `SECOND`: `SECOND=a SECOND=b` would keep only `b` and record
# a three-member family as covering two. A single list-valued variable keeps
# every member addressable. `$(value ...)` yields the list unexpanded, so
# `$(foreach)` sees the literal entries rather than a shell-quoted single
# string.
duplication-allow: export DUPLICATION_FIRST = $(call cli_value,FIRST)
duplication-allow: export DUPLICATION_MEMBERS = $(call cli_value,MEMBERS)
duplication-allow: export DUPLICATION_REASON = $(call cli_value,REASON)
duplication-allow: ## Record one reasoned duplication exception
	@case "$${DUPLICATION_FIRST}" in *[![:space:]]*) ;; *) printf "Error: FIRST is required (a 'path[::name]' key)\\n" >&2; exit 2;; esac
	@case "$${DUPLICATION_REASON}" in *[![:space:]]*) ;; *) printf "Error: REASON is required for a duplication exception\\n" >&2; exit 2;; esac
	$(DUPLICATION) install
	$(DUPLICATION) allow --first "$${DUPLICATION_FIRST}" \
	  $(foreach member,$(call cli_value,MEMBERS),--second $(call shell_quote,$(member))) \
	  --reason "$${DUPLICATION_REASON}"

skylos-allow: export SKYLOS_SYMBOL = $(value SYMBOL)
skylos-allow: export SKYLOS_REASON = $(value REASON)
skylos-allow: ## Document one named Skylos exception (SYMBOL=name REASON=text)
	$(SKYLOS) allow --repository . --symbol="$${SKYLOS_SYMBOL}" --reason="$${SKYLOS_REASON}"

# yamllint reads `.yamllint.yml`, which extends `.yamllint-estate.yml`, and
# resolves that path against the current directory, so run it from the root.
# actionlint reads `.github/actionlint.yaml` and runs ShellCheck over each
# `run:` script when it is on PATH.
github-actions-lint: SHELL := bash
github-actions-lint: .SHELLFLAGS := -eo pipefail -c
github-actions-lint: $(YAMLLINT) $(ACTIONLINT) ## Lint every tracked YAML file strictly and the GitHub Actions workflows
	git ls-files -z '*.yml' '*.yaml' | xargs -0 -r $(YAMLLINT) --strict --
	$(ACTIONLINT)

lint-windows: ## Lint the Rust extension's Windows cfg branches (cross-target)
	@if ! rustup target list --installed | grep -qx '$(WINDOWS_TARGET)'; then \
	  echo "The $(WINDOWS_TARGET) standard library is required." >&2; \
	  echo "Install it with: rustup target add $(WINDOWS_TARGET)" >&2; \
	  exit 1; \
	fi
	cd $(RUST_DIR) && PYO3_CROSS_PYTHON_VERSION=$(WINDOWS_PYTHON_VERSION) \
	  $(CARGO) clippy --target $(WINDOWS_TARGET) $(CLIPPY_FLAGS)

TYPECHECK_SCRIPT = set -eu; $(GUARDED_UV) sync --group dev; $(TY) --version; $(TY) check --python .venv

typecheck: build ## Run typechecking
	$(UV_RUN_ENV) $(UV_GROUP_GUARD) sh -c $(call shell_quote,$(TYPECHECK_SCRIPT))

markdownlint: $(MDLINT) ## Lint Markdown files
	$(call run_markdownlint_files,$(MDLINT_CHECK_COMMAND))
	+$(MAKE) spelling

spelling: ## Enforce en-GB-oxendict spelling in prose and source
	$(TYPOS_CONFIG_BUILDER) gate --repository . --scope all

nixie: ## Validate Mermaid diagrams
	$(call ensure_tool,nixie)
	$(LOCAL_TOOL_ENV) $(NIXIE) --no-sandbox

makeutil: ## Verify the Makefile parser used by contract tests
	$(call ensure_tool,$@)

# Both suites, which is what a contributor wants locally. CI splits them: the
# coverage job is the only place the Rust suite runs, under instrumentation, so
# the interpreter matrix calls `test-python` alone. See "One execution per
# suite" in docs/developers-guide.md.
test: test-selection test-python test-rust ## Run the Python and Rust suites sequentially

test-python: test-selection build uv $(VENV_TOOLS) makeutil ## Run the Python suite
	@$(PYTEST_COLOUR_COMMAND); for pattern in $(foreach target,$(PYTEST_INDIVIDUAL_TARGETS),$(call shell_quote,$(target))); do \
	  set -- $$pattern; [ -e "$$1" ] || continue; \
	  workers=$(PYTEST_WORKERS); dist=; \
	  case "$$1" in cuprum/unittests/*|tests/test_ci_*|tests/behaviour/*) workers=$(PYTEST_PURE_WORKERS); dist="--dist $(PYTEST_PURE_DIST)";; esac; \
	  RUSTFLAGS="$(PYTEST_RUSTFLAGS)" $(PYTEST) -v -n $$workers $$dist $(PYTEST_GROUPED_DESELECT) $(PYTEST_BUILDING_UNIT_DESELECT) $(PYTEST_EXTRA_DESELECT) "$$@" || exit $$?; \
	done
	@$(PYTEST_COLOUR_COMMAND); set -- $(filter $(PYTEST_GROUPED_TARGETS),$(PYTEST_SELECTED_TARGETS)); \
	if [ "$$#" -gt 0 ]; then \
	  RUSTFLAGS="$(PYTEST_RUSTFLAGS)" $(PYTEST) -v -n $(PYTEST_WORKERS) --dist loadgroup "$$@" || exit $$?; \
	fi
	@$(PYTEST_COLOUR_COMMAND); set -- $(filter $(PYTEST_BUILDING_UNIT_TARGETS),$(PYTEST_SELECTED_TARGETS)); \
	if [ "$$#" -gt 0 ]; then \
	  RUSTFLAGS="$(PYTEST_RUSTFLAGS)" $(PYTEST) -v -n $(PYTEST_BUILDING_UNIT_WORKERS) "$$@" || exit $$?; \
	fi

# The layout runner expresses the same selection as `test-python`, so #607 can
# compare groupings without changing what runs. `PYTEST_LAYOUT_BASELINE` is the
# recipe above written as data: one `+`-joined group per individual entry, each
# carrying the grouped modules' deselections, then one group for the grouped
# command, then one for the building unit modules' serial session.
# `PYTEST_LAYOUT_GROUPS` is empty until a candidate is qualified.
#
# Both are rendered from the existing selectors rather than restated, so this
# cannot drift into a second source of truth for what the suite collects.
#
# Each group carries only the deselections it needs. The loop's sessions drop
# both sets, because the `cuprum/unittests/test_*.py` glob would otherwise run a
# module that has its own session; the grouped and building sessions claim their
# own modules and drop only the others' members.
PYTEST_LAYOUT ?= baseline
PYTEST_LAYOUT_RUNNER ?= scripts/pytest_batches.py
PYTEST_LAYOUT_GROUPED_SKIPS = $(subst $(space),,$(foreach skip,$(PYTEST_GROUPED_TARGETS),+-$(skip)))
PYTEST_LAYOUT_BUILDING_SKIPS = $(subst $(space),,$(foreach skip,$(PYTEST_BUILDING_UNIT_TARGETS),+-$(skip)))
PYTEST_LAYOUT_LOOP_SKIPS = $(PYTEST_LAYOUT_GROUPED_SKIPS)$(PYTEST_LAYOUT_BUILDING_SKIPS)
PYTEST_LAYOUT_BASELINE ?= $(subst $(space),|,$(strip   $(foreach target,$(PYTEST_INDIVIDUAL_TARGETS),    $(target)$(PYTEST_LAYOUT_LOOP_SKIPS))  $(if $(filter $(PYTEST_GROUPED_TARGETS),$(PYTEST_SELECTED_TARGETS)),    $(subst $(space),+,$(filter $(PYTEST_GROUPED_TARGETS),$(PYTEST_SELECTED_TARGETS)))+!loadgroup$(PYTEST_LAYOUT_BUILDING_SKIPS))  $(if $(filter $(PYTEST_BUILDING_UNIT_TARGETS),$(PYTEST_SELECTED_TARGETS)),    $(subst $(space),+,$(filter $(PYTEST_BUILDING_UNIT_TARGETS),$(PYTEST_SELECTED_TARGETS)))$(PYTEST_LAYOUT_GROUPED_SKIPS))))
PYTEST_LAYOUT_GROUPS ?=
PYTEST_PARALLEL_TARGETS ?=
PYTEST_PARALLEL_WORKERS ?= 2

# The opt-in route. It exists so a candidate layout can be run on the same
# commit as its control; it is not part of `test` or of any default target.
test-python-layout: test-selection build uv $(VENV_TOOLS) makeutil ## Run the Python suite in $(PYTEST_LAYOUT)
	CUPRUM_PYTEST_LAYOUT_BASELINE="$(PYTEST_LAYOUT_BASELINE)" \
	 CUPRUM_PYTEST_LAYOUT_GROUPS="$(PYTEST_LAYOUT_GROUPS)" \
	 RUSTFLAGS="$(PYTEST_RUSTFLAGS)" $(UV_RUN_ENV) $(GUARDED_UV) run python $(PYTEST_LAYOUT_RUNNER) run \
	  --layout $(call shell_quote,$(PYTEST_LAYOUT)) \
	  --workers $(PYTEST_WORKERS) \
	  $(if $(strip $(PYTEST_PARALLEL_TARGETS)),--parallel $(call shell_quote,$(PYTEST_PARALLEL_TARGETS)))

# `PYTEST_TARGETS` is the selector that decides what `test-python` collects, so
# every assertion about it lives in a module *that selector collects* — and a
# selector that stopped collecting `tests/test_ci_*.py` would therefore silence
# the guard rather than fail it. This target is named directly, and is a
# prerequisite of both routes, so the selector's agreement with the module
# population is settled before the loop that depends on it.
test-selection: uv $(VENV_TOOLS) build makeutil ## Check the selector against the module population
	@$(PYTEST_COLOUR_COMMAND); $(PYTEST) tests/test_ci_test_selection_contract.py || exit $$?

# The scenario half of the harness: it runs the real `changes` job under `act`
# against a throwaway repository, one scenario at a time. It is opt-in because
# each scenario costs 15-27s warm plus image warm-up, and because it needs a
# container runtime that `make test` must not require. The scenarios carry
# their own `@pytest.mark.timeout`, so the suite-wide `timeout = 30` in
# pyproject.toml is not what keeps them out of `make test`: what does is that
# `ACT_SCENARIO_TARGETS` is absent from `PYTEST_TARGETS`. CI runs
# `make test-python`, so collecting them there would put a container-bound
# scenario on a job that has no runtime. `CUPRUM_REQUIRE_ACT=1` turns a missing
# runtime into a failure, so a job that provides one cannot report success for
# having skipped every scenario.
test-act: build uv $(VENV_TOOLS) ## Run the act workflow integration scenarios, requiring a container runtime
	CUPRUM_REQUIRE_ACT=1 $(PYTEST) -v $(ACT_SCENARIO_TARGETS)

# The selected nightly keeps its separate doctest warning flags. The
# fragment-free modern-stable route uses the stable-compatible RUSTDOC_FLAGS.
test-rust: $(RUST_DEBUG_PREREQUISITE) ## Run the Rust suite
	@set -eu; \
	target_root="$(abspath $(RUST_DIR))/target"; \
	mkdir -p "$$target_root"; \
	run_root=$$(mktemp -d "$$target_root/.cuprum-test-run.XXXXXX"); \
	suite_status=1; \
	preserve_diagnostics() { \
	  diagnostics="$$run_root/cargo-diagnostics.jsonl"; \
	  if [ -f "$$diagnostics" ]; then \
	    retained="$$target_root/$$(basename "$$run_root")-cargo-diagnostics.jsonl"; \
	    cp "$$diagnostics" "$$retained"; \
	    printf 'Cargo diagnostics retained at %s\n' "$$retained" >&2; \
	  fi; \
	}; \
	cleanup() { if [ "$$suite_status" -ne 0 ]; then preserve_diagnostics; fi; rm -rf "$$run_root"; }; \
	handle_signal() { trap - EXIT INT TERM; cleanup; exit "$$1"; }; \
	trap cleanup EXIT; \
	trap 'handle_signal 130' INT; \
	trap 'handle_signal 143' TERM; \
	$(UV_RUN_ENV) $(GUARDED_UV) run --frozen python -m scripts.prepare_cargo_state "$$run_root" > "$$run_root/preparation.json"; \
	export CARGO_HOME="$$run_root/cargo-home"; \
	target_route="$(if $(DEV_FAST_HOST_IS_LINUX),dev-fast-$(DEV_FAST_TOOLCHAIN),stable-$(MSRV_TOOLCHAIN))"; \
	target_key=$$($(UV_RUN_ENV) $(GUARDED_UV) run --frozen python -c 'import hashlib, sys; print(hashlib.sha256("\0".join(sys.argv[1:]).encode()).hexdigest()[:16])' "$$target_route" "$(DEV_FAST_RUST_CONFIG)" "$(DEV_FAST_TEST_RUSTFLAGS)" "$(DOCTEST_RUSTDOC_FLAGS)"); \
	export CARGO_TARGET_DIR="$$target_root/test-rust-$$target_route-$$target_key"; \
	mkdir -p "$$CARGO_TARGET_DIR"; \
	export CARGO_NET_OFFLINE=true; \
	run_started=$$($(UV_RUN_ENV) $(GUARDED_UV) run --frozen python -c 'import time; print(time.monotonic())'); \
	suite_status=0; \
	if $(LOCAL_TOOL_ENV) command -v cargo-nextest >/dev/null 2>&1; then \
	  if $(LOCAL_TOOL_ENV) cargo-nextest --version | head -1 | $(NEXTEST_VERSION_OK); then \
	    (cd $(RUST_DIR) && $(LOCAL_TOOL_ENV) RUSTFLAGS="$(DEV_FAST_TEST_RUSTFLAGS)" $(RUST_DEBUG_CARGO) nextest run $(NEXTEST_FLAGS) --frozen $(BUILD_JOBS)) || suite_status=$$?; \
	  else \
	    $(NEXTEST_FLOOR_DIAGNOSTIC); \
	    suite_status=1; \
	  fi; \
	else \
	  echo "cargo-nextest not found; falling back to cargo test." >&2; \
	  (cd $(RUST_DIR) && RUSTFLAGS="$(DEV_FAST_TEST_RUSTFLAGS)" $(RUST_DEBUG_CARGO) test $(TEST_FLAGS) --frozen $(BUILD_JOBS) -- --test-threads=$(TEST_JOBS)) || suite_status=$$?; \
	fi; \
	if [ "$$suite_status" -eq 0 ]; then \
	  (cd $(RUST_DIR) && RUSTDOCFLAGS="$(DOCTEST_RUSTDOC_FLAGS)" RUSTFLAGS="$(DEV_FAST_TEST_RUSTFLAGS)" $(RUST_DEBUG_CARGO) test $(DOCTEST_FLAGS) --frozen) || suite_status=$$?; \
	fi; \
	$(UV_RUN_ENV) $(GUARDED_UV) run --frozen python -c 'import sys, time; from pathlib import Path; from scripts.cargo_state import record_phase; record_phase(Path(sys.argv[1]), "rust_test_workload", time.monotonic() - float(sys.argv[2]))' "$$run_root/timings.jsonl" "$$run_started" || printf '%s\n' 'warning: failed to record Rust workload timing' >&2; \
	$(UV_RUN_ENV) $(GUARDED_UV) run --frozen python -c 'import json, sys; rows=[json.loads(line) for line in open(sys.argv[1], encoding="utf-8")]; [print("{}: {:.1f}s".format(row["phase"], row["seconds"])) for row in rows]' "$$run_root/timings.jsonl" || printf '%s\n' 'warning: failed to report Rust workload timing' >&2; \
	exit "$$suite_status"

msrv-check: ## Verify every Rust target compiles on the published MSRV
	rustup run "$(MSRV_TOOLCHAIN)" rustc -vV
	RUSTUP_TOOLCHAIN="$(MSRV_TOOLCHAIN)" $(CARGO) -V
	cd $(RUST_DIR) && $(MSRV_CARGO_COMMAND) check --locked --workspace --all-targets --all-features

modern-stable-toolchain-check: ## Verify the pinned modern stable Rust and Cargo toolchain
	@$(MODERN_STABLE_TOOLCHAIN_CHECK_COMMAND)

modern-stable-cargo-check: modern-stable-toolchain-check ## Check every workspace target with Cargo warning denial
	cd $(RUST_DIR) && $(MODERN_STABLE_CARGO) check --locked --workspace --all-targets --all-features --verbose

modern-stable-clippy: modern-stable-toolchain-check ## Run Clippy with Cargo warning denial
	cd $(RUST_DIR) && $(MODERN_STABLE_CARGO) clippy --locked --workspace --all-targets --all-features --verbose

# Keep test-thread parallelism separate from Cargo's independently configured
# build jobs, and preserve the existing nextest version floor.
override MODERN_STABLE_TEST_COMMAND = if $(LOCAL_TOOL_ENV) command -v cargo-nextest >/dev/null 2>&1; then \
	$(LOCAL_TOOL_ENV) cargo-nextest --version | head -1 | $(NEXTEST_VERSION_OK) || { $(NEXTEST_FLOOR_MESSAGE); }; \
	cd $(RUST_DIR) && $(LOCAL_TOOL_ENV) $(MODERN_STABLE_CARGO) nextest run --locked --workspace --all-targets --all-features --cargo-verbose --test-threads $(TEST_JOBS); \
	else echo "cargo-nextest not found; falling back to cargo test." >&2; \
	cd $(RUST_DIR) && $(MODERN_STABLE_CARGO) test --locked --workspace --all-targets --all-features --verbose -- --test-threads=$(TEST_JOBS); \
	fi

modern-stable-test: modern-stable-toolchain-check ## Test every workspace target with Cargo warning denial
	@$(MODERN_STABLE_TEST_COMMAND)

modern-stable-doc: modern-stable-toolchain-check ## Build workspace Rust documentation with retained rustdoc warnings
	cd $(RUST_DIR) && RUSTDOCFLAGS="$(RUSTDOC_FLAGS)" $(MODERN_STABLE_RUSTDOC_CARGO) doc --locked --workspace --all-features --no-deps --verbose

# The nightly test-rust route retains its doctest warning flags; modern stable
# uses only the stable-compatible rustdoc flags above.
modern-stable-doctest: modern-stable-toolchain-check ## Run workspace doctests with retained rustdoc warnings
	cd $(RUST_DIR) && RUSTDOCFLAGS="$(RUSTDOC_FLAGS)" $(MODERN_STABLE_RUSTDOC_CARGO) test --locked --workspace --doc --all-features --verbose

modern-stable-check: modern-stable-toolchain-check ## Run modern stable check, lint, test, documentation, and doctest gates
	$(MAKE) modern-stable-cargo-check
	$(MAKE) modern-stable-clippy
	$(MAKE) modern-stable-test
	$(MAKE) modern-stable-doc
	$(MAKE) modern-stable-doctest

MODERN_STABLE_DEVELOP_SCRIPT = set -eu; $(UV_RUN_ENV) $(GUARDED_UV) run $(UV_RUN_FLAGS) python -m ensurepip --upgrade; $(MODERN_STABLE_CARGO_ENV) $(MATURIN) develop --verbose --manifest-path $(RUST_DIR)/cuprum-rust/Cargo.toml --locked

modern-stable-develop: build uv $(VENV_TOOLS) modern-stable-toolchain-check ## Build the native extension with explicitly selected modern stable Rust
	$(UV_RUN_ENV) $(UV_GROUP_GUARD) sh -c $(call shell_quote,$(MODERN_STABLE_DEVELOP_SCRIPT))

modern-stable-extension: ## Rebuild and exercise the native extension on modern stable Rust
	$(MAKE) modern-stable-toolchain-check
	$(MAKE) modern-stable-develop
	$(MAKE) test-extension PARITY_CARGO='$(MODERN_STABLE_CARGO_ENV)'

modern-stable: ## Run modern stable Rust validation and native extension tests
	$(MAKE) modern-stable-check
	$(MAKE) modern-stable-extension

modern-stable-warning-controls: build uv $(VENV_TOOLS) ## Exercise cold and warm modern stable warning controls in a temporary worktree
	$(UV_RUN_ENV) $(GUARDED_UV) run $(UV_RUN_FLAGS) python scripts/modern_stable_warning_controls.py

test-modern-stable-contract: build uv $(VENV_TOOLS) ## Validate modern stable routing and Cargo warning-policy contracts
	$(PYTEST) -v \
		cuprum/unittests/test_modern_stable_make_contract.py \
		cuprum/unittests/test_cargo_build_warnings_contract.py \
		scripts/tests/test_modern_stable_warning_controls.py \
		scripts/tests/test_modern_stable_warning_controls_entrypoint.py \
		scripts/tests/test_modern_stable_warning_controls_e2e.py

dev-fast-check: ## Verify Linux dev-fast prerequisites
	@$(DEV_FAST_CHECK_COMMAND)

dev-build: dev-fast-check ## Build Rust debug targets through the accelerated route
	cd $(RUST_DIR) && $(DEV_FAST_CARGO_COMMAND) build $(CARGO_FLAGS)

dev-test: dev-fast-check ## Test Rust through the accelerated route
	@$(DEV_FAST_TEST_COMMAND)

loom: build ## Run the full bounded Loom model suite
	$(UV_RUN_ENV) $(GUARDED_UV) run scripts/run_loom.py --mode full

# Run `make develop` first. Without the extension the guard fails the run with
# a message naming that command, which is the intended diagnostic.
TEST_EXTENSION_SCRIPT = set -eu; CUPRUM_REQUIRE_RUST_EXTENSION=1 $(PYTEST) -v $(EXTENSION_TEST_TARGETS) ; $(MAKE) --no-print-directory test-boundary-parity

test-extension: build uv $(VENV_TOOLS) ## Run the extension-gated tests, requiring the extension
	$(UV_RUN_ENV) $(UV_GROUP_GUARD) sh -c $(call shell_quote,$(TEST_EXTENSION_SCRIPT))

# This separate ignored Rust integration target launches the project's Python
# interpreter and calls the compiled extension. Keep it out of ordinary
# `make test`: the extension workflow owns it after the guarded pytest suite.
#
# It deliberately uses the plain project Cargo rather than `RUST_DEBUG_CARGO`:
# `test-extension` is also a prerequisite of the modern-stable route, which must
# stay free of the dev-fast nightly (tests/test_ci_modern_stable_contract.py and
# cuprum/unittests/test_modern_stable_make_contract.py both pin that). Depending
# on the dev-fast route here made the modern-stable job demand a Cranelift
# component it never installs. The parity check only needs whichever Cargo is
# current and the project interpreter, so it takes neither that route nor its
# nightly-only RUSTFLAGS.
#
# `PARITY_CARGO` is the caller-supplied environment prefix, so the modern-stable
# route can select its own toolchain, target directory, and warning policy.
# Passing it explicitly rather than reading ambient variables keeps the ordinary
# extension lanes on the plain project Cargo: a caller that sets nothing gets
# no prefix, which is the previous behaviour exactly. Compiling the parity test
# under modern stable is not new coverage — `modern-stable-test` already builds
# every target on that toolchain — but *running* the ignored parity cases there
# was previously done on the default toolchain.
#
# The cases run on the default test-thread count. Each one launches its own
# child interpreter and shares no environment, working directory, port or
# temporary path with the others, so nothing needs them one at a time. A
# stored proptest failure is only written when a case fails.
PARITY_CARGO =
define BOUNDARY_PARITY_SCRIPT
python_path="$$($(UV) run --no-sync python -c 'import sys; print(sys.executable)')" || exit $$?; \
if [ -z "$$python_path" ]; then printf '%s\n' 'could not resolve the project Python interpreter' >&2; exit 1; fi; \
log_file="$$(mktemp)"; \
trap 'rm -f "$$log_file"' EXIT; \
(cd "$(RUST_DIR)" && \
  CUPRUM_BOUNDARY_PYTHON="$$python_path" \
  $(PARITY_CARGO) $(CARGO) test -p cuprum-rust --test consume_boundary_parity $(BUILD_JOBS) -- --ignored --nocapture) >"$$log_file" 2>&1; \
cargo_status=$$?; \
cat "$$log_file"; \
if [ "$$cargo_status" -ne 0 ]; then exit "$$cargo_status"; fi; \
if ! grep -Eq '^running 40 tests?$$' "$$log_file"; then printf '%s\n' 'boundary parity target did not select all 40 ignored tests' >&2; exit 1; fi
endef

test-boundary-parity: ## Check consume parity through the compiled Python extension
	$(UV_RUN_ENV) $(UV_GROUP_GUARD) sh -c $(call shell_quote,$(BOUNDARY_PARITY_SCRIPT))

test-dev-fast-contract: build uv $(VENV_TOOLS) ## Validate dev-fast routing and adapter contracts
	$(PYTEST) -v cuprum/unittests/test_dev_fast_contract.py cuprum/unittests/test_dev_fast_adapter.py cuprum/unittests/test_dev_fast_prerequisites.py tests/test_ci_dev_fast_action.py

DELIVERY_BENCH_BACKEND ?= python
DELIVERY_BENCH_ARGS ?=

delivery-bench: uv ## Measure bounded delivery memory, loss and settlement
	@$(UV_RUN_ENV) CUPRUM_STREAM_BACKEND=$(DELIVERY_BENCH_BACKEND) $(GUARDED_UV) run \
	  python -m benchmarks.delivery_bench $(DELIVERY_BENCH_ARGS)

benchmark-micro: build uv ## Run pytest-benchmark microbenchmarks
	mkdir -p dist/benchmarks
	$(UV_RUN_ENV) CUPRUM_RUN_BENCHMARKS=1 $(GUARDED_UV) run pytest -q \
	  benchmarks/test_stream_microbenchmarks.py \
	  --benchmark-json=dist/benchmarks/microbenchmarks.json

benchmark-e2e: build uv ## Run hyperfine end-to-end throughput benchmark
	mkdir -p dist/benchmarks
	$(UV_RUN_ENV) $(GUARDED_UV) run python benchmarks/pipeline_throughput.py \
	  --output dist/benchmarks/pipeline-throughput.json

# Import time is a fixed per-process cost the throughput ratchet amortizes
# away, so it needs its own driver. The repeat count is measurement protocol,
# not a threshold: the target records samples rather than asserting them.
IMPORT_TIME_REPEAT ?= 20
benchmark-import: build uv ## Measure fresh-process import-time cost
	mkdir -p dist/benchmarks
	$(UV_RUN_ENV) $(GUARDED_UV) run python -m benchmarks.import_time_benchmark \
	  --repeat $(IMPORT_TIME_REPEAT) \
	  --output dist/benchmarks/import-time.json

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?##' $(MAKEFILE_LIST) | \
	awk 'BEGIN {FS=":"; printf "Available targets:\n"} {printf "  %-20s %s\n", $$1, $$2}'

# Boundary verifiers use their own pinned binary toolchains; normal gates keep
# rust/rust-toolchain.toml. Kani install is deliberately not source-built here.
# The pin lives in `tools/rust-prover-tools/REF`, its own file, so the verifier cache key can hash exactly what
# decides the downloaded binaries, rather than every unrelated Makefile edit.
# `$(file < ...)` resolves against make's working directory and yields an empty
# string when the file is absent, so a run from another directory or under an
# older make would silently drop the pin. Fail loudly instead: an empty source
# makes `uv` resolve `prover-tools` from a package index, not the pinned commit.
PROVER_TOOLS_REV = $(or $(strip $(file < tools/rust-prover-tools/REF)),$(error \
	tools/rust-prover-tools/REF is empty; run make from the repository root))
PROVER_TOOLS_SOURCE ?= git+https://github.com/leynos/rust-prover-tools@$(PROVER_TOOLS_REV)
# The CLI invocation on its own, without an environment prefix: a target that
# must put a cached binary ahead of `~/.local/bin` supplies its own PATH.
PROVER_TOOLS_RUN = $(GUARDED_UV) tool run --python 3.14 \
	--from $(or $(strip $(PROVER_TOOLS_SOURCE)),$(error PROVER_TOOLS_SOURCE is empty; \
	run make from the repository root)) prover-tools
VERUS_INSTALL_DIR ?= $(HOME)/.local/share/cuprum-verus-0.2026.09.06.8dea4a2
MIRI_TOOLCHAIN = nightly-2026-08-07
# Miri cannot execute the `cpuid` inline assembly that `encoding_rs` uses to
# dispatch to its SIMD UTF-8 validation. Build the stream tests for the scalar
# decoder instead, so Miri interprets the same decoding logic without an
# unsupported operation. This disables no undefined-behaviour check and passes
# no `-Zmiri-*` flag.
MIRI_STREAM_RUSTFLAGS = -C target-feature=-sse,-sse2,-sse3,-ssse3,-sse4.1,-sse4.2,-avx,-avx2
KANI_VERSION = 0.67.0
# `cargo kani setup`, run by the shared installer, places the qualified release
# root here. The supervisor qualifies this root once and derives every harness
# command from it, so it is named rather than left to an ambient default.
KANI_INSTALLATION ?= $(HOME)/.kani/kani-$(KANI_VERSION)
KANI_HARNESS_TIMEOUT ?= 1200
# The current 13 harnesses finish in under five seconds (the longest observed
# is 4.17 seconds), so the supervisor's
# original five-second default could not sample any of them. Sample every
# 0.1 seconds so each proof contributes at least one process-group and
# host-memory measurement; the sampling overhead is negligible at this scale.
KANI_SAMPLE_INTERVAL ?= 0.1
KANI_HEARTBEAT ?= 15
KANI_WATCHDOG_MIB ?= 1024
KANI_EVIDENCE_DIR = $(CURDIR)/rust/target/boundary-verification
KANI_HARNESS_INVENTORY = $(KANI_EVIDENCE_DIR)/kani-harnesses.json
KANI_EVIDENCE_JSONL = $(KANI_EVIDENCE_DIR)/kani-evidence.jsonl
KANI_REPORT = $(KANI_EVIDENCE_DIR)/kani-report.json
KANI_EXPECTED_HARNESSES = $(CURDIR)/tools/kani/HARNESSES

.PHONY: boundary-verus boundary-kani boundary-miri boundary-test \
	boundary-download-integration

boundary-verus: ## Verify actual production length/accounting kernels
	$(UV_RUN_ENV) $(GUARDED_UV) run python scripts/render_boundary_proofs.py
	VERUS_Z3_PATH=$(CURDIR)/.cache/boundary-z3/z3 RUSTUP_TOOLCHAIN=1.98.0 $(VERUS_INSTALL_DIR)/verus/verus rust/target/boundary-verification/progress.rs --crate-type=lib

# `cargo kani` resolves `cargo-kani` on PATH. The install target places the
# verified binaries under `.cache` rather than somewhere already on PATH, and
# only its own setup line exports that directory. Prepend it here so the local
# target verifies the same Kani the install target fetched.
KANI_CACHED_BIN = $(CURDIR)/.cache/boundary-kani/bin
# `UV_RUN_ENV` puts `~/.local/bin` ahead of the target's PATH, so running the
# version check through the default PATH would let an older `cargo-kani` installed
# there answer for the cached frontend the proof commands below use. Name the
# cache first and the local tool path after it instead.
PROVER_TOOLS_CACHED_FIRST = PATH="$(KANI_CACHED_BIN):$(LOCAL_TOOL_PATH)" \
	$(UV_ENV) $(PROVER_TOOLS_RUN)
boundary-kani: export PATH := $(KANI_CACHED_BIN):$(PATH)
boundary-kani: ## Check bounded native ownership and existing policy proofs
	@mkdir -p "$(KANI_EVIDENCE_DIR)"
	$(PROVER_TOOLS_CACHED_FIRST) kani check-version
	$(PROVER_TOOLS_CACHED_FIRST) kani harnesses list \
	  --repo-root "$(CURDIR)/rust" \
	  --package cuprum-native-io \
	  --package cuprum-streams \
	  --output "$(KANI_HARNESS_INVENTORY)"
	$(UV_RUN_ENV) $(GUARDED_UV) run python "scripts/check_kani_inventory.py" \
	  --inventory "$(KANI_HARNESS_INVENTORY)" \
	  --expected "$(KANI_EXPECTED_HARNESSES)"
	$(PROVER_TOOLS_CACHED_FIRST) kani harnesses run \
	  --repo-root "$(CURDIR)/rust" \
	  --cwd "$(CURDIR)/rust" \
	  --package cuprum-native-io \
	  --package cuprum-streams \
	  --inventory "$(KANI_HARNESS_INVENTORY)" \
	  --installation "$(KANI_INSTALLATION)" \
	  --timeout-seconds $(KANI_HARNESS_TIMEOUT) \
	  --sample-interval-seconds $(KANI_SAMPLE_INTERVAL) \
	  --heartbeat-seconds $(KANI_HEARTBEAT) \
	  --watchdog-mib $(KANI_WATCHDOG_MIB) \
	  --jsonl "$(KANI_EVIDENCE_JSONL)" \
	  --report "$(KANI_REPORT)"

boundary-miri: ## Interpret native resource and Miri-compatible stream paths
	cd $(RUST_DIR) && $(CARGO) +$(MIRI_TOOLCHAIN) miri test --package cuprum-native-io --lib
	cd $(RUST_DIR) && RUSTFLAGS="$(MIRI_STREAM_RUSTFLAGS)" $(CARGO) +$(MIRI_TOOLCHAIN) miri test --package cuprum-streams --lib

boundary-test: ## Run isolated native integration and verification-tool contracts
	cd $(RUST_DIR) && $(CARGO) test --package cuprum-native-io --lib
	$(UV_RUN_ENV) $(GUARDED_UV) run pytest scripts/tests/test_boundary_*.py

# The bounded-download contracts drive the pinned downloader and the PyPy
# installer's transfer against a controlled loopback HTTPS server. They are
# opt-in because installing the pinned revision needs the network and every
# scenario binds a socket, so the default suite collects the modules and skips
# the loopback cases.
boundary-download-integration: ## Exercise bounded downloads over controlled HTTPS
	CUPRUM_RUN_DOWNLOAD_INTEGRATION=1 \
	  $(PYTEST) -v scripts/tests/test_boundary_pypy_https.py

.PHONY: boundary-contract
boundary-contract: ## Confirm actual safe targets reject all forms of unsafe Rust
	$(UV_RUN_ENV) $(GUARDED_UV) run python scripts/check_boundary_contract.py

.PHONY: boundary-faults
boundary-faults: ## Require proof and real-unwind regressions to detect deliberate faults
	$(UV_RUN_ENV) $(GUARDED_UV) run python -m scripts.check_boundary_faults

.PHONY: delivery-model delivery-model-negative
delivery-model: ## Check the bounded presentation lifecycle and shared admission
	bash scripts/delivery-model.sh positive

delivery-model-negative: ## Require premature-release and double-close counterexamples
	bash scripts/delivery-model.sh negative
