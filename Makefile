# Simmy: standalone Python entry points. Everything stays inside .venv / .tools.
PY := .venv/bin/python
CLI := $(PY) -m simmy.cli
TOOLS_BIN := .tools/bin
TPY := .tools/venv/bin
PYTEST_ARGS := -p no:cacheprovider --basetemp .scratch/pytest-tmp

.PHONY: help venv brain doctor demo test test-protocol bench smoke clean ci tools fmt \
        ci-lint ci-types ci-schema ci-python ci-security ci-secrets ci-deps ci-workflows ci-leaks

help:
	@echo "make venv        create .venv and install Simmy + dev dependencies"
	@echo "make doctor      check displays, GEMINI_API_KEY presence, policy and brain"
	@echo "make demo        safe offline dry-run with fake:demo (no key needed)"
	@echo "make brain       run loopback brain on ws://127.0.0.1:8765"
	@echo "make test        run the full offline Python test suite"
	@echo "make bench       run the offline 30-task Windows evaluation harness"
	@echo "make smoke       run cross-platform Windows OS/COM smoke probes"
	@echo "make ci          run the full merge gate: lint, schema, tests, security"
	@echo "make fmt         format Python with ruff and apply safe lint fixes"
	@echo "make clean       remove .venv, caches, and build artifacts"

venv:
	@if [ ! -x $(PY) ]; then if command -v uv >/dev/null 2>&1; then uv venv --quiet --python ">=3.11" .venv; else python3 -m venv .venv; fi; fi
	@if command -v uv >/dev/null 2>&1; then uv pip install --quiet --python $(PY) -e '.[dev,server,mcp]'; else $(PY) -m pip install --quiet --disable-pip-version-check -e '.[dev,server,mcp]'; fi

brain: venv
	$(CLI) serve

doctor: venv
	$(CLI) doctor

demo: venv
	$(CLI) run --provider fake:demo --decider local --text "show me a dry run"

test: venv
	$(PY) -m pytest $(PYTEST_ARGS)

test-protocol: venv
	$(PY) -m pytest $(PYTEST_ARGS) tests/test_protocol_spec.py

bench: venv
	$(PY) -m bench.win_eval --mode offline

smoke: venv
	$(PY) -I -B scripts/ci/windows_smoke.py --allow-non-windows

clean:
	rm -rf .venv .scratch build dist packaging/windows/out src/*.egg-info src/openskydive .pytest_cache .ruff_cache brain/

# ---------------------------------------------------------------- CI gate
ci: ci-lint ci-schema ci-python ci-security
	@echo "make ci: PASS"

tools:
	@scripts/ci/tools.sh

fmt: tools
	$(TPY)/ruff check --fix .
	$(TPY)/ruff format .

ci-lint: tools venv
	$(TPY)/ruff check .
	$(TPY)/ruff format --check .
	@$(MAKE) --no-print-directory ci-types

ci-types: tools venv
	@n=$$($(TPY)/mypy --python-executable $(PY) 2>&1 | grep -c ': error:' || true); \
		echo "mypy (report only): $$n error(s) in src/simmy/"

ci-schema: venv
	$(PY) -m pytest $(PYTEST_ARGS) tests/test_protocol_spec.py

ci-python: venv
	@mkdir -p .scratch/coverage
	$(PY) -m coverage run -m pytest $(PYTEST_ARGS)
	@echo "line coverage (%):"
	$(PY) -m coverage report --format=total

ci-security: ci-secrets ci-deps ci-workflows ci-leaks

ci-secrets: tools
	$(TOOLS_BIN)/gitleaks detect --source . --no-banner --redact --exit-code 1

ci-deps: tools
	$(TPY)/python scripts/ci/gate.py pins --out .scratch/ci/pins.txt
	$(TPY)/pip-audit --strict --progress-spinner off --no-deps --disable-pip -r .scratch/ci/pins.txt
	$(TPY)/pip-audit --strict --progress-spinner off --require-hashes --disable-pip -r scripts/ci/requirements-tools.txt

ci-workflows: tools
	$(TOOLS_BIN)/actionlint
	$(TPY)/zizmor --no-progress --min-severity low .github
	$(TPY)/python scripts/ci/gate.py workflows

ci-leaks: tools venv
	$(TPY)/python scripts/ci/gate.py leaks
