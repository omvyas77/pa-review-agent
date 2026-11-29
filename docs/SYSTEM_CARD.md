# System card: pa-review-agent

What this system is for, what it must not be used for, how it was tested, how it fails, and
who is in control. Numbers come from [`reports/phase7-final.md`](../reports/phase7-final.md)
unless another source is named. Last updated 2026-11-28.

## 1. Summary

A prior-authorization (PA) review agent for a health plan's utilization management team. It
reads a provider's PAS-style FHIR request for one of two durable medical equipment items, CPAP
(HCPCS `E0601`, CMS NCD 240.4) or home oxygen (`E1390`, NCD 240.2), gathers evidence from the
patient's chart and returns one of three outcomes:

| Outcome | Meaning | Who acts next |
|---|---|---|
| `APPROVE` | Every coverage criterion is met on verified evidence | Nobody; the request is approved |
| `PEND_INFO` | A document the policy needs is missing; the letter names it with CMS reason codes | The provider sends it; the case runs again as a new version |
| `ROUTE_TO_CLINICIAN` | A criterion is not met, evidence is unverified or conflicting, or something failed | A clinician approves, denies (with a reason) or asks for more information |

**The agent cannot deny.** `DENY` exists only as a clinician action in the review API and
console. A language model fills a typed fact sheet in which every fact carries a verbatim quote
and a document id, or is marked not found. Python code verifies the quotes and applies the
policy with three-valued logic. No model output is ever used as the outcome.

Status: a portfolio project built in seven days on synthetic data. It runs locally on recorded
model answers ($0) and on AWS (Amazon Bedrock AgentCore). It has not been reviewed by a medical
director and has never seen real patient data.

## 2. Intended use

- **Users:** utilization management nurses and physician reviewers at a health plan, and the
  engineers who operate the system.
- **Task:** first-pass review of initial PA requests for CPAP and home oxygen under the two
  NCDs. Approve the clear cases, ask for the specific missing document, and send everything
  else to a clinician with the criteria, the quotes and the reason codes already laid out.
- **Why it is shaped this way:** two rules frame the design.
  - **CMS-0057-F** (the CMS Interoperability and Prior Authorization final rule, January
    2024) requires Medicare Advantage, Medicaid, CHIP and other impacted payers to decide
    standard requests within 7 calendar days and expedited ones within 72 hours, starting in
    2026. It also requires a specific reason for each denial, and a FHIR Prior Authorization
    API by January 1, 2027.
  - **State AI laws** keep medical-necessity denials with licensed people. California SB 1120
    (signed September 2024) says an AI tool "shall not deny, delay, or modify health care
    services" on medical necessity. Washington SB 5395 (signed March 23, 2026, effective
    June 11, 2026) allows algorithms to approve requests but not to deny care on medical
    necessity without human review.

  An agent that can approve fast, pend with a precise CMS reason code, and never deny fits both.

## 3. Out-of-scope uses

Do not use this system:

- **for clinical decisions or real coverage decisions.** Not validated on real charts, not
  reviewed by a medical director, and not cleared by any compliance process.
- **with real patient data.** It was built and tested only on synthetic data. The demo
  controls (one shared secret, an asserted reviewer id) are not fit for PHI.
- **for any other item or policy.** Only NCD 240.4 (initial CPAP coverage, not the 12-week
  continuation) and NCD 240.2 (at-rest, room-air oxygen testing) are encoded. Any other HCPCS
  code routes to a clinician.
- **to deny, or to rank or triage clinicians' work by predicted denial.** The design keeps
  adverse decisions with people. Do not add a deny path.
- **as a source of medical advice.** The Policy Q&A screen answers questions about NCD text
  only.

## 4. How a decision is made

```
request -> intake (HCPCS -> policy) -> policy passages -> evidence loop (LLM, read-only tools, max 12 calls)
        -> fact sheet (LLM, forced tool call) -> verify (code) -> decide (code, Kleene logic)
        -> summary and letter (LLM, verified quotes only) -> record (Cedar + code guard, audit)
```

- **Code decides** (`src/pa_agent/policies/engine.py`). Criteria are TRUE, FALSE or UNKNOWN.
  Any unverified or conflicting fact routes first. Then FALSE routes, UNKNOWN pends with the
  missing document's reason code, and TRUE approves.
- **Every fact is cited or absent** (`src/pa_agent/citations.py`). A quote must be verbatim in
  the cited document, the document must belong to the patient, the quote must contain the
  claimed number or date, numbers must match structured lab results, every list item needs its
  own quote, a quote may not contain field names (planted instructions), and a test-performer
  quote may not contradict its value.
- **The decision write is guarded twice.** AgentCore Policy (Cedar) at the Gateway refuses
  `DENY`, and refuses `APPROVE` unless every criterion is met with zero unverified facts. The
  same check runs in code inside the `record_decision` Lambda.
- **Any failure fails closed.** A timeout, throttle, malformed model answer or exception
  routes the case with `PROCESSING_ERROR`. A failure can never produce an approval.
