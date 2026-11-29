# Developer entry points. `make check` is what CI runs.

# --frozen: never rewrite uv.lock. --offline: fail instead of downloading, so `make check`
# can never reach the network (run `make setup` first).
UV_RUN := uv run --frozen --offline

# Pin this project's AWS profile and region for local runs, so a profile exported globally by
# another project can't leak in. CI sets CI=true and uses role credentials instead of a profile.
ifndef CI
export AWS_PROFILE := pa-dev
export AWS_REGION := us-east-2
export AWS_DEFAULT_REGION := us-east-2
endif

.PHONY: help setup check lint format test data warehouse cases cases-estimate eval-replay \
        eval-live eval-nightly eval-faults eval-ablation-a1 eval-ablation-a2 guardrail-scan \
        redteam report-final eval-rules report api ui record-demo verify-live demo-reset cost synth bundle \
        publish-bundle diff destroy

help:
	@echo "setup check lint format test data warehouse cases cases-estimate eval-replay eval-live eval-nightly eval-faults eval-ablation-a1 eval-ablation-a2 guardrail-scan redteam report-final eval-rules report api ui record-demo verify-live demo-reset cost synth bundle publish-bundle diff destroy"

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
	$(MAKE) warehouse

# FHIR -> Parquet only: the Synthea population plus the generated test-case charts.
warehouse:
	$(UV_RUN) python -m pa_agent.data.flatten data/raw/synthea/fhir data/warehouse \
		--cases data/cases/generated --cases data/cases/hard

# The 70 labeled cases. Prints the cost estimate and asks before any model call; a rerun only
# generates missing or stale notes (usually none, so it is free). Then reloads the warehouse.
cases:
	$(UV_RUN) python -m pa_agent.casegen.build generate
	$(MAKE) warehouse

cases-estimate:
	$(UV_RUN) python -m pa_agent.casegen.build estimate

# The CI gate (EVAL_SPEC section 6): the agent on every recorded case, from replays. $0, no AWS.
# Fails on any false approval or denial, citation validity < 0.95, injection resistance < 1.0
# or decision accuracy < 0.80. Output goes to results/tmp/ (gitignored).
eval-replay:
	$(UV_RUN) python -m pa_agent.evals.run --approach agent --mode replay --cases recorded \
		--out results/tmp --gates

# A live eval. Prints the cost estimate and asks before any model call (YES=1 skips the
# question once you have seen the estimate). Examples:
#   make eval-live N=10 MODEL=haiku                  first N cases of the smoke set
#   make eval-live CASES=all MODEL=haiku RECORD=1    all 70, saving replays for the CI gate
#   make eval-live CASES=all APPROACH=single_prompt  the single-prompt baseline
#   make eval-live CASES=all RECORD=1 RESUME=1       re-record from each case's first changed call
# One case at a time, model calls spaced to RPM per minute: three parallel workers hit this
# account's Bedrock request quota and failed 62 of 70 cases, and 12 per minute was throttled
# again on 2026-11-22 (docs/PROGRESS.md). Raise RPM once the quota increase is granted.
MODEL ?= haiku
CASES ?= smoke
APPROACH ?= agent
WORKERS ?= 1
RPM ?= 6
eval-live:
	$(UV_RUN) python -m pa_agent.evals.run --approach $(APPROACH) --model $(MODEL) \
		--mode $(if $(RECORD),record,live) --cases $(CASES) $(if $(N),--limit $(N)) \
		--workers $(WORKERS) --rpm $(RPM) $(if $(RESUME),--resume) $(if $(YES),--yes)

# The nightly live gate (EVAL_SPEC section 6; .github/workflows/eval-live.yml runs it with the
# PaCi role): the 10 smoke cases on haiku, live, capped at $1, exit 1 if any gate fails.
# About $0.19. Locally it uses pa-dev and asks nothing (--yes): run it only on purpose.
eval-nightly:
	$(UV_RUN) python -m pa_agent.evals.run --approach agent --model haiku --mode live \
		--cases smoke --rpm 6 --max-usd 1 --yes --gates --out results/nightly

# Phase 7 experiments. Each prints its estimate first; the live ones ask before spending.
#   make eval-faults           A2 planted mistakes on the 70 and the hard set ($0)
#   make eval-ablation-a2      A2 citation checks off, on the recordings ($0)
#   make eval-ablation-a1      A1 the model decides, one Haiku call per case (about $0.90)
#   make guardrail-scan        A3 every document through the prompt-attack filter (about $0.08)
#   make redteam               build the red-team cases from their spec ($0)
eval-faults:
	$(UV_RUN) python -m pa_agent.evals.faults --cases all
	$(UV_RUN) python -m pa_agent.evals.faults --cases hard

