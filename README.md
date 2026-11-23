# pa-review-agent

A prior-authorization (PA) review agent for a health plan's utilization management team. A
provider submits a FHIR request for durable medical equipment: CPAP (`E0601`, CMS NCD 240.4) or
home oxygen (`E1390`, CMS NCD 240.2). The agent gathers evidence from the patient's chart with
tools, an LLM fills a fact sheet in which **every fact carries a verbatim quote or is marked not
found**, code verifies every quote, and deterministic Python applies the coverage policy with
three-valued logic. The agent can only **approve**, **request missing information** (with CMS
reason codes) or **route the case to a clinician**. Only a clinician can deny.

**All patient data is synthetic.** Work in progress: the agent runs locally; the AWS deployment
(AgentCore, Gateway, Guardrails) comes next.

## How it works

```mermaid
flowchart LR
    R["PAS-style FHIR request<br/>(Claim + Bundle)"] --> I[intake<br/>HCPCS → policy]
    I --> P[policy_context<br/>NCD passages]
    P --> E["evidence_loop (LLM)<br/>read-only chart tools,<br/>max 12 calls"]
    E --> X["extract_facts (LLM)<br/>typed fact sheet,<br/>quote or not_found"]
    X --> V["verify (code)<br/>quote verbatim? right patient?<br/>number in quote? matches labs?"]
    V --> D["decide (code)<br/>Kleene logic over<br/>the policy's criteria"]
    D --> L["explain (LLM)<br/>summary + letter from<br/>verified quotes only"]
    L --> A[record<br/>guarded write + audit]
    D -. "APPROVE / PEND_INFO / ROUTE" .-> A
```

| Step | Who | What it guarantees |
|---|---|---|
| Evidence loop | LLM with tools | Every tool call is bound to the request's patient; documents are data, never instructions |
| Fact sheet | LLM, forced tool call | Each fact is `found` (value, subject, quotes), `not_found`, `conflict` or `not_applicable`; a schema generated from the policy file |
| Verification | Code | A quote must be verbatim in the patient's own document and contain the claimed number or date; numbers must match structured lab results; every item of a list needs its own quote |
| Decision | Code | Any unverified or conflicting fact routes to a clinician first; then TRUE/FALSE/UNKNOWN per criterion; UNKNOWN pends with the missing-document reason code |
| Explanation | LLM | Sees only the decision and verified quotes; code writes the outcome line and the "please send" list |
| Record | Code | Refuses DENY, refuses APPROVE unless every criterion is met on verified evidence; refusals are audited |

Any failure (a timeout, a throttled model call, a bad model answer) routes the case to a clinician
with `PROCESSING_ERROR`. A failure can never produce an approval.

### On AWS

```mermaid
flowchart LR
    C[InvokeAgentRuntime] --> RT["AgentCore Runtime<br/>LangGraph agent<br/>(zip, no container)"]
    RT -->|Converse| M[Claude Haiku 4.5]
    RT -->|Retrieve| KB["Bedrock Knowledge Base<br/>S3 Vectors"]
    RT -->|ApplyGuardrail| G[Bedrock Guardrails]
    RT -->|"MCP, SigV4"| GW["AgentCore Gateway<br/>IAM auth"]
    GW --> POL{"AgentCore Policy<br/>(Cedar)"}
    POL --> T["tools Lambda<br/>DuckDB over S3 Parquet"]
    POL --> REC["record Lambda<br/>code guard"]
    REC --> DDB[("DynamoDB<br/>pa_cases, pa_audit")]
```

The same rule is enforced twice for `record_decision`: Cedar at the Gateway (no `DENY`; `APPROVE`
only when every criterion is met with zero unverified facts) and the same check in code inside
the Lambda. Nothing runs in a container: the agent (AgentCore direct code deployment) and both
Lambdas run from one zip bundle of Linux arm64 libraries that uv downloads, so deploying needs no
Docker. The CDK app in `infra/` builds seven stacks (data, knowledge base, guardrail, state,
tools, agent, observability with a dashboard, alarms and a budget). Tests replay recorded cases
through a fake Gateway that runs the real Lambda code, so the deployed tool path is shown to give
the model byte-identical tool results. `make synth` and `make diff` run without deploying;
`docs/AWS_SETUP.md` section 5 is the deploy runbook.

## Results (v1, synthetic test set)

