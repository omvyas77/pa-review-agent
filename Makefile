# Developer entry points. `make check` is what CI runs.

# --frozen: never rewrite uv.lock. --offline: fail instead of downloading, so `make check`
# can never reach the network (run `make setup` first).
UV_RUN := uv run --frozen --offline

# Pin this project's AWS profile and region for local runs, so a profile exported globally by
# another project can't leak in. CI sets CI=true and uses role credentials instead of a profile.
ifndef CI
export AWS_PROFILE := pa-dev
export AWS_REGION := us-east-1
export AWS_DEFAULT_REGION := us-east-1
endif

.PHONY: help setup check lint format test data cases eval-replay eval-live report api ui cost \
        synth diff destroy

help:
	@echo "setup check lint format test data cases eval-replay eval-live report api ui cost synth diff destroy"

setup:
	uv sync
	uv run pre-commit install

check: lint test

lint:
	$(UV_RUN) ruff check .
	$(UV_RUN) ruff format --check .
	$(UV_RUN) mypy

format:
	$(UV_RUN) ruff check --fix .
	$(UV_RUN) ruff format .

# The decision path (Kleene logic and the engine) must keep 100% branch coverage.
CORE := */pa_agent/policies/logic.py,*/pa_agent/policies/engine.py

test:
	$(UV_RUN) pytest --cov --cov-report=
	$(UV_RUN) coverage report --include='$(CORE)' --fail-under=100 --show-missing

# Synthetic patients (needs Java 17+), then FHIR -> Parquet. Same seed, same checksums.
data:
	./scripts/synthea_generate.sh
	$(UV_RUN) python -m pa_agent.data.flatten data/raw/synthea/fhir data/warehouse

# Targets below are wired as the project grows. Until then they fail loudly instead of
# pretending to succeed.
cases eval-replay eval-live report api ui cost synth diff destroy:
	@echo "make $@: not implemented yet" >&2
	@exit 1