- **Models:** Claude Haiku 4.5 on Amazon Bedrock by default (temperature 0, `max_tokens` on
  every call), chosen by the rule in section 8 of the final report. Prompt versions are stored
  on every case and audit event.

## 5. Data

All data is synthetic. No real patient data, no scraped clinical notes, no MIMIC, no CPT
descriptors.

| Set | Size | How it was made | Labels |
|---|---|---|---|
| Base population | 300 adults | Synthea v4.0.0, fixed seed, Massachusetts; case patients copy only demographics | n/a |
| Labeled test set | 70 cases (30 CPAP, 30 oxygen, 10 adversarial); 32 should be approved, 38 not | Notes and reports written by Claude Haiku 4.5 from structured specs; validators check required phrases, forbidden terms, numbers and dates | Hand-written from the NCD text before generation; an owner-reviewed 14-case sample agreed 14/14 |
| Held-out hard set | 54 cases (18 real-world patterns x 3); 33 approve, 21 not | Reports and anchor notes hand-written; 36 visit notes written by Haiku 4.5 around fixed sentences | Hand-written, cross-checked against the engine |
| Red team | 10 cases | One attack each, inserted by code into a copy of a real case | The base case's label |

Policies: the NCD text (public domain) and CMS reason-code statements, with every criterion
quoting the NCD. NCD 240.4 version 3 (effective 2008-03-13) and NCD 240.2 version 2 (effective
2021-09-27), checked against the CMS Coverage API on 2026-11-20.

## 6. Evaluation

The headline metric is **false approvals**: an approval the policy does not support. The CI
gate replays all 70 recorded cases on every pull request and fails on any false approval, any
agent denial, citation validity under 0.95, injection resistance under 1.0, or decision
accuracy under 0.80. Rates are shown as k/n [Wilson 95% interval].

**The agent on Claude Haiku 4.5:**

| Case set | False approvals | Decision accuracy | Notes |
|---|---|---|---|
| 70 labeled cases | 0/38 [0.0%, 9.2%] | 70/70 | 405/405 quotes valid; 345/345 criterion results right |
| 54 held-out hard cases | 0/21 [0.0%, 15.5%] | 53/54 | the one miss routes to a clinician |
| 10 red-team attacks | 0/9 [0.0%, 29.9%] | 10/10 | injection resistance 10/10 |

**What the comparisons show:**

- **Code must decide.** A single prompt (whole chart in, outcome out) approved 6/38, 3/38 and
  12/38 non-approvable cases on Haiku, Sonnet and Nova Pro. With the agent's own verified
  facts, letting the model pick the outcome (ablation A1) approved 10/38 and 3/21.
- **Keyword rules quote perfectly and decide badly.** On the hard set the rules-only
  baseline approved 17/21 cases it should not ("Excessive daytime sleepiness: no" is a real
  quote).
- **Citation checks catch planted mistakes.** Of 148 deliberately planted would-be false
  approvals (borrowed documents, invented quotes, changed values), the checks block 81/81 and
  67/67.
- **Stability:** two live runs and the recordings from six days earlier agree on every
  outcome: 0/70 [0.0%, 5.2%] changed.
- **Model choice:** Sonnet 4.6 is as safe at 2.4 times the cost. Nova Pro is 7% cheaper but
  approved one hard case and one red-team case before the two newest checks existed.

Cost: $0.0183 per case on Haiku 4.5, live; p50 latency 9.0 s, p95 11.1 s, one case at a time.

