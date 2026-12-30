PY ?= $(shell command -v uv >/dev/null 2>&1 && echo "uv run --no-project python" || echo python3)
# An x86_64 make (Intel Homebrew under Rosetta) passes x86_64 to swiftc, which the arm64-only Command Line Tools can't load
NATIVE := $(shell [ "$$(sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ] && echo arch -arm64)
# The app needs the macOS 27 SDK, whose @State is a macro from SwiftUIMacros: a plugin only Xcode ships, so use its
# toolchain when it's installed (its license accepted). Otherwise the Command Line Tools, with an SDK sdk.sh picks
XCODE_DEV := $(patsubst %/Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib,%,$(wildcard /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/usr/lib/swift/host/plugins/libSwiftUIMacros.dylib))
# Without -j swiftc runs its frontend jobs one at a time: the test binary's compile took 61 s on one core, 26 s with -j
SWIFT_J := -j$(shell getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)
SWIFTC = $(if $(XCODE_DEV),DEVELOPER_DIR=$(XCODE_DEV) $(NATIVE) xcrun --sdk macosx swiftc $(SWIFT_J),DEVELOPER_DIR=/Library/Developer/CommandLineTools SDKROOT="$$(app/sdk.sh)" $(NATIVE) swiftc $(SWIFT_J))
SWIFT_MODULE_CACHE ?= $(or $(GREENLIGHT_SWIFT_MODULE_CACHE),$(HOME)/.cache/greenlight-swift-module-cache)
SWIFT_SRCS = $(wildcard app/Sources/*.swift)
SWIFT_TEST_SRCS = $(wildcard app/Tests/*.swift)
DARWIN := $(filter Darwin,$(shell uname -s))
BASE ?=
BASE_FLAG = $(if $(value BASE),--base '$(subst ','\'',$(value BASE))',)

.PHONY: help perf perf-gate fuzz-smoke profile test lint lint-fast check-diff check-fast coverage coverage-py coverage-js coverage-swift coverage-all setup-hooks test-py test-py-affected test-js-affected test-affected test-fast test-js test-webkit test-swift test-ui test-ios bughunt typecheck typecheck-py typecheck-fast build restart deploy report sync dev-status

help: ## list targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

# Off a Mac, typecheck runs Python mypy locally and also delegates Swift typecheck to tryout.host when configured. That's one
# shared Mac, so a branch that changes nothing the Swift typecheck reads skips it. With no merge base to tell by, it runs.
SWIFT_INPUTS = app/Sources app/Tests app/sdk.sh Makefile
ifeq ($(DARWIN),)
typecheck: typecheck-py
	@if base=$$(git merge-base HEAD origin/main 2>/dev/null) && git diff --quiet "$$base" -- $(SWIFT_INPUTS) 2>/dev/null \
		&& new=$$(git ls-files --others --exclude-standard -- $(SWIFT_INPUTS)) && [ -z "$$new" ]; then \
		echo "note: skipping Swift typecheck: no Swift changes since main"; \
	elif $(PY) -c 'import json, os, pathlib, sys; h=pathlib.Path(os.environ.get("GREENLIGHT_HOME") or pathlib.Path.home()/".greenlight")/"config.json"; c=json.loads(h.read_text()) if h.exists() else {}; t=c.get("tryout") or {}; sys.exit(0 if isinstance(t, dict) and t.get("host") else 1)' 2>/dev/null; then \
		$(PY) scripts/tryout.py run --require --gates typecheck; \
	else \
		echo "note: skipping Swift typecheck on non-macOS host (configure tryout.host to run it remotely)"; \
	fi
test-swift:
	$(PY) scripts/tryout.py run --require --gates $@
endif

test: lint test-py test-js typecheck ## lint, test-py, test-js and typecheck

lint: ## ruff bug/security lint, static safety checks, design tokens, JS static lint, and shellcheck
	ruff check scripts/ tests/ app/kokoro.py
	$(PY) scripts/check_safety.py
	$(PY) scripts/tokens.py check
	$(PY) scripts/icons.py check
	$(PY) scripts/contracts.py check
	$(PY) scripts/web_build.py check
	$(PY) scripts/js_lint.py
	shellcheck -S warning app/build.sh app/bundle.sh app/release.sh app/sdk.sh app/update.sh scripts/*.sh .githooks/pre-commit .githooks/pre-push

lint-fast: ## diff-scoped fast lint, safety, codegen and mypy checks
	$(PY) scripts/fast_check.py --lint-only $(BASE_FLAG)

# The Swift typecheck (below, or on tryout.host off a Mac) runs after the whole-tree mypy ratchet, here on any host
typecheck: typecheck-py

typecheck-py: ## strict zero-error mypy check on all of scripts/ and app/kokoro.py
	$(PY) scripts/mypy_ratchet.py

typecheck-fast: ## incremental mypy on changed Python files and their direct importers
	$(PY) scripts/mypy_ratchet.py --changed $(BASE_FLAG)

check-diff: ## diff-scoped quality ratchet (stricter lint, mypy, function size, shellcheck)
	$(PY) scripts/check_diff_quality.py

check-fast: ## fast inner-loop check: diff-scoped lint/mypy + affected Python and page tests
	$(PY) scripts/fast_check.py $(BASE_FLAG)

coverage: coverage-py ## Python tests with combined coverage.xml (>= 85% total / >= 80% per file)

coverage-py: ## Python coverage with subprocess tracking and >= 85% total / >= 80% per-file floor
	$(PY) scripts/run_py_tests.py --coverage coverage.xml --fail-under 85 --min-file 80

coverage-js: ## Playwright Chromium V8 JS coverage for app/*.html (>= 80% floor)
	$(PY) scripts/js_coverage.py --fail-under 80 --min-file 80

coverage-swift: ## macOS Swift llvm-cov coverage (--unittest, --vimtest, --attachtest, --sshtest)
	$(PY) scripts/swift_coverage.py

coverage-all: ## Run Python, JS, and Swift coverage harnesses and print unified summary
	$(PY) scripts/coverage_summary.py

setup-hooks: ## install versioned .githooks for local pre-commit/pre-push checks
	chmod +x .githooks/pre-commit .githooks/pre-push
	git config core.hooksPath .githooks
	@echo "ok  git hooks enabled (.githooks)"

test-py: ## Python tests (what CI runs; auto-routes pytest vs script suites)
	$(PY) scripts/run_py_tests.py

test-py-affected: ## Python tests affected by changes since main
	$(PY) scripts/run_py_tests.py --affected $(BASE_FLAG)

test-js-affected: ## page tests affected by changes since main
	$(PY) scripts/run_js_tests.py --affected $(BASE_FLAG)

test-affected: test-py-affected test-js-affected ## incremental Python and page tests affected by changes since main

test-fast: ## fast inner-loop checks: ruff, affected Python tests, and incremental mypy
	ruff check scripts/ tests/ app/kokoro.py
	$(PY) scripts/run_py_tests.py --affected $(BASE_FLAG)
	$(PY) scripts/mypy_ratchet.py --changed $(BASE_FLAG)

perf: ## Synthetic backend, interaction, and memory scorecard (requires Chromium and playwright-core)
	$(PY) tests/bench_dashboard.py
	$(PY) tests/bench_dashboard.py --unresolved
	$(PY) tests/bench_dashboard.py --detail
	$(PY) tests/bench_dashboard.py --populated --thumb-kib 64
	$(PY) tests/bench_dashboard.py --native --rows 50
	$(PY) tests/bench_dashboard.py --native --rows 50 --panes
	$(PY) tests/bench_dashboard.py --native --rows 50 --detail
	$(PY) tests/bench_dashboard.py --chief --rows 1000
	$(PY) tests/bench_panes.py
	node tests/test_list_perf.cjs
	node tests/perf_terminal.cjs
	node tests/perf_pty.cjs
	node tests/perf_journeys.cjs
	node tests/perf_memory.cjs

perf-gate: ## fail when a key perf benchmark does more work than tests/perf_baseline.json (PR CI)
	$(PY) scripts/perf_gate.py

fuzz-smoke: ## lock contention, concurrent state writes and parser fuzz, in seconds (PR CI)
	$(PY) scripts/fuzz_backend.py --smoke

profile: ## Export recent diag spans to a Perfetto trace and print top wall-time hotspots
	$(PY) scripts/prof.py trace --since 24h

test-js: ## page tests on Chromium, side by side (need playwright-core)
	$(PY) scripts/run_js_tests.py

test-webkit: ## page tests on WebKit (matches macOS WKWebView), side by side
	BROWSER=webkit $(PY) scripts/run_js_tests.py

ifneq ($(DARWIN),)
test-swift: ## compile and run offline Swift unit + vim tests, and the app's ssh against a loopback sshd (macOS)
	@set -e; mkdir -p "$(SWIFT_MODULE_CACHE)"; \
	if [ -n "$${UITEST_BINARY:-}" ] && [ -x "$${UITEST_BINARY:-}" ]; then \
		bin="$$UITEST_BINARY"; \
	elif [ -n "$${UITEST_BINARY:-}" ]; then \
		mkdir -p "$$(dirname "$$UITEST_BINARY")"; \
		$(SWIFTC) -Onone -DGREENLIGHT_TESTS -module-cache-path "$(SWIFT_MODULE_CACHE)" $(SWIFT_SRCS) $(SWIFT_TEST_SRCS) -o "$$UITEST_BINARY"; \
		bin="$$UITEST_BINARY"; \
	else \
		tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
		$(SWIFTC) -Onone -DGREENLIGHT_TESTS -module-cache-path "$(SWIFT_MODULE_CACHE)" $(SWIFT_SRCS) $(SWIFT_TEST_SRCS) -o "$$tmp/Greenlight-test"; \
		bin="$$tmp/Greenlight-test"; \
	fi; \
	"$$bin" --unittest && \
	"$$bin" --vimtest && \
	$(PY) tests/ssh_loopback.py exec "$$bin" --sshtest

endif

test-ui: ## parallel background macOS --uitest end-to-end suite
	$(PY) tests/test_uitest.py
	$(PY) tests/test_uitest_l1.py
	$(PY) tests/test_uitest_palette.py
	$(PY) tests/test_uitest_relaunch.py

test-ios: ## the iPhone app's unit and UI tests in a simulator, against a real phone server (needs Xcode and XcodeGen)
	$(PY) tests/ios_fixture.py

bughunt: ## dry-run nightly bug hunter locally (fast Track A fuzz + ranking)
	$(PY) scripts/bughunt.py run --dry-run --skip-baseline --skip-llm --soak-secs 15 --fuzz-steps 25

ifneq ($(DARWIN),)
typecheck: ## typecheck-py, then compile-check Swift app and test sources (strict concurrency, warnings as errors)
	@mkdir -p "$(SWIFT_MODULE_CACHE)"
	$(SWIFTC) -typecheck -warnings-as-errors -strict-concurrency=targeted -module-cache-path "$(SWIFT_MODULE_CACHE)" $(SWIFT_SRCS)
	@if [ "$${GREENLIGHT_SWIFT_EMIT_BIN:-}" = "1" ] && [ -n "$${UITEST_BINARY:-}" ]; then \
		mkdir -p "$$(dirname "$$UITEST_BINARY")"; \
		$(SWIFTC) -Onone -warnings-as-errors -strict-concurrency=targeted -DGREENLIGHT_TESTS -module-cache-path "$(SWIFT_MODULE_CACHE)" $(SWIFT_SRCS) $(SWIFT_TEST_SRCS) -o "$$UITEST_BINARY"; \
	else \
		$(SWIFTC) -typecheck -warnings-as-errors -strict-concurrency=targeted -module-cache-path "$(SWIFT_MODULE_CACHE)" -DGREENLIGHT_TESTS $(SWIFT_SRCS) $(SWIFT_TEST_SRCS); \
	fi

endif

build: ## build and install ~/Applications/Greenlight.app
	$(NATIVE) app/build.sh

# -n on open: ssh ControlPersist muxes keep the exited app's LaunchServices ASN in (exited-with-subordinates), making plain `open` fail with -600
restart: ## quit and reopen ~/Applications/Greenlight.app
	@bin="$$HOME/Applications/Greenlight.app/Contents/MacOS/Greenlight"; \
	if pgrep -fx "$$bin" >/dev/null; then \
		osascript -e 'tell application id "dev.greenlight.app" to quit' >/dev/null 2>&1 || true; \
		for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do \
			pgrep -fx "$$bin" >/dev/null || break; \
			sleep 0.2; \
		done; \
		if pgrep -fx "$$bin" >/dev/null; then \
			pkill -TERM -fx "$$bin" 2>/dev/null || true; \
			for _ in 1 2 3 4 5 6 7 8 9 10; do pgrep -fx "$$bin" >/dev/null || break; sleep 0.2; done; \
		fi; \
		if pgrep -fx "$$bin" >/dev/null; then \
			pkill -KILL -fx "$$bin" 2>/dev/null || true; \
			for _ in 1 2 3 4 5; do pgrep -fx "$$bin" >/dev/null || break; sleep 0.2; done; \
		fi; \
	fi
	open -n "$$HOME/Applications/Greenlight.app"

report: ## scan and write ~/.greenlight/report.html
	$(PY) scripts/greenlight.py report

sync: ## copy this checkout to GREENLIGHT_HOST (try a branch there; deploy main with `make deploy`)
	scripts/sync.sh

# The host's skill is a git clone: pull it, never rsync over it (sync.sh leaves it dirty). sh reads the line there: fish can't. The Mac's own skill copy self-deploys (auto.py)
deploy: ## pull main, pull GREENLIGHT_HOST's skill checkout, rebuild and restart the app
	git pull --ff-only
	@H=$${GREENLIGHT_HOST:-$$(defaults read dev.greenlight.app host 2>/dev/null || true)}; \
	if [ -n "$$H" ] && [ "$$H" != local ]; then \
	  D=$${GREENLIGHT_CODE:-.claude/skills/greenlight}; \
	  D=$$(printf '%s' "$${D#"~/"}" | sed "s/'/'\\\\''/g"); \
	  printf '%s\n' "if [ -d '$$D' ] && ! git -C '$$D' rev-parse --git-dir >/dev/null 2>&1; then echo 'no git checkout there to pull: a copy is updated by the app, or by make sync' >&2; else git -C '$$D' pull --ff-only; fi" | ssh "$$H" sh; \
	fi
	$(MAKE) build restart

dev-status: ## dev-copy agents and apps
	$(PY) ~/.greenlight-dev/dev.py status