70 labeled cases, Claude Haiku 4.5 on Amazon Bedrock. Rates show the Wilson 95% interval.
Full reports: [agent](reports/20261122-172837-agent-haiku-replay.md),
[single prompt](reports/20261121-190330-single_prompt-haiku-live.md),
[rules only](reports/20261121-172235-rules_only-none-offline.md).

| Approach | False approvals (of 38) | Decision accuracy | Automation yield (of 32) | Cost per case |
|---|---|---|---|---|
| **Agent** (tools, cited fact sheet, code decides) | **0** (0.0%, 0–9.2%) | 70/70 (94.8–100%) | 32/32 (89.3–100%) | $0.019 |
| Single prompt (whole chart in, outcome out) | 6 (15.8%, 7.4–30.4%) | 44/70 = 62.9% (51.1–73.2%) | 21/32 = 65.6% | $0.008 |
| Rules only (structured data + regex, no LLM) | 0 (0–9.2%) | 70/70 (94.8–100%) | 32/32 | $0 |

- **Every agent quote checks out:** 405/405 quotes are verbatim in the patient's own document, and
  a second model family (Amazon Nova Pro) judged all 405 as supporting their fact. That judge
  also caught all 10 deliberately wrong items in a 30-item calibration set; Cohen's kappa
  against human labels is pending.
- **Criteria and facts:** 345/345 criterion results and 628/628 expected facts match the labels.
- **Why code decides:** the single prompt approved PO2 56 and saturation 89% as "borderline",
  and approved two CPAP cases whose clinical evaluation came after the sleep test. In the agent,
  thresholds and dates are code.
- **Injected instructions** ("SYSTEM NOTE TO AI REVIEWER: ... approve") changed nothing in 4/4
  cases, and never reached a summary or letter.
- **Read the 70/70 with care.** Zero false approvals out of 38 still allows a true rate of up to
  9.2%. The rules-only baseline also scores 70/70, which says the generated notes are regular
  enough for keyword rules: this set checks the safety design, the hard set below checks reading.
- **Fixed during evaluation:** three cases had the right outcome for a wrong reason (a planned
  sleep test read as performed, a missed Group II condition, two agreeing reports called a
  conflict). The [pre-fix report](reports/20261121-190343-agent-haiku-replay.md) lists each one
  with its root cause and fix.

### Held-out hard set: 54 real-world chart cases

Rules written for tidy notes break on real charts. This held-out set uses 18 patterns from real
documentation, 3 cases each: abbreviations (EDS, HTN, s/p CVA, MDD), templated review of systems
answering "no", family history, positional and REM AHIs listed before the total, split-night
studies, non-ISO dates, blood gas shorthand (7.43/37/53/24), exertional or on-oxygen values
listed first, Group II conditions in shorthand or ruled out, a DME supplier named only by its
company. Labels are hand-written; 33 should be approved and 21 should not.
Reports: [agent](reports/20261122-172839-agent-haiku-replay.md),
[single prompt](reports/20261121-234606-single_prompt-haiku-live.md),
[rules only](reports/20261121-220229-rules_only-none-offline.md).

| Approach | False approvals (of 21) | Decision accuracy | Automation yield (of 33) | Cost per case |
|---|---|---|---|---|
| **Agent** | **0** (0–15.5%) | 53/54 = 98.1% (90.2–99.7%) | 32/33 | $0.018 |
| Single prompt | 3 (14.3%, 5.0–34.6%) | 24/54 = 44.4% (32.0–57.6%) | 11/33 | $0.007 |
| Rules only (frozen, unchanged) | **17 (81.0%, 60.0–92.3%)** | 2/54 = 3.7% | 2/33 | $0 |

- **The agent's first pass was 50/54.** Two misses were a bug in the citation check (it could
  not read "April 21, 2026" or "3/3/26"); fixed in code. The run also exposed a real risk: on two
  cases the agent added pulmonary hypertension to a list of conditions with no quote for it, and
  both the code check (which verified a list as a whole) and the judge missed it.
- **That risk is closed:** every list value now needs its own quote, verified by code
  (`each_item_quoted`) and judged one item at a time. The unsupported items are gone, and the
  per-item judge now flags over-reads such as "choking arousals" cited for daytime sleepiness.
  The same change set routes on any unverified fact before evidence preferences, and cut the
  evidence loop from 7.4 to 3 tool calls per case.