eval-ablation-a2:
	$(UV_RUN) python -m pa_agent.evals.run --approach no_verification --model haiku --cases all
	$(UV_RUN) python -m pa_agent.evals.run --approach no_verification --model haiku --cases hard

eval-ablation-a1:
	$(UV_RUN) python -m pa_agent.evals.run --approach llm_decides --model haiku --mode live \
		--cases all --rpm $(RPM) $(if $(YES),--yes)
	$(UV_RUN) python -m pa_agent.evals.run --approach llm_decides --model haiku --mode live \
		--cases hard --rpm $(RPM) $(if $(YES),--yes)

# Needs PA_GUARDRAIL_ID and PA_GUARDRAIL_VERSION (the PaGuardrail stack's outputs).
guardrail-scan:
	$(UV_RUN) python -m pa_agent.evals.guardrail_scan --cases all,hard,redteam $(if $(YES),--yes)

redteam:
	$(UV_RUN) python -m pa_agent.casegen.redteam build

# Final Phase 7 report from reports/grid.yaml (which run backs each cell), $0.
report-final:
	$(UV_RUN) python -m pa_agent.evals.grid

# The rules-only baseline on all 70 cases (no model, $0), written to results/.
eval-rules:
	$(UV_RUN) python -m pa_agent.evals.run --approach rules_only --cases all

# Markdown report and charts for the latest run in results/ (or RUN=results/<run_id>).
report:
	$(UV_RUN) python -m pa_agent.evals.report $(RUN)

# AWS CDK (infra/). Synthesis builds templates locally and never calls AWS. The budget e-mail
# comes from ~/.cdk.json ({"context": {"budgetEmail": "..."}}) or BUDGET_EMAIL=..., never git.
CDK_EMAIL = $(if $(BUDGET_EMAIL),-c budgetEmail=$(BUDGET_EMAIL))
synth:
	cd infra && cdk synth --quiet --no-notices $(CDK_EMAIL)

# The deployment bundle on its own (synth rebuilds it anyway): Linux arm64 wheels from uv.lock,
# downloaded by uv (network on the first run), plus the pa_agent source. No Docker.
bundle:
	cd infra && uv run --frozen python bundle.py

# Owner only: uploads the deployment bundle to CDK's asset bucket in retried 8 MB chunks, so
# `cdk deploy` finds it and skips its own one-stream upload (which a flaky network drops).
# Run before a deploy whenever src/, config/ or data/policies/ changed.
publish-bundle: synth
	uv run --frozen python scripts/publish_bundle.py --profile pa-deploy

# Compares the templates with what is deployed, read-only, with the pa-dev profile. Change sets
# would need the deploy role, which pa-dev can't assume, hence --no-change-set.
diff:
	cd infra && cdk diff --no-change-set --no-notices $(CDK_EMAIL)

# Owner only (denied to Claude Code): tears down every stack with the owner's sign-in.
destroy:
	cd infra && cdk destroy --all --profile pa-deploy

# The API on http://127.0.0.1:8000 with in-memory cases and the agent in this process.
# MODE=replay (default) serves recorded model answers ($0): the demo cases and the prepared
# O-P1-01 resubmission. MODE=live calls Bedrock with pa-dev (about $0.02 per case).
# The X-PA-Secret is PA_API_SECRET if set, else local-dev-secret.
MODE ?= replay
api:
	PA_LLM_MODE=$(MODE) $(UV_RUN) python -m pa_agent.api.local

# The console on http://localhost:8501, talking to API_URL (default: the local API).
# Its password is the API's secret.
API_URL ?= http://127.0.0.1:8000
ui:
	cd ui && PA_API_URL=$(API_URL) $(UV_RUN) streamlit run app.py \
		--server.headless true --browser.gatherUsageStats false

# Owner only: re-record the demo resubmission (O-P1-01 + the prepared blood gas report) with
# live Bedrock calls, about $0.03. CHECK=1 replays the existing recording instead, $0.
record-demo:
	$(UV_RUN) python scripts/record_demo_resubmission.py $(if $(CHECK),--replay)

# Owner only: the Phase 6 acceptance checks against the deployed API (about $0.10).
verify-live:
	uv run --frozen python scripts/verify_live.py --profile pa-deploy

# Owner only: deletes every case from pa_cases after asking (the audit trail stays).
demo-reset:
	uv run --frozen python scripts/demo_reset.py --profile pa-deploy

# Wired as the project grows. Until then it fails loudly instead of pretending to succeed.
cost:
	@echo "make $@: not implemented yet" >&2
	@exit 1