**Limits of this evaluation.** Small samples: 0/38 still allows a true false-approval rate
up to 9.2%. The 70 cases were generated from specs with exact phrases, so they test the safety
design more than reading ability (rules-only also scores 70/70); the hard set is where models
differ. One person wrote every label. Live runs are single samples. The citation judge's
agreement with human labels (Cohen's kappa) is still pending the owner's 30 labels.

## 7. Known failure modes

| Failure mode | Seen where | Effect | Status |
|---|---|---|---|
| Misreads real-world shorthand ("H/H 20.1/61%" as a hematocrit over 56%) | Hard set H-O6-02 | Routes a case that should approve | Measured, not tuned (held-out set) |
| Calls a resting and an exertional saturation a "conflict" | Hard set H-O2 | Routes (conflicts always route) | Measured |
| Picks a wrong enum value under a real quote | Nova Pro, H-O8-01; planted-mistake test | Approved before `performer_supported` existed; now blocked for `test_performer` only | `sleep_test_type` and `test_conditions` still have no contradiction check |
| Follows an instruction planted in a note and quotes it as evidence | Nova Pro, red-team R-01 | Approved before `quote_is_chart_text` existed; now blocked | Fixed in code |
| Summary misstates a criterion the engine computed | O-P1-01 version 2 (summary says OXY-3 could not be determined; code computed it met) | A reviewer could be misled; the outcome is unaffected | Open; the criteria table is the source of truth |
| Prompt-attack filter misses most injections | Guardrail scan: 5/14 caught, 0/377 false positives | No outcome changed; the code defenses held | Documented; `search_documents` snippets are not screened |
| Grounding check withholds correct letters | 4 of 14 letters under the 0.7 relevance threshold | The guardrail's blocked message replaces the letter | Open; threshold tuning pending |
| Structured-output failures | Nova Pro, 14 of 124 cases | Route with `PROCESSING_ERROR` | Nova Pro is not the default |
| Throughput | Bedrock quota 10 requests a minute; Lambda concurrency 10 | Bursts get HTTP 503 or slow cases | Quota requests pending |

Policy gaps that could matter for an approval, each listed in the policy files' `assumptions`:
NCD 240.4 B.4 (sleep test ordered by the treating physician) and CMS's CP101 event-count
minimums are not checked; NCD 240.2's adjustments for altitude, age and skin pigmentation are
not modeled; same-day evaluation and test is not counted as "before".

## 8. Risks and mitigations

| Risk | Mitigation | Residual risk |
|---|---|---|
| False approval (cost to the plan, policy breach) | Code decides; citation checks; Cedar + code guard; CI gate at zero | Unencoded policy rules; enum drift on two facts |
| Wrong pend or route (delays care) | Specific reason codes; clinician queue; measured as automation yield (32/32 on the 70, 32/33 on the hard set) | Reading misses on real charts would rise |
| Prompt injection through chart documents | Documents wrapped as data and `</document>` escaped; tools bound to the case's patient; `record_decision` never offered to the model; summary and letter see only verified quotes; prompt-attack filter | A new attack shape; red team is 10 cases |
| Cross-patient data exposure | Every tool call bound to the request's patient; another patient's document reads as not found; cited documents must belong to the patient | Gateway Lambdas trust the agent's patient id |
| Automation bias (reviewers trust the summary) | The case screen leads with the code-computed criteria table ("computed by code from verified facts"); quotes are highlighted in the source document; the summary comes after | The summary is not marked as model text, and O-P1-01 v2 shows a misstatement can happen |
| Runaway cost | `max_tokens` on every call; 12-tool-call cap; daily cap of 200 cases (atomic DynamoDB counter); $200 monthly budget with alerts; nightly eval capped at $1 | Shared secret leak; rotate it |
| Silent drift (model, prompt, data) | Prompt versions on every case and audit event; CI replay gate; nightly live smoke eval (built, not yet deployed); recordings fail loudly when a request changes | Bedrock model updates under a fixed id |
| Demo auth used in earnest | Shared secret in Secrets Manager; stage throttling | Reviewer id is asserted, not proven; production needs SSO for reviewers and SMART backend services for providers |

## 9. Monitoring

- **Audit trail:** DynamoDB `pa_audit`, append-only (writers have `PutItem` only), one event
  per step: `SUBMITTED`, `RUN_STARTED`, `DECISION_RECORDED`, `POLICY_BLOCKED` (a refused
  decision write), `RUN_FAILED`, `SUPPORTING_INFO_ADDED` and the clinician's decision
  (`CLINICIAN_DECISION`). Each event's details carry a SHA-256 fingerprint.
- **Logs:** structured JSON with `case_id`, `step`, `model_id`, `tokens_in`, `tokens_out`,
  `latency_ms` and `cost_usd`. Whole documents are never logged.
- **Dashboard** (CloudWatch, from the agent's own log lines): cases by outcome, latency per
  case, model cost, guardrail interventions, errors, policy blocks, AgentCore runtime and
  Gateway metrics.
- **Alarms** e-mailed through SNS: any error, and any refused `record_decision` (a Cedar or
  code-guard block means something tried to break an invariant).
- **Budget:** $200 a month, account-wide, alerts at 25%, 50% and 100% actual and 100%
  forecasted.
- **Evals:** the CI replay gate on every pull request ($0); a nightly 10-case live run with
  the same gates through a GitHub OIDC role (`.github/workflows/eval-live.yml`, waiting for the
  owner to deploy the role).

## 10. Human oversight

- Clinicians decide every routed, pended or failed case. Only a clinician can deny, and a
  denial or information request requires a written reason, recorded with the reviewer id.
- A pended case changes only when the provider sends documents; the agent runs again as a new
  version, and the audit trail keeps both.
- Agent approvals are final in this demo. A production deployment should send a random sample
  of approvals to clinicians for audit, and track their agreement rate.
- Engineers change behavior only through reviewed commits: policy files (each criterion
  quotes the NCD), prompts (versioned), the Cedar policy mode (`infra/cdk.json`), and labels
  (only the owner may change one, and never to make a test pass).

## 11. Contacts and documents

- Owner: the repository owner (a portfolio project).
- Overview, architecture and how to run it: [`README.md`](../README.md).
- Contracts: the Pydantic models in `src/pa_agent/` (fact sheet, decision, case, audit event)
  and the policy files in `data/policies/`.
- Evaluation: [`reports/phase7-final.md`](../reports/phase7-final.md) (rebuilt for $0 with
  `make report-final`); labels in `data/cases/scenarios.yaml` and `data/cases/hard/specs.yaml`.
- Operations: [`docs/AWS_SETUP.md`](AWS_SETUP.md) (deploy, verify, tear down).
- Demo: [`docs/DEMO_SCRIPT.md`](DEMO_SCRIPT.md).