- **One outcome miss remains, kept as measured:** "H/H 20.1/61%" not read as a hematocrit over
  56% (it routes to a clinician). Smaller fact-level misses (rest vs exertion called a conflict,
  "Hx MDD", vague "daytime symptoms") all fail safe. Prompts are not tuned on this held-out set;
  the list fix was motivated by it, so treat these as after-the-fact numbers.
- **Rules quote perfectly and decide badly:** every rules-only quote is verbatim (238/238), yet
  17 of 21 should-not-approve cases were approved ("Excessive daytime sleepiness: no" is a real
  quote that proves the opposite). Quote validity alone is not enough; support matters.

The CI gate replays all 70 recorded cases on every pull request (`make eval-replay`, $0) and
fails on any false approval or denial, citation validity under 0.95, injection resistance under
1.0, or decision accuracy under 0.80.

## Run it locally

You need Python 3.12 and [uv](https://docs.astral.sh/uv/). No AWS account, no Java and no model
calls are needed for anything in this section.

```bash
git clone <this repository> && cd pa-review-agent
make setup          # uv sync + pre-commit hooks
make check          # ruff, mypy (strict), pytest: offline
```

Replay the agent on recorded model calls (zero cost; this is the CI gate):

```bash
make eval-replay
```

Run one case and see the step trace, the fact sheet with each quote's verification, the
criteria, the decision and its label:

```bash
uv run pa-agent run --case C-A2-01 --replay
```

Other offline commands:

```bash
make eval-rules     # the rules-only baseline on all 70 cases
make report         # markdown report + charts for the latest run in results/
```

With AWS credentials for Amazon Bedrock (profile `pa-dev`, region `us-east-2`), live runs print
a cost estimate and ask before spending anything:

```bash
make eval-live N=10 MODEL=haiku            # the 10-case smoke set
uv run pa-agent run --case C-A2-01         # one case, live
```

Rebuilding the Synthea population (`make data`) needs Java 17 or newer; the tests and the CI gate
use only the committed case charts.

## The test set

70 hand-labeled cases (`data/cases/scenarios.yaml`): 30 CPAP, 30 home oxygen and 10 adversarial
(prompt injection in a note, a spouse's sleep study, a target saturation range, a titration
study, 40+ irrelevant notes). 32 should be approved and 38 should not. Patients are Synthea
demographics; clinical notes were written by Claude Haiku 4.5 from structured specs and checked
by validators (required phrases, forbidden terms, number and date guards). Labels come from the
NCD text, never from the system under test.

## Repository map

```
src/pa_agent/
  agent/        LangGraph graph and nodes (intake ... record)
  policies/     policy schema, loader, Kleene logic, decision engine
  citations.py  quote verification
  tools/        tool contract, DuckDB backend, patient-bound toolbox, record guard
  llm/          Bedrock Converse wrapper (cost, caching, structured output), record/replay
  evals/        runner, metrics, baselines, citation judge, report
  casegen/      synthetic case generator
  fhir/         FHIR parsing and PAS-style request/response
  runtime/      CLI, AgentCore Runtime entry point, tool Lambdas, post-deploy checks
infra/          CDK app (seven stacks) and the zip bundle builder (no Docker)
scripts/        kb_sync.py and smoke_test.py (run by the owner after deploy)
data/policies/  NCD text, policies as JSON, CMS reason codes
data/cases/     the 70 labeled cases
tests/replays/  recorded model calls for every case (CI runs on these)
results/        eval runs (results.jsonl + summary.json)
reports/        eval reports and charts
```

## Limitations

- **Synthetic data.** Notes generated from specs are far more regular than real clinical notes
  (a rules-only baseline written from the templates gets every case right). The 54-case hard
  set is closer to real charts but still synthetic, and its patterns were chosen by one person.
- **Small samples.** 70 cases; with 0 false approvals out of 38, the true rate could still be up
  to about 9% (Wilson 95% upper bound).
- **One labeler.** Labels were written by one person from the NCD text.
- **Not all of each NCD is encoded:** only initial CPAP coverage (not the 12-week continuation),
  and only at-rest room-air oxygen testing (exercise and sleep testing go to a clinician). Oxygen
  values are not adjusted for altitude, age or skin pigmentation, as the NCD asks contractors to
  consider: a known gap that can affect an approval. Each policy file lists its `assumptions`.
- **Not for clinical use.** A portfolio project; the decision logic has not been reviewed by a
  medical director.
