UV ?= uv

.PHONY: help install lint format test check schema env-example ui-properties build clean dh-shared brand brand-sync

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install:  ## Create venv and install with test extras
	$(UV) venv
	$(UV) pip install -e ".[dev]"

lint:  ## Ruff check + format check
	$(UV)x ruff@0.15.16 check src/ tests/
	$(UV)x ruff@0.15.16 format --check src/ tests/

format:  ## Ruff autoformat + autofix
	$(UV)x ruff@0.15.16 format src/ tests/
	$(UV)x ruff@0.15.16 check --fix src/ tests/

lock:  ## Re-pin the image's dependencies (version and hashes) in requirements-image.txt
	$(UV) pip compile pyproject.toml --extra server --extra agent --extra cli --extra zeroconf --universal \
		--python-version 3.13 --generate-hashes --custom-compile-command "make lock" -o requirements-image.txt

check: lint test  ## Run before pushing: the lint and tests CI runs

# pytest processes; TEST_WORKERS=0 runs one, for a debugger
TEST_WORKERS ?= 4
test:  ## Run the test suite
	$(UV) run --no-sync pytest --tb=short -q -n $(TEST_WORKERS)

schema:  ## Regenerate the committed read-surface-schema.json (tests fail when it is stale)
	$(UV) run --no-sync python -c "from pathlib import Path; from vramstoker.read_surface import READ_SCHEMA_FILE, read_surface_schema; Path(READ_SCHEMA_FILE).write_text(read_surface_schema(), encoding='utf-8')"

# ENV_EXAMPLE_ARGS=--check compares instead of writing: CI runs that after the tests
env-example:  ## Regenerate .env.example from src/vramstoker/declared.py
	$(UV) run --no-sync python -m argus_cortex.settings --env-example vramstoker.declared:SETTINGS \
		--title "vramstoker: read from the process environment only (compose uses deploy/.env.example)" $(ENV_EXAMPLE_ARGS)

ui-properties:  ## Bombadil explores the dashboard on a seeded broker (needs node and Chrome; TIME_LIMIT=60s per mode)
	cd tests/bombadil && npm ci --no-audit --no-fund
	tests/bombadil/run.sh

dh-shared:  ## Fail if vendor/dh no longer matches .dh-shared.json
	node src/vramstoker/ui/vendor/dh/sync-shared.mjs --check . --against https://dragonhound.dev/brand/v1/manifest.json --allow-outdated

brand:  ## Fail if ui/brand no longer matches .brand.json
	python3 scripts/sync_brand.py --check .

brand-sync:  ## Copy brand/packages/vramstoker from a cortex checkout (CORTEX=../argus-cortex) and rewrite .brand.json
	@test -n "$(CORTEX)" || { echo "usage: make brand-sync CORTEX=../argus-cortex" >&2; exit 1; }
	python3 scripts/sync_brand.py --sync "$(CORTEX)"

build:  ## Build sdist + wheel
	$(UV) build

clean:  ## Remove build + cache artifacts
	rm -rf dist build .venv *.egg-info .pytest_cache .ruff_cache src/vramstoker/_version.py
