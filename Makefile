# djust - Makefile
# Default port for development server
PORT ?= 8002
HOST ?= 0.0.0.0

# Colors for output
BLUE := \033[0;34m
GREEN := \033[0;32m
YELLOW := \033[0;33m
RED := \033[0;31m
NC := \033[0m # No Color

# Project Python interpreter, resolved robustly so `make` targets work from
# any git worktree (a worktree has no `.venv` of its own; the resolver finds
# the main checkout's venv, falling back to `uv run python` / `python3`). See
# scripts/run-with-venv-python.sh and issue #1796.
#
# `:=` evaluates the resolver once at parse time (not on every `$(PYTHON)`
# expansion). Override on the command line with `make PYTHON=/path/to/python`.
ifndef PYTHON
PYTHON := $(shell bash scripts/run-with-venv-python.sh --print)
endif

# Interpreter for PYO3_PYTHON — must be safe to EMBED, not just any project
# venv python. When the venv's base interpreter is uv's python-build-standalone,
# an embedded-PyO3 `cargo test`/`cargo bench`/`cargo clippy` binary fails
# bootstrap deterministically (`Fatal Python error: init_fs_encoding`,
# `sys.prefix='/install'`). scripts/embeddable-python.sh resolves a safe
# interpreter (venv-if-safe -> framework/homebrew pythonX.Y -> venv-anyway-with-
# warning); see #2072, and #2080 which applied this to the pre-commit
# cargo-test hook.
#
# `=` (recursively expanded, NOT `:=`) is deliberate: the resolver only runs
# when a recipe line actually references $(EMBEDDABLE_PYTHON), i.e. only for
# the cargo-invoking targets below. A `:=` here would run the resolver at
# PARSE time for every `make` invocation, including `make help`.
EMBEDDABLE_PYTHON = $(shell bash scripts/embeddable-python.sh)

.DEFAULT_GOAL := help

PYRIGHT_COMMAND ?= pyright
.PHONY: test-component-binding-types
test-component-binding-types: ## Check ADR-034 prototype with mypy, Pyright and runtime assertions
	$(PYTHON) scripts/check-component-binding-types.py --pyright-command '$(PYRIGHT_COMMAND)'

##@ Help

.PHONY: help
help: ## Display this help message
	@echo "$(BLUE)djust - Development Commands$(NC)"
	@echo ""
	@awk 'BEGIN {FS = ":.*##"; printf "Usage:\n  make $(YELLOW)<target>$(NC)\n"} /^[a-zA-Z_0-9-]+:.*?##/ { printf "  $(GREEN)%-15s$(NC) %s\n", $$1, $$2 } /^##@/ { printf "\n$(BLUE)%s$(NC)\n", substr($$0, 5) } ' $(MAKEFILE_LIST)

##@ Build

.PHONY: sizes
sizes: ## Print the measured client-size figures (the source for doc claims)
	@python3 -c "import json,pathlib; \
m=json.loads(pathlib.Path('python/djust/static/djust/client-sizes.json').read_text()); \
print(); \
print('  shipped   client.min.js.gz   %.1f KB  <- quote THIS in README' % m['shipped']['kb']); \
print('  build in  client.js (gz)     %.1f KB  across %d modules' % (m['unminified']['gz_kb'], m['unminified']['modules'])); \
print('  build in  client.js (raw)    %.0f KB' % (m['unminified']['bytes']/1024)); \
print(); \
print('  Regenerate with: make build-js'); \
print()" 2>/dev/null || echo "  no client-sizes.json — run 'make build-js' first"

.PHONY: check-tracker
check-tracker: ## Report Action Tracker rows whose GitHub issue is already closed
	@python3 scripts/check-action-tracker.py

.PHONY: build-js
build-js: ## Build client.js from source modules
	@echo "$(GREEN)Building client.js from source modules...$(NC)"
	@bash scripts/build-client.sh

##@ Development Server

.PHONY: start
start: ## Start the Django development server with hot reload
	@echo "$(GREEN)Starting djust development server on $(HOST):$(PORT)...$(NC)"
	@uv run python -m uvicorn demo_project.asgi:application \
		--host $(HOST) \
		--port $(PORT) \
		--log-level info \
		--reload \
		--reload-dir examples/demo_project \
		--reload-include '*.html' \
		--reload-include '*.py' \
		--app-dir examples/demo_project

.PHONY: start-bg
start-bg: stop ## Start server in background (stops existing servers first)
	@echo "$(GREEN)Starting server in background on $(HOST):$(PORT)...$(NC)"
	@(nohup uv run python -m uvicorn demo_project.asgi:application \
			--host $(HOST) \
			--port $(PORT) \
			--log-level info \
			--reload \
			--reload-dir examples/demo_project \
			--reload-include '*.html' \
			--reload-include '*.py' \
			--app-dir examples/demo_project \
			> examples/demo_project/server.log 2>&1 & echo $$! > examples/demo_project/server.pid; \
		sleep 1; \
		if [ -f examples/demo_project/server.pid ]; then \
			echo "$(GREEN)Server started with PID: $$(cat examples/demo_project/server.pid)$(NC)"; \
		else \
			echo "$(GREEN)Server started$(NC)"; \
		fi; \
		echo "$(YELLOW)Logs: $$(pwd)/examples/demo_project/server.log$(NC)")

.PHONY: stop
stop: ## Stop the development server
	@echo "$(YELLOW)Stopping development server on port $(PORT)...$(NC)"
	@if lsof -ti:$(PORT) > /dev/null 2>&1; then \
		lsof -ti:$(PORT) | xargs kill -9 2>/dev/null || true; \
		echo "$(GREEN)Server stopped$(NC)"; \
	else \
		echo "$(YELLOW)No server running on port $(PORT)$(NC)"; \
	fi
	@if [ -f examples/demo_project/server.pid ]; then \
		rm examples/demo_project/server.pid; \
	fi

.PHONY: restart
restart: stop start ## Restart the development server

.PHONY: status
status: ## Check if the development server is running
	@if lsof -ti:$(PORT) > /dev/null 2>&1; then \
		echo "$(GREEN)Server is running on port $(PORT)$(NC)"; \
		lsof -i:$(PORT) | grep LISTEN; \
	else \
		echo "$(RED)No server running on port $(PORT)$(NC)"; \
	fi

.PHONY: logs
logs: ## Tail server logs (for background server)
	@if [ -f examples/demo_project/server.log ]; then \
		tail -f examples/demo_project/server.log; \
	else \
		echo "$(RED)No log file found. Is the server running in background?$(NC)"; \
	fi

##@ Setup & Installation

.PHONY: install
install: ## Install Python and Rust dependencies
	@echo "$(GREEN)Installing dependencies with uv...$(NC)"
	@uv sync --extra dev
	@echo "$(GREEN)Building Rust extensions...$(NC)"
	@uv run maturin develop --release
	@echo "$(GREEN)Installation complete!$(NC)"

.PHONY: install-quick
install-quick: ## Quick install without rebuilding Rust
	@echo "$(GREEN)Installing Python dependencies only...$(NC)"
	@uv sync --extra dev

.PHONY: build
build: ## Build Rust extensions in release mode
	@echo "$(GREEN)Building Rust extensions (release mode)...$(NC)"
	@uv run maturin develop --release

.PHONY: dev-build
dev-build: ## Build Rust extensions in development mode
	@echo "$(GREEN)Building Rust extensions (dev mode)...$(NC)"
	@uv run maturin develop

install-ext: ## Install a built _rust .so or wheel into this checkout safely: make install-ext SO=path/to/file.{so,whl}
	@test -n "$(SO)" || { echo "usage: make install-ext SO=path/to/_rust*.so|wheel.whl"; exit 2; }
	@scripts/install-rust-ext.sh "$(SO)" "$(CURDIR)"

# A self-contained environment for THIS checkout — the main clone or any
# `git worktree` (#2526). `make build` from a worktree repoints the SHARED
# venv's `djust.pth` at the worktree, so the next row's tests run against the
# wrong tree; and one checkout with the only usable build serialises every
# row behind it. With its own `.venv`, a worktree has its own extension and
# its own `djust.pth`, and scripts/run-with-venv-python.sh prefers that venv
# over the main checkout's. Cargo's `target/` is already per-checkout, so two
# worktrees building at once no longer race on artifacts.
#
# pip, not uv, on purpose: `uv sync`/`uv run` re-lock `uv.lock` against a
# local index on this machine, and the diff then rides into the PR.
# Idempotent: an existing `.venv` is reused, dependencies are re-checked.
#
# WT_VENV is the venv this recipe CREATES in the current checkout. Every other
# recipe must reach the interpreter through $(PYTHON) (the #1796 pin,
# tests/test_run_with_venv_python.py::test_makefile_routes_through_resolver);
# this one is the exception because it is what the resolver then prefers.
WT_VENV := .venv
.PHONY: worktree-env
worktree-env: ## Own .venv + Rust extension for this checkout/worktree (pip, not uv; no shared-venv repoint)
	@PYVER=$$( [ -f .python-version ] && cat .python-version || echo 3.12 ); \
	PYVER=$${PYVER%%[!0-9.]*}; \
	if [ ! -x $(WT_VENV)/bin/python ]; then \
		echo "$(GREEN)Creating .venv with python$$PYVER...$(NC)"; \
		command -v "python$$PYVER" >/dev/null || { echo "$(RED)python$$PYVER not on PATH$(NC)"; exit 1; }; \
		"python$$PYVER" -m venv $(WT_VENV) || exit 1; \
	else \
		echo "$(GREEN)Reusing existing .venv$(NC)"; \
	fi; \
	$(WT_VENV)/bin/python -m pip install --quiet --upgrade pip || exit 1; \
	if command -v uv >/dev/null && uv export --frozen --no-hashes --no-emit-project --extra dev -o $(WT_VENV)/lock-requirements.txt >/dev/null 2>&1; then \
		echo "$(GREEN)Installing the LOCKED versions from uv.lock (uv export --frozen: no resolve, no relock)...$(NC)"; \
		$(WT_VENV)/bin/python -m pip install --quiet -r $(WT_VENV)/lock-requirements.txt || exit 1; \
	else \
		echo "$(GREEN)uv not available: installing requirements-dev.txt with pip (unpinned; expect version skew vs the main venv)...$(NC)"; \
		$(WT_VENV)/bin/python -m pip install --quiet -r requirements-dev.txt || exit 1; \
	fi; \
	$(WT_VENV)/bin/python -c 'import tomllib;p=tomllib.load(open("pyproject.toml","rb"))["project"];print("\n".join(p["dependencies"]+p["optional-dependencies"]["dev"]))' > $(WT_VENV)/pyproject-deps.txt && \
	$(WT_VENV)/bin/python -m pip install --quiet -r $(WT_VENV)/pyproject-deps.txt || exit 1; \
	echo "$(GREEN)Building the Rust extension into this checkout (release)...$(NC)"; \
	$(WT_VENV)/bin/maturin develop --release && \
	echo "$(GREEN)worktree-env ready: $$(pwd)/$(WT_VENV) (djust -> $$($(WT_VENV)/bin/python -c 'import djust,os;print(os.path.dirname(djust.__file__))'))$(NC)"

##@ Testing & Quality

.PHONY: roadmap-lint
roadmap-lint: ## Mechanical ROADMAP-vs-codebase drift check (use pipeline-roadmap-audit skill for semantic audit)
	@$(PYTHON) scripts/roadmap-lint.py $(if $(VERBOSE),--verbose,)

.PHONY: check-handler-contracts
check-handler-contracts: ## Cross-reference tag-emit _event defaults against handler methods (closes #1290)
	@$(PYTHON) scripts/check-handler-contracts.py

.PHONY: docs-lint
docs-lint: ## Sweep docs/**/*.md for stale .md cross-references (closes #1075)
	@$(PYTHON) scripts/docs-lint.py $(if $(VERBOSE),--verbose,)

.PHONY: check-adr-status
check-adr-status: ## Validate ADR Status/version-line consistency (closes #1501)
	@$(PYTHON) scripts/check-adr-status.py $(if $(VERBOSE),--verbose,)

.PHONY: check-doc-snippets
check-doc-snippets: ## Smoke-check fenced Python doc snippets + Django/JS-size claims (closes #1500)
	@$(PYTHON) scripts/check-doc-snippets.py $(if $(VERBOSE),--verbose,)

.PHONY: template-backend-lists
template-backend-lists: ## Regenerate docs/TEMPLATE_BACKEND.md's supported/unsupported tag+filter lists from the engine (closes #2533)
	@PYTHONPATH=. $(PYTHON) scripts/generate-template-backend-lists.py --write

.PHONY: interactive-reference
interactive-reference: ## Regenerate the interactive-components reference tables in docs/website/api-reference/components.md (ADR-034)
	@PYTHONPATH=python:. $(PYTHON) scripts/generate-interactive-reference.py --write

.PHONY: check-interactive-reference
check-interactive-reference: ## Fail when the interactive-components reference differs from the components' contracts (ADR-034)
	@PYTHONPATH=python:. $(PYTHON) scripts/generate-interactive-reference.py

.PHONY: ai-ui-section
ai-ui-section: ## Regenerate UI building blocks in AI-facing docs (ADR-043 D4)
	@PYTHONPATH=python:. $(PYTHON) scripts/generate-ai-ui-section.py --write

.PHONY: check-ai-ui-section
check-ai-ui-section: ## Check generated UI building blocks in AI-facing docs (ADR-043 D4)
	@PYTHONPATH=python:. $(PYTHON) scripts/generate-ai-ui-section.py

.PHONY: check-template-backend-lists
check-template-backend-lists: ## Fail when docs/TEMPLATE_BACKEND.md's generated lists differ from the engine (closes #2533)
	@PYTHONPATH=. $(PYTHON) scripts/generate-template-backend-lists.py

.PHONY: security-audit-deps
security-audit-deps: ## Run the release audit's dependency gates locally: pip-audit (uv.lock), cargo audit, npm audit --audit-level=high
	@UV_INDEX_URL=https://pypi.org/simple UV_DEFAULT_INDEX=https://pypi.org/simple $(PYTHON) scripts/pip-audit-gate.py
	@cargo audit --deny unsound
	@npm audit --audit-level=high --registry=https://registry.npmjs.org

.PHONY: django-template-suite
django-template-suite: ## Run Django's own template_tests against DjustTemplateBackend (scoreboard, closes #2517)
	@$(PYTHON) scripts/run-django-template-suite.py --parsed-output .django-src/last-run.txt --json .django-src/last-run.json $(if $(VERBOSE),,--quiet)

.PHONY: template-library-parity
template-library-parity: ## Check djust_components/theme_tags, Django engine vs Rust engine, against the parity baseline (#3663)
	@$(PYTHON) scripts/template-library-parity.py

.PHONY: template-library-parity-baseline
template-library-parity-baseline: ## Regenerate scripts/template-library-parity-baseline.csv after parity changed (#3663)
	@$(PYTHON) scripts/template-library-parity.py --write-baseline

.PHONY: template-library-url-sweep
template-library-url-sweep: ## Drive script-capable URLs through every parameter of every djust tag/component, both engines (#3665)
	@$(PYTHON) scripts/template-library-url-sweep.py --components --quick

.PHONY: check-lockfile-versions
check-lockfile-versions: ## Verify Cargo.lock/uv.lock self-entries and the SBOM version match manifests (#1498, #3184)
	@$(PYTHON) scripts/check-lockfile-versions.py $(if $(VERBOSE),--verbose,)

.PHONY: check-bundle-init-order
check-bundle-init-order: ## Static check: declared-late/used-early let/const across bundle concat (closes #1372)
	@node scripts/check-bundle-init-order.mjs

.PHONY: doctor
doctor: ## Dev-environment self-diagnosis: venv/pth/stale-.so/embedded-PyO3/node/hooks/git-config (closes #2061)
	@bash scripts/doctor.sh

.PHONY: gen-vdom-fixtures
gen-vdom-fixtures: ## Regenerate client-faithful VDOM diff fixtures (CI gates freshness — closes #1979)
	@$(PYTHON) scripts/gen_vdom_diff_fixtures.py

.PHONY: test
test: ## Full integration gate: Python + JavaScript + Rust in parallel
	@echo "$(GREEN)Running all tests in parallel...$(NC)"
	@PY_EXIT=0; RS_EXIT=0; JS_EXIT=0; \
	DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/ -n auto -q > /tmp/djust-test-py.log 2>&1 & PY_PID=$$!; \
	PYO3_PYTHON=$(EMBEDDABLE_PYTHON) sh -c "cargo test --workspace --exclude djust_live -q && cargo test -p djust_live --no-default-features -q" > /tmp/djust-test-rs.log 2>&1 & RS_PID=$$!; \
	npm test > /tmp/djust-test-js.log 2>&1 & JS_PID=$$!; \
	wait $$PY_PID || PY_EXIT=$$?; \
	wait $$RS_PID || RS_EXIT=$$?; \
	wait $$JS_PID || JS_EXIT=$$?; \
	echo ""; \
	echo "$(GREEN)Python tests:$(NC)"; tail -3 /tmp/djust-test-py.log; \
	echo "$(GREEN)Rust tests:$(NC)"; tail -3 /tmp/djust-test-rs.log; \
	echo "$(GREEN)JavaScript tests:$(NC)"; tail -5 /tmp/djust-test-js.log; \
	if [ $$PY_EXIT -ne 0 ] || [ $$RS_EXIT -ne 0 ] || [ $$JS_EXIT -ne 0 ]; then \
		echo ""; \
		echo "$(RED)Some tests failed (Python=$$PY_EXIT, Rust=$$RS_EXIT, JS=$$JS_EXIT)$(NC)"; \
		[ $$PY_EXIT -ne 0 ] && echo "$(YELLOW)Full Python output:$(NC) cat /tmp/djust-test-py.log"; \
		[ $$RS_EXIT -ne 0 ] && echo "$(YELLOW)Full Rust output:$(NC) cat /tmp/djust-test-rs.log"; \
		[ $$JS_EXIT -ne 0 ] && echo "$(YELLOW)Full JS output:$(NC) cat /tmp/djust-test-js.log"; \
		exit 1; \
	fi; \
	echo ""; echo "$(GREEN)All tests passed!$(NC)"

.PHONY: test-sequential
test-sequential: test-python test-js test-rust ## Run all tests sequentially (fallback)

# The same selector/fallback wrapper as the Python pre-push hook. This target
# is an edit-loop convenience, never a replacement for test/CI/release gates.
.PHONY: flow-metrics
flow-metrics: ## Time per PR / issue against budgets (DAYS=3; CHECK=1 exits non-zero on a breach)
	@$(PYTHON) scripts/flow-metrics.py --days $(or $(DAYS),3) $(if $(CHECK),--check,)

.PHONY: gate-off-batch
gate-off-batch: ## Batch gate-off: SPEC=mutations.json [ARGS="--jobs 2 --survivors-only"]; one full run per batch, attributed by failure text (#3905)
	@test -n "$(SPEC)" || { echo "usage: make gate-off-batch SPEC=mutations.json [ARGS='--jobs 2']"; exit 2; }
	@$(PYTHON) scripts/gate_off_batch.py $(SPEC) $(ARGS)

.PHONY: test-selected
test-selected: ## Run affected Python tests (FROM/TO optional; unknown/shared changes run full)
	@PRE_COMMIT_FROM_REF='$(FROM)' PRE_COMMIT_TO_REF='$(TO)' bash scripts/pre-push-pytest.sh

.PHONY: test-fast
test-fast: ## Python fast tier: everything except `slow` (>1s in .test_durations, tests/slow_tier.py) and `nightly`
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/ -n auto --dist loadfile -q -m "not slow and not nightly" --benchmark-disable

# The early tier (tests/early_tier.py): every promotion-ledger entry (tests/promotion-ledger.json,
# tests that failed late), every `pr_tier` test, and the pins the path rules select for this
# branch's change (diff against origin/main plus the working tree). The local quick check before
# handing work over; PR CI runs the same set inside its fast tier.
.PHONY: test-early
test-early: ## The early tier: promotion-ledger entries + pr_tier tests + the path-rule pins this change selects
	@files=$$($(PYTHON) scripts/promotion_ledger.py early-files) || exit $$?; \
	DJUST_FULL_LOCAL=1 DJUST_SWEEP_SAMPLE=1 PYTHONPATH=. $(PYTHON) -m pytest $$files --early-only -n 2 --dist loadfile -q -m "not nightly" --benchmark-disable

.PHONY: test-integration
test-integration: test ## Run the unchanged full integration gate before declaring a milestone ready

.PHONY: test-rust
test-rust: ## Run Rust tests
	@echo "$(GREEN)Running Rust tests...$(NC)"
	@echo "$(YELLOW)Phase 1: workspace excluding djust_live (cdylib link constraint)$(NC)"
	@PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo test --workspace --exclude djust_live
	@echo "$(YELLOW)Phase 2: djust_live with --no-default-features (libpython static link, #1543)$(NC)"
	@PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo test -p djust_live --no-default-features
	@$(MAKE) --no-print-directory check-no-default-features

.PHONY: check-no-default-features
check-no-default-features: ## Build + test djust_templates without the liveview feature (the plain engine, #2519)
	@echo "$(YELLOW)Phase 3: djust_templates without the liveview feature (#2519)$(NC)"
	@PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo check -p djust_templates --no-default-features
	@if PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo tree -p djust_templates --no-default-features -e normal --depth 1 | grep -E 'djust_(vdom|components)'; then \
		echo "$(RED)djust_vdom / djust_components still in the no-default-features graph — 'optional = true' lost?$(NC)"; exit 1; \
	fi
	@PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo test -p djust_templates --no-default-features
	@echo "$(YELLOW)Phase 4: djust_vdom without the python feature (no PyO3 in the graph)$(NC)"
	@if cargo tree -p djust_vdom --no-default-features -e normal | grep -E 'pyo3|djust_core'; then \
		echo "$(RED)PyO3 or djust_core is in djust_vdom's no-default-features graph — the Python-free build is broken$(NC)"; exit 1; \
	fi
	@cargo test -p djust_vdom --no-default-features

.PHONY: test-python
test-python: ## Run Python tests
	@echo "$(GREEN)Running Python tests...$(NC)"
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/

.PHONY: test-security
test-security: ## Run security, XSS, auth and CSRF test files across all Python test roots
	@set -- $$(find tests python/tests python/djust/tests -type f -name 'test_*.py' \( -name '*security*' -o -name '*xss*' -o -name '*auth*' -o -name '*csrf*' \) | LC_ALL=C sort); \
	if [ "$$#" -eq 0 ]; then echo "No security test files found" >&2; exit 1; fi; \
	PYTHONPATH=python:. $(PYTHON) -m pytest "$$@"

.PHONY: test-python-parallel
test-python-parallel: ## Run Python tests in parallel (requires pytest-xdist)
	@echo "$(GREEN)Running Python tests in parallel...$(NC)"
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/ -n auto

.PHONY: test-nightly
test-nightly: ## Run nightly/exhaustive differential tests (-m nightly)
	@echo "$(GREEN)Running nightly differential tests...$(NC)"
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/ -m nightly

# The exhaustive security sweeps (#4074): CI samples them before merge and runs every unit in
# the nightly main-health suite. `make test-sweeps` re-runs the sample (SEED=<printed seed>,
# CHANGED=<paths> reproduce a CI one); `make test-sweeps-full` runs every unit (about 70 min of
# recorded runner time serially; the xdist workers split it by file).
SWEEP_TEST_FILES = python/djust/tests/test_marked_safe_attribute_sweep_3898.py python/tests/test_safe_markup_audit_3774.py python/tests/test_safe_markup_guard_3820.py python/tests/test_sweep_tiers_4074.py

.PHONY: test-sweeps
test-sweeps: ## The exhaustive security sweeps as PR CI runs them: a seeded sample (SEED=, CHANGED= optional)
	@DJUST_SWEEP_SAMPLE=1 DJUST_SWEEP_SEED='$(SEED)' $(if $(CHANGED),DJUST_SWEEP_CHANGED='$(CHANGED)') PYTHONPATH=. $(PYTHON) -m pytest $(SWEEP_TEST_FILES) -n 2 --dist loadfile -q

.PHONY: test-sweeps-full
test-sweeps-full: ## The exhaustive security sweeps in full, every unit (the nightly tier)
	@DJUST_SWEEP_SAMPLE=0 PYTHONPATH=. $(PYTHON) -m pytest $(SWEEP_TEST_FILES) -n 2 --dist loadfile -q

# The whole-tree meta tests: gates that read every test file (or the shard and
# parity configuration built from them), so they pass on a PR's own tree and can
# fail on the merge of two PRs (#3757; main went red on a54278ebd after a
# hand-picked list left tests/test_git_env_guard_3179.py out). This is the ONE
# place the list lives. tests/test_merge_gates_3757.py derives the tree scanners
# from the test files and fails when one is neither listed here nor excluded, with
# a reason, in that module. Run it on a scratch merge of the PR with main, before
# merging (CLAUDE.md, "merge").
MERGE_GATES := \
	tests/test_changelog_fragment_references.py \
	tests/test_ci_python_test_shards.py \
	tests/test_corpus_shards.py \
	tests/test_git_env_guard_3179.py \
	tests/integration/multinode/test_survival_table.py \
	tests/test_merge_gates_3757.py \
	tests/test_promotion_ledger.py \
	tests/test_reset_fixture_hygiene_2234.py \
	python/djust/tests/test_communicator_timeouts_ratchet_3709.py \
	python/djust/tests/test_marked_safe_attribute_sweep_3898.py \
	python/djust/tests/test_no_absolute_time_bounds_3711.py \
	python/tests/test_no_override_settings_with_fixture_3728.py \
	python/tests/test_no_reported_crash_signals_2701.py \
	python/tests/test_sweep_tiers_4074.py \
	python/tests/test_safe_markup_gate_3848.py \
	python/tests/test_template_library_parity_3663.py \
	python/tests/test_user_rows_do_not_leak_between_tests.py

.PHONY: merge-gates
merge-gates: ## Run the whole-tree meta tests (run on a scratch merge of a PR with main before merging; #3757)
	@DJUST_FULL_LOCAL=1 PYTHONPATH=python:. $(PYTHON) -m pytest $(MERGE_GATES) -q -p no:cacheprovider --durations=5

.PHONY: test-harness
test-harness: ## Validate and time doctor scenarios and CI shard collection
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest python/djust/tests/test_make_doctor_2061.py \
		tests/test_ci_python_test_shards.py tests/test_collect_test_shards.py \
		tests/test_corpus_shards.py tests/test_corpus_shards_url_sweep_3781.py -q --durations=10

# CI runs python-tests as eight pytest-split shards balanced by the durations
# recorded in .test_durations (committed). pytest-split falls back to
# splitting by test COUNT when an entry is missing, so a stale file only
# unbalances the shards — it never drops a test. Refresh it when the suite
# grows or shifts by more than ~10% (see CONTRIBUTING.md "CI shards"). One
# full run of the same three roots CI uses; --clean-durations drops entries
# for tests that no longer exist.
.PHONY: test-durations
test-durations: ## Regenerate .test_durations for the CI pytest-split shards (one full suite run)
	@echo "$(GREEN)Recording per-test durations into .test_durations (full suite, ~7-10 min)...$(NC)"
	@$(PYTHON) -c "import pytest_split" 2>/dev/null || { echo "$(YELLOW)pytest-split missing — install the [dev] extra$(NC)"; exit 1; }
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/ -n auto -q \
		--store-durations --clean-durations --durations-path .test_durations
	@echo "$(YELLOW)NOTE: these are THIS machine's times. CI balances on the runner's —$(NC)"
	@echo "$(YELLOW)prefer 'make test-durations-from-ci RUN=<id>' (#2584).$(NC)"

# Rebuild .test_durations from a CI run's shard artifacts (#2584).
#
# The committed file decides how CI deals its shards, so it has to be measured
# on the runner: recorded locally, the py3.12 shards took 182/235/584/204s of
# pytest against 280/278/328/193s recorded — per-shard factors of 2.6x to 7.1x,
# so no local run can balance this runner. Every python-tests shard uploads
# what it measured; this unions them.
#
# RUN defaults to the newest completed test.yml run on main.
RUN ?=
.PHONY: test-durations-from-ci
test-durations-from-ci: ## Rebuild .test_durations from a CI run's shard artifacts (RUN=<id>)
	@command -v gh >/dev/null || { echo "$(RED)gh CLI not on PATH$(NC)"; exit 1; }
	@RUN_ID="$(RUN)"; \
	if [ -z "$$RUN_ID" ]; then \
		RUN_ID=$$(gh run list --workflow=test.yml --branch=main --status=success \
			--limit 1 --json databaseId --jq '.[0].databaseId'); \
		echo "$(GREEN)Using the newest successful main run: $$RUN_ID$(NC)"; \
	fi; \
	TMP=$$(mktemp -d) || exit 1; \
	trap 'rm -rf "$$TMP"' EXIT; \
	gh run download "$$RUN_ID" --pattern 'test-durations-shard-*' --dir "$$TMP" || { \
		echo "$(RED)No test-durations-shard-* artifacts on run $$RUN_ID.$(NC)"; \
		echo "$(YELLOW)Artifacts expire; pick a newer run.$(NC)"; exit 1; }; \
	$(PYTHON) scripts/merge-test-durations.py -o .test_durations \
		"$$TMP"/test-durations-shard-*/.test_durations || exit 1; \
	echo "$(GREEN)Wrote .test_durations from run $$RUN_ID — commit it.$(NC)"

# Regenerate .test_collected_floor from a real collection (#2746).
#
# CI runs pytest with DJUST_COLLECTED_FLOOR=1, and tests/lost_items_guard.py
# then fails any run that collects fewer items than this file says. The number
# is written by the guard itself from what it counted — derived, never
# hand-typed (#2727) — over the same three roots CI uses. Adding tests never
# trips the floor; a PR that removes tests re-runs this and commits the result.
.PHONY: test-collected-floor
test-collected-floor: ## Regenerate .test_collected_floor from a real collection (#2746)
	@PYTHONPATH=. DJUST_COLLECTED_FLOOR_WRITE=.test_collected_floor $(PYTHON) -m pytest \
		tests/ python/tests/ python/djust/tests/ --collect-only -q -p no:cacheprovider \
		| tail -2
	@echo "$(GREEN)Wrote .test_collected_floor — commit it.$(NC)"

# Run one CI shard exactly as the workflow does (default: shard 1 of 8).
# `make test-shard GROUP=3` for another shard.
GROUP ?= 1
.PHONY: test-shard
test-shard: ## Run one of the 8 CI pytest-split shards locally (GROUP=N)
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/ -n auto \
		--splits 8 --group $(GROUP) --splitting-algorithm least_duration \
		--durations-path .test_durations

.PHONY: test-js
test-js: ## Run JavaScript tests
	@echo "$(GREEN)Running JavaScript tests...$(NC)"
	@npm test

.PHONY: test-vdom
test-vdom: ## Run VDOM patching tests
	@echo "$(GREEN)Running VDOM patching tests...$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest python/tests/test_vdom_patching_wrapper.py -v

.PHONY: test-liveview
test-liveview: ## Run LiveView core tests
	@echo "$(GREEN)Running LiveView tests...$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest tests/unit/test_live_view.py -v

.PHONY: test-playwright
test-playwright: ## Run Playwright browser automation tests (manual, requires server running)
	@echo "$(YELLOW)Running Playwright tests (requires 'make start' in another terminal)...$(NC)"
	@echo "$(YELLOW)Note: These are manual tests not included in CI$(NC)"
	@$(PYTHON) tests/playwright/test_loading_attribute.py
	@$(PYTHON) tests/playwright/test_cache_decorator.py
	@$(PYTHON) tests/playwright/test_draft_mode.py
	@echo "$(GREEN)Playwright tests completed$(NC)"

.PHONY: check-test-coverage
check-test-coverage: ## Verify all test directories are collected by CI
	@PYTHONPATH=. $(PYTHON) scripts/check-test-coverage.py

.PHONY: lint
lint: ## Run linters
	@echo "$(GREEN)Running linters...$(NC)"
	@uv run ruff check python/
	@PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo clippy -- -W clippy::all -D clippy::correctness -D clippy::suspicious

.PHONY: lint-ci
lint-ci: ## Run linters in CI mode (warnings as errors)
	@echo "$(GREEN)Running linters in CI mode (strict)...$(NC)"
	@uv run ruff check python/
	@cargo clippy -- -D warnings

.PHONY: typecheck
typecheck: ## Run mypy type-checking (lenient global + strict islands; see ADR-023)
	@echo "$(GREEN)Type-checking python/djust with mypy...$(NC)"
	@$(PYTHON) -m mypy python/djust

.PHONY: format
format: ## Format code
	@echo "$(GREEN)Formatting code...$(NC)"
	@uv run ruff format python/
	@cargo fmt

.PHONY: pre-commit
pre-commit: ## Run pre-commit hooks on all files
	@echo "$(GREEN)Running pre-commit hooks...$(NC)"
	@uvx pre-commit run --all-files

.PHONY: commit
commit: ## Commit staged files with auto-restage on pre-commit reformat (closes #1464). Usage: make commit MSG="feat: ..."
	@if [ -z "$(MSG)" ]; then echo "$(RED)Usage: make commit MSG=\"feat: your message\"$(NC)"; exit 1; fi
	@scripts/git-commit-with-precommit.sh -m "$(MSG)"

.PHONY: pre-commit-install
pre-commit-install: ## Install pre-commit hooks (run once after clone)
	@echo "$(GREEN)Installing pre-commit hooks...$(NC)"
	@uvx pre-commit install
	@uvx pre-commit install --hook-type pre-push
	@echo "$(GREEN)Pre-commit hooks installed! They will run automatically on git commit.$(NC)"
	@echo "$(GREEN)Pre-push hooks installed! Tests will run before git push.$(NC)"

.PHONY: check
check: lint typecheck check-bundle-init-order test ## Run linters, type-check, and tests

.PHONY: check-changelog
check-changelog: ## Validate CHANGELOG test-count claims against actual tests (closes #908)
	@$(PYTHON) scripts/check-changelog-test-counts.py
	@$(PYTHON) scripts/changelog-fragments.py check

.PHONY: generated-docs
generated-docs: ## Regenerate the system-check and removed-name doc tables from docs/checks/ and docs/removed/ (#4080)
	@$(PYTHON) scripts/system-check-docs.py write
	@$(PYTHON) scripts/removed-names-docs.py write

.PHONY: check-generated-docs
check-generated-docs: ## Fail if a generated doc region differs from docs/checks/ or docs/removed/ (#4080)
	@$(PYTHON) scripts/system-check-docs.py check
	@$(PYTHON) scripts/removed-names-docs.py check

.PHONY: new-check-id
new-check-id: ## Print the next free system-check ID: make new-check-id FAMILY=V (or C3, audio.W) (#4080)
	@test -n "$(FAMILY)" || { echo "usage: make new-check-id FAMILY=V"; exit 2; }
	@$(PYTHON) scripts/system-check-docs.py next-id $(FAMILY)

.PHONY: changelog-preview
changelog-preview: ## Print [Unreleased] as it would read with changelog.d/ fragments folded in
	@$(PYTHON) scripts/changelog-fragments.py preview

.PHONY: changelog-compile
changelog-compile: ## Fold changelog.d/ fragments into CHANGELOG.md [Unreleased] and delete them (release cut only)
	@$(PYTHON) scripts/changelog-fragments.py compile

.PHONY: ci-mirror
ci-mirror: ## Mirror exact CI pytest invocations locally — catches coverage/xdist surprises pre-push (closes #960)
	@echo "$(GREEN)ci-mirror: running the exact CI pytest commands from .github/workflows/test.yml$(NC)"
	@echo "$(YELLOW)Ensuring xdist + pytest-cov (CI installs these just-in-time in step 1/2 and step 2/2)$(NC)"
	@$(PYTHON) -c "import xdist, pytest_cov" 2>/dev/null || uv pip install pytest-xdist pytest-cov
	@echo ""
	@echo "$(YELLOW)Step 1/2: full parallel Python suite (pytest-xdist)$(NC)"
	@DJUST_FULL_LOCAL=1 PYTHONPATH=. $(PYTHON) -m pytest tests/ python/tests/ python/djust/tests/ -v -n auto
	@echo ""
	@echo "$(YELLOW)Step 2/2: security-tests with coverage (--cov-fail-under=75)$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest \
		tests/unit/test_security_*.py \
		tests/unit/test_upload_writer.py \
		python/tests/test_security*.py \
		-v \
		--cov=djust.security \
		--cov=djust.uploads \
		--cov=djust.validation \
		--cov-report=term-missing \
		--cov-report=json:coverage-security.json \
		--cov-fail-under=75
	@echo ""
	@echo "$(GREEN)ci-mirror: all CI pytest invocations passed locally$(NC)"

##@ Benchmarks

.PHONY: benchmark
benchmark: benchmark-rust benchmark-python ## Run all benchmarks

.PHONY: benchmark-rust
benchmark-rust: ## Run Rust benchmarks (Criterion)
	@echo "$(GREEN)Running Rust benchmarks...$(NC)"
	@echo "$(YELLOW)Note: This may take several minutes$(NC)"
	@PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo bench --workspace --exclude djust_live 2>&1 | tee benchmark-rust.log
	@PYO3_PYTHON=$(EMBEDDABLE_PYTHON) cargo bench -p djust_live --no-default-features 2>&1 | tee -a benchmark-rust.log
	@echo "$(GREEN)Rust benchmark results saved to benchmark-rust.log$(NC)"
	@echo "$(YELLOW)HTML reports available in target/criterion/$(NC)"

.PHONY: benchmark-python
benchmark-python: ## Run Python benchmarks (pytest-benchmark); see benchmark-model for the #2532 five-bucket table
	@echo "$(GREEN)Running Python benchmarks...$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest tests/benchmarks/ -v --benchmark-only --benchmark-autosave

.PHONY: benchmark-python-compare
benchmark-python-compare: ## Compare Python benchmarks against saved baseline
	@echo "$(GREEN)Comparing Python benchmarks against baseline...$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest tests/benchmarks/ -v --benchmark-compare

.PHONY: benchmark-quick
benchmark-quick: ## Run quick benchmarks (minimal iterations)
	@echo "$(GREEN)Running quick Python benchmarks...$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest tests/benchmarks/ -v --benchmark-only \
		--benchmark-min-rounds=3 \
		--benchmark-warmup=off \
		--benchmark-disable-gc

.PHONY: benchmark-e2e
benchmark-e2e: ## Run end-to-end LiveView benchmarks
	@echo "$(GREEN)Running end-to-end benchmarks...$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest tests/benchmarks/test_e2e.py -v --benchmark-only \
		--benchmark-min-rounds=5

.PHONY: benchmark-model
benchmark-model: ## Model-backed render benchmark — the five-bucket boundary profile (#2532); needs a RELEASE build
	@echo "$(GREEN)Running the model-backed render benchmark (serial; release build required)...$(NC)"
	@PYTHONPATH=. $(PYTHON) -m pytest tests/benchmarks/test_model_backed_render_2532.py -q \
		--benchmark-only -p no:cacheprovider

.PHONY: benchmark-turn
benchmark-turn: ## Complete event turns, explicit exposure with and without the save, 3 shapes (#3997); needs a RELEASE build. ROUNDS=40
	@echo "$(GREEN)Running the explicit-exposure turn benchmark (serial; release build required)...$(NC)"
	@DJUST_TURN_BENCH_ROUNDS=$${ROUNDS:-40} PYTHONPATH=. nice -n 10 $(PYTHON) -m pytest \
		tests/benchmarks/test_explicit_turn_cost_3997.py -q -s -p no:cacheprovider

.PHONY: benchmark-transports
benchmark-transports: ## Complete turns over WS, SSE and HTTP: 5 workloads, save/nosave, RTT 0/20/100/250 ms (#3657); RELEASE build. ROUNDS=40 JSON=out.json COMPARE=docs/performance/turn-transports-baseline.json
	@echo "$(GREEN)Running the transport turn benchmark (serial; release build required)...$(NC)"
	@PYTHONPATH=python nice -n 10 $(PYTHON) scripts/bench_turn_transports.py --rounds $${ROUNDS:-40} \
		$${JSON:+--json $$JSON} $${COMPARE:+--compare $$COMPARE}

.PHONY: benchmark-client-turns
benchmark-client-turns: ## Browser side of a turn, same 5 workloads: input-to-send, apply, long tasks over WS, HTTP and the HTTP whole page (#4314); needs Playwright + Chromium. TURNS=30 JSON=out.json
	@echo "$(GREEN)Running the browser turn benchmark (headless Chromium; release build required)...$(NC)"
	@PYTHONPATH=python nice -n 10 $(PYTHON) scripts/bench_client_turns.py --turns $${TURNS:-30} \
		$${JSON:+--json $$JSON}

.PHONY: benchmark-components
benchmark-components: ## Each layer on its own: component tags, Python components, Rust render, VDOM diff, page GET + mount, one-change turns; RELEASE build. ROUNDS=30 SUITES=page,turn CASES=includes JSON=out.json COMPARE=old.json PROFILE=dir PYSPY=dir STATE_STORE=path SAVE_INTERVAL=0
	@echo "$(GREEN)Running the component benchmark (serial; release build required)...$(NC)"
	@PYTHONPATH=python nice -n 10 $(PYTHON) scripts/bench_components.py --rounds $${ROUNDS:-30} \
		$${SUITES:+--suites $$SUITES} $${CASES:+--cases $$CASES} $${JSON:+--json $$JSON} \
		$${COMPARE:+--compare $$COMPARE} $${PROFILE:+--profile $$PROFILE} $${PYSPY:+--pyspy $$PYSPY} \
		$${STATE_STORE:+--state-store $$STATE_STORE} $${SAVE_INTERVAL:+--save-interval $$SAVE_INTERVAL}

##@ Database

.PHONY: demo-tests
demo-tests: ## Run the demo project's own tests (rentals views, rentals and shared components); CI's demo-checks job runs it
	@cd examples/demo_project && PYTHONPATH=../..:../../python $(PYTHON) -m pytest -p no:cacheprovider -o addopts= \
		--rootdir=. --ds=demo_project.settings djust_rentals/tests djust_rentals/components/tests djust_shared/tests.py -q

.PHONY: migrate
migrate: ## Run Django migrations
	@echo "$(GREEN)Running migrations...$(NC)"
	@cd examples/demo_project && uv run python manage.py migrate

.PHONY: migrations
migrations: ## Create new Django migrations
	@echo "$(GREEN)Creating migrations...$(NC)"
	@cd examples/demo_project && uv run python manage.py makemigrations

.PHONY: db-reset
db-reset: ## Reset database (WARNING: destroys all data)
	@echo "$(RED)WARNING: This will destroy all data!$(NC)"
	@read -p "Are you sure? [y/N] " -n 1 -r; \
	echo; \
	if [[ $$REPLY =~ ^[Yy]$$ ]]; then \
		rm -f examples/demo_project/db.sqlite3; \
		$(MAKE) migrate; \
	fi

##@ Cleaning

.PHONY: clean
clean: ## Remove build artifacts
	@echo "$(YELLOW)Cleaning build artifacts...$(NC)"
	@find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@find . -type f -name '*.pyc' -delete 2>/dev/null || true
	@find . -type d -name "*.egg-info" -exec rm -rf {} + 2>/dev/null || true
	@rm -rf build/ dist/ target/ .pytest_cache/ .ruff_cache/ 2>/dev/null || true
	@rm -f examples/demo_project/server.log examples/demo_project/server.pid 2>/dev/null || true
	@echo "$(GREEN)Clean complete!$(NC)"

.PHONY: clean-all
clean-all: clean ## Remove all generated files including venv
	@echo "$(YELLOW)Removing virtual environment...$(NC)"
	@rm -rf .venv
	@echo "$(GREEN)Deep clean complete!$(NC)"

##@ Deployment

.PHONY: docker-build
docker-build: ## Build and push Docker image to ghcr.io
	@echo "$(GREEN)Building and pushing Docker image...$(NC)"
	@./k8s/build.sh

.PHONY: k8s-deploy
k8s-deploy: ## Deploy to Kubernetes cluster
	@echo "$(GREEN)Deploying to Kubernetes...$(NC)"
	@./k8s/deploy.sh

.PHONY: deploy
deploy: docker-build k8s-deploy ## Build Docker image and deploy to Kubernetes

.PHONY: k8s-status
k8s-status: ## Check Kubernetes deployment status
	@echo "$(BLUE)Kubernetes Deployment Status$(NC)"
	@kubectl get pods,svc,ingress -n djust
	@echo ""
	@echo "$(BLUE)Certificate Status$(NC)"
	@kubectl get certificate -n djust

.PHONY: k8s-logs
k8s-logs: ## View Kubernetes pod logs
	@kubectl logs -f deployment/djust-live -n djust

.PHONY: k8s-restart
k8s-restart: ## Restart Kubernetes deployment
	@kubectl rollout restart deployment/djust-live -n djust

##@ Developer Tools

.PHONY: stats
stats: ## Show state backend statistics
	@cd examples/demo_project && uv run python -m djust stats

.PHONY: health
health: ## Run health checks on djust backends
	@cd examples/demo_project && uv run python -m djust health

.PHONY: profile
profile: ## Run the v0.6.0 request-path profiling harness (artifacts/profile-<ts>.txt)
	@echo "$(GREEN)Running request-path profile...$(NC)"
	@mkdir -p artifacts
	@$(PYTHON) scripts/profile-request-path.py

.PHONY: profile-stats
profile-stats: ## Show runtime profiling statistics (legacy)
	@cd examples/demo_project && uv run python -m djust profile

.PHONY: profile-verbose
profile-verbose: ## Show detailed runtime profiling statistics (legacy)
	@cd examples/demo_project && uv run python -m djust profile -v

.PHONY: analyze
analyze: ## Analyze LiveView templates for optimization opportunities
	@echo "$(BLUE)Analyzing LiveView templates...$(NC)"
	@cd examples/demo_project && uv run python -m djust analyze .

.PHONY: clear-cache
clear-cache: ## Clear state backend caches (prompts for confirmation)
	@cd examples/demo_project && uv run python -m djust clear

.PHONY: clear-cache-force
clear-cache-force: ## Force clear all state backend caches (no confirmation)
	@cd examples/demo_project && uv run python -m djust clear --force --all

##@ Utilities

.PHONY: shell
shell: ## Open Django shell
	@cd examples/demo_project && uv run python manage.py shell

.PHONY: urls
urls: ## Show all URL patterns
	@cd examples/demo_project && uv run python manage.py show_urls 2>/dev/null || uv run python manage.py shell -c "from django.urls import get_resolver; print('\\n'.join(str(p) for p in get_resolver().url_patterns))"

.PHONY: open
open: ## Open the application in browser
	@if lsof -ti:$(PORT) > /dev/null 2>&1; then \
		open http://localhost:$(PORT); \
	else \
		echo "$(RED)Server is not running. Start it with 'make start'$(NC)"; \
	fi

.PHONY: info
info: ## Show project information
	@echo "$(BLUE)djust - Project Information$(NC)"
	@echo "Server URL:    http://localhost:$(PORT)"
	@echo "Python:        $$(uv run python --version)"
	@echo "Rust:          $$(rustc --version)"
	@echo "Django:        $$(uv run python -c 'import django; print(django.get_version())')"
	@echo ""
	@echo "$(BLUE)Useful URLs:$(NC)"
	@echo "  Home:              http://localhost:$(PORT)/"
	@echo "  Forms:             http://localhost:$(PORT)/forms/"
	@echo "  Framework Compare: http://localhost:$(PORT)/forms/auto/compare/"
	@echo ""
	@echo "$(BLUE)CLI Commands:$(NC)"
	@echo "  djust stats          Show state backend statistics"
	@echo "  djust health         Run health checks"
	@echo "  djust profile        Show profiling statistics"
	@echo "  djust analyze <path> Analyze templates for optimization"
	@echo "  djust clear          Clear state backend caches"

##@ Versioning & Releases

.PHONY: version
version: ## Bump version and regenerate python/djust/djust.cdx.json (usage: make version VERSION=0.2.0a1)
ifndef VERSION
	@echo "$(RED)ERROR: VERSION not specified$(NC)"
	@echo "Usage: make version VERSION=0.2.0a1"
	@exit 1
endif
	@echo "$(GREEN)Bumping version to $(VERSION)...$(NC)"
	@# Update pyproject.toml (portable sed - works on both macOS and Linux)
	@sed 's/^version = ".*"/version = "$(VERSION)"/' pyproject.toml > pyproject.toml.tmp && mv pyproject.toml.tmp pyproject.toml
	@# Convert Python version to Cargo version (0.2.0a1 -> 0.2.0-alpha.1, 2.0.0.dev0 -> 2.0.0-dev.0)
	@CARGO_VERSION=$$(echo "$(VERSION)" | sed 's/\.dev/-dev./; s/a/-alpha./; s/b/-beta./; s/rc/-rc./'); \
	sed 's/^version = ".*"/version = "'$$CARGO_VERSION'"/' Cargo.toml > Cargo.toml.tmp && mv Cargo.toml.tmp Cargo.toml
	@# Update __version__ in Python source files
	@sed 's/^__version__ = ".*"/__version__ = "$(VERSION)"/' python/djust/__init__.py > python/djust/__init__.py.tmp && mv python/djust/__init__.py.tmp python/djust/__init__.py
	@sed 's/^__version__ = ".*"/__version__ = "$(VERSION)"/' python/djust/components/__init__.py > python/djust/components/__init__.py.tmp && mv python/djust/components/__init__.py.tmp python/djust/components/__init__.py
	@# Keep docs/website/releases/2.0.md's current-RC stamp in sync on 2.0.0 pre-releases (#4517)
	@case "$(VERSION)" in 2.0.0a*|2.0.0b*|2.0.0rc*) \
		if [ -f docs/website/releases/2.0.md ]; then \
			sed -E 's/2\.0\.0(a|b|rc)[0-9]+/$(VERSION)/g' docs/website/releases/2.0.md > docs/website/releases/2.0.md.tmp && mv docs/website/releases/2.0.md.tmp docs/website/releases/2.0.md; \
		fi ;; \
	esac
	@echo "$(GREEN)Updated versions:$(NC)"
	@echo "  pyproject.toml: $(VERSION)"
	@grep 'version = ' Cargo.toml | head -1
	@# Refresh lockfile self-entries so uv.lock/Cargo.lock match the new
	@# manifest versions (closes #1498 — `make version` previously left
	@# the editable `djust` self-entry in uv.lock pinned at the old version).
	@echo "$(GREEN)Refreshing lockfile self-entries...$(NC)"
	@uv lock
	@cargo update --workspace --offline 2>/dev/null || cargo update --workspace
	@# The distribution SBOM's root version comes from pyproject.toml (ADR-040).
	@echo "$(GREEN)Regenerating python/djust/djust.cdx.json...$(NC)"
	@PYTHONPATH=python/djust $(PYTHON) -m assets.sbom --distribution
	@# The HTTP-fallback replay fixture records rendered pages, which carry the
	@# version in their static URLs: a bump leaves it stale (2.0.0rc7 main was red).
	@echo "$(GREEN)Regenerating tests/js/fixtures/http_fallback_replay_4108.json...$(NC)"
	@DJUST_WRITE_HTTP_FALLBACK_FIXTURE=1 $(PYTHON) -m pytest -q -p no:cacheprovider \
		python/djust/tests/test_http_fallback_differential_4108.py::test_committed_fixture_is_current
	@echo "$(YELLOW)Don't forget to update CHANGELOG.md!$(NC)"
	@echo "$(YELLOW)Commit uv.lock + Cargo.lock + python/djust/djust.cdx.json + tests/js/fixtures/http_fallback_replay_4108.json alongside the manifest bump.$(NC)"

.PHONY: version-check
version-check: ## Check current version in all files
	@echo "$(BLUE)Current versions:$(NC)"
	@echo "  pyproject.toml: $$(grep '^version = ' pyproject.toml | head -1)"
	@echo "  Cargo.toml:     $$(grep '^version = ' Cargo.toml | head -1)"
	@echo "  __init__.py:    $$(grep '^__version__' python/djust/__init__.py | head -1)"
	@echo "  components:     $$(grep '^__version__' python/djust/components/__init__.py | head -1)"
	@echo "  uv.lock djust:  $$(grep -A1 '^name = "djust"' uv.lock | grep version)"
	@echo "  Cargo.lock:     $$(grep -A1 '^name = "djust_core"' Cargo.lock | grep version)"

.PHONY: release
release: ## Create and push a release tag (usage: make release VERSION=0.2.0a1)
ifndef VERSION
	@echo "$(RED)ERROR: VERSION not specified$(NC)"
	@echo "Usage: make release VERSION=0.2.0a1"
	@exit 1
endif
	@echo "$(YELLOW)Creating release v$(VERSION)...$(NC)"
	@# Fold changelog.d/ fragments into [Unreleased] FIRST — before the rename to
	@# "## [$(VERSION)]" and before the tag. If this changes anything the tree is
	@# dirty and the clean check below stops the cut: review + commit, then re-run.
	@$(PYTHON) scripts/changelog-fragments.py compile
	@if [ -n "$$(git status --porcelain CHANGELOG.md changelog.d)" ]; then \
		echo "$(RED)ERROR: changelog.d/ fragments were just folded into CHANGELOG.md [Unreleased]. Review the diff, commit it, then re-run make release.$(NC)"; \
		exit 1; \
	fi
	@# Tag only what the release line already contains: main or an X.Y branch,
	@# HEAD pushed to it. A tag on release/* is lost when the PR is squash-merged,
	@# and main's tagged-sections check then goes red (#3149, v1.3.0rc3 / #3131).
	@$(PYTHON) scripts/check-release-tag-target.py
	@# Verify working directory is clean
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "$(RED)ERROR: Working directory not clean$(NC)"; \
		git status --short; \
		exit 1; \
	fi
	@# Verify versions match
	@PY_VERSION=$$(grep '^version = ' pyproject.toml | head -1 | sed 's/version = "//; s/"//'); \
	if [ "$$PY_VERSION" != "$(VERSION)" ]; then \
		echo "$(RED)ERROR: Version mismatch - pyproject.toml has $$PY_VERSION$(NC)"; \
		echo "Run: make version VERSION=$(VERSION)"; \
		exit 1; \
	fi
	@# Verify the target version has a CHANGELOG section BEFORE tagging (#2854).
	@# The [Unreleased] -> [$(VERSION)] rename is a manual step, and v1.1.3 was
	@# tagged + pushed to PyPI with no section and its fragment still unfolded.
	@# The pre-commit hook cannot catch this: at the version-bump commit the
	@# v$(VERSION) tag does not exist yet, so only the release path knows the
	@# target and runs at the point the defect is introduced.
	@if ! grep -q "^## \[$(VERSION)\]" CHANGELOG.md; then \
		echo "$(RED)ERROR: CHANGELOG.md has no '## [$(VERSION)]' section. Fold changelog.d/ fragments, rename '[Unreleased]' -> '[$(VERSION)]', commit, then re-run make release (v1.1.3 shipped without a section — #2854).$(NC)"; \
		exit 1; \
	fi
	@# Verify lockfile self-entries are in sync (closes #1498)
	@$(PYTHON) scripts/check-lockfile-versions.py || \
		{ echo "$(RED)ERROR: lockfile self-entries or SBOM version stale — run 'make version VERSION=$(VERSION)'$(NC)"; exit 1; }
	@# Verify this version hasn't already been released, locally or on origin (v1.1.0rc4 incident, retro v1.1.0rc5)
	@if git rev-parse "v$(VERSION)" >/dev/null 2>&1; then \
		echo "$(RED)ERROR: tag v$(VERSION) already exists LOCALLY — this version was likely already released. Verify branch/tag topology before proceeding.$(NC)"; \
		exit 1; \
	fi
	@if git ls-remote --tags origin "refs/tags/v$(VERSION)" 2>/dev/null | grep -q .; then \
		echo "$(RED)ERROR: tag v$(VERSION) already exists on origin — this version was likely already released from a different branch. Verify branch/tag topology before proceeding.$(NC)"; \
		exit 1; \
	fi
	@# Create and push tag
	@git tag -a v$(VERSION) -m "Release v$(VERSION)"
	@git push origin v$(VERSION)
	@echo "$(GREEN)Release v$(VERSION) created and pushed!$(NC)"
	@echo "$(YELLOW)GitHub Actions will build and publish to PyPI$(NC)"

.PHONY: release-dry-run
release-dry-run: ## Show what would be released (dry run)
ifndef VERSION
	@echo "$(RED)ERROR: VERSION not specified$(NC)"
	@echo "Usage: make release-dry-run VERSION=0.2.0a1"
	@exit 1
endif
	@echo "$(BLUE)Release dry run for v$(VERSION)$(NC)"
	@echo ""
	@echo "$(YELLOW)Current branch:$(NC) $$(git branch --show-current)"
	@echo "$(YELLOW)Working directory:$(NC) $$(if [ -n "$$(git status --porcelain)" ]; then echo 'dirty'; else echo 'clean'; fi)"
	@echo ""
	@echo "$(YELLOW)Version files:$(NC)"
	@echo "  pyproject.toml: $$(grep '^version = ' pyproject.toml | head -1)"
	@echo "  Cargo.toml:     $$(grep '^version = ' Cargo.toml | head -1)"
	@echo ""
	@echo "$(YELLOW)Changes since last tag:$(NC)"
	@git log --oneline $$(git describe --tags --abbrev=0 2>/dev/null || echo HEAD~10)..HEAD | head -20
	@echo ""
	@echo "$(YELLOW)Pending changelog.d/ fragments (folded into [Unreleased] by make release):$(NC)"
	@ls changelog.d/*.md 2>/dev/null | grep -v '/README\.md$$' | sed 's/^/  /' || echo "  (none)"
	@$(PYTHON) scripts/changelog-fragments.py check
	@echo ""
	@echo "$(YELLOW)Would create tag:$(NC) v$(VERSION)"
	@if echo "$(VERSION)" | grep -qE '[ab]|rc'; then \
		echo "$(YELLOW)Pre-release:$(NC) yes"; \
	else \
		echo "$(YELLOW)Pre-release:$(NC) no (stable)"; \
	fi
	@echo ""
	@if git rev-parse "v$(VERSION)" >/dev/null 2>&1; then \
		echo "$(RED)ERROR: tag v$(VERSION) already exists LOCALLY (v1.1.0rc4 incident, retro v1.1.0rc5) — this version was likely already released. Verify branch/tag topology before proceeding.$(NC)"; \
		exit 1; \
	fi
	@if git ls-remote --tags origin "refs/tags/v$(VERSION)" 2>/dev/null | grep -q .; then \
		echo "$(RED)ERROR: tag v$(VERSION) already exists on origin (v1.1.0rc4 incident, retro v1.1.0rc5) — this version was likely already released from a different branch. Verify branch/tag topology before proceeding.$(NC)"; \
		exit 1; \
	fi
	@echo "$(GREEN)No existing v$(VERSION) tag found locally or on origin.$(NC)"
	@$(PYTHON) scripts/check-release-tag-target.py

.PHONY: test-js-coverage
test-js-coverage: ## Measure dynamic JavaScript coverage and enforce regression floors
	@npm run test:coverage

.PHONY: vendor vendor-check test-vendor
VENDOR_OUTPUTS := python/djust/components/djust_assets.json python/djust/admin_ext/djust_assets.json \
	python/djust/djust.cdx.json python/djust/components/static/djust_components \
	python/djust/admin_ext/static

vendor: ## Build vendored third-party browser assets, their manifests and python/djust/djust.cdx.json (ADR-040)
	cd js/vendor && npm ci && npm run build
	# Run as the top-level package `assets`, not `djust.assets`: importing `djust` needs the
	# compiled extension (mandatory in 2.0), and this target runs in CI with no build.
	PYTHONPATH=python/djust $(PYTHON) -m assets.sbom --distribution

vendor-check: vendor ## Fail when committed vendored assets, manifests or djust.cdx.json differ from a rebuild
	@git diff --exit-code -- $(VENDOR_OUTPUTS) || { echo "Vendored outputs are stale: run 'make vendor' and commit."; exit 1; }
	@test -z "$$(git status --porcelain --untracked-files=all -- $(VENDOR_OUTPUTS))" || { git status --short -- $(VENDOR_OUTPUTS); echo "Untracked vendored outputs: run 'make vendor' and commit."; exit 1; }

test-vendor: ## Test the vendored bundles (Markdown/Visual conversion, manifests, licenses)
	cd js/vendor && npm ci && npm test
