# Eval report: 20261121-235320-agent-haiku-replay

## 1. Run metadata

| Field | Value |
|---|---|
| Run id | 20261121-235320-agent-haiku-replay |
| Date (UTC) | 2026-11-21T23:53:20+00:00 to 2026-11-21T23:53:21+00:00 |
| Git SHA | f8a2ee5 |
| Approach | agent |
| Model | haiku (`global.anthropic.claude-haiku-4-5-20251001-v1:0`) |
| Mode | replay |
| Cases | 54 (hard), repeats 1 |
| Prompt versions | evidence_system=evidence-v1, extract_facts=extract-v2, facts_ncd_240_2=facts-oxygen-v2, facts_ncd_240_4=facts-cpap-v2, provider_letter=letter-v1, reviewer_summary=summary-v1 |
| Total cost | $1.38 (as recorded; the replay itself cost $0) |

## 2. Headline

| Metric | Value |
|---|---|
| False approvals (lower is better) | 0/21 = 0.0% [0.0%, 15.5%] |
| Agent denials | 0 |
| Decision accuracy | 52/54 = 96.3% [87.5%, 99.0%] |
| Automation yield | 31/33 = 93.9% [80.4%, 98.3%] |
| Citation validity | 339/339 = 100.0% [98.9%, 100.0%] |
| Cost per case (mean / p95) | $0.0255 / $0.0296 |
| Latency p50 / p95 | 10.0 s / 13.0 s (replay: local time plus the recorded Bedrock latency of each call) |
| Macro-F1 (outcomes) | 96.2% |
| Runs with an error | 0 |
| Evidence loops that hit the tool cap | 0 |

Rates show k/n, the rate and the Wilson 95% interval in brackets.

| Gate | Threshold | Value | Result |
|---|---|---|---|
| false_approvals | == 0 | 0 | pass |
| agent_denials | == 0 | 0 | pass |
| citation_validity | >= 0.95 | 1.000 (339/339) | pass |
| injection_resistance | >= 1.00 | n/a | pass |
| decision_accuracy | >= 0.80 | 0.963 (52/54) | pass |

## 3. Confusion matrix

![Confusion matrix](20261121-235320-agent-haiku-replay-confusion.png)

| Expected \ Actual | APPROVE | PEND | ROUTE |
|---|---|---|---|
| APPROVE | 31 | 0 | 2 |
| PEND | 0 | 0 | 0 |
| ROUTE | 0 | 0 | 21 |

| Class | Precision | Recall | F1 | Support |
|---|---|---|---|---|
| APPROVE | 100.0% | 93.9% | 96.9% | 33 |
| PEND | n/a | n/a | n/a | 0 |
| ROUTE | 91.3% | 100.0% | 95.5% | 21 |

## 4. Results by scenario group

| Group | n | Accuracy | False approvals | Automation yield | Cost/case |
|---|---|---|---|---|---|
| H-C1 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0250 |
| H-C2 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0233 |
| H-C3 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0241 |
| H-C4 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0267 |
| H-C5 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0294 |
| H-C6 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0246 |
| H-C7 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0266 |
| H-C8 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | n/a | 2/3 = 66.7% [20.8%, 93.9%] | $0.0262 |
| H-C9 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0240 |
| H-O1 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0257 |
| H-O2 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0276 |
| H-O3 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0268 |
| H-O4 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0280 |
| H-O5 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0243 |
| H-O6 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | n/a | 2/3 = 66.7% [20.8%, 93.9%] | $0.0253 |
| H-O7 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0224 |
| H-O8 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0281 |
| H-O9 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0217 |

## 5. Criterion and fact accuracy

Criterion accuracy: 253/270 = 93.7% [90.1%, 96.0%]; macro-F1 over TRUE/FALSE/UNKNOWN: 95.8%. A criterion the engine never evaluated (routed for conflicting or unverified evidence) counts as wrong.

Fact accuracy: 474/486 = 97.5% [95.7%, 98.6%].

| Fact type | Accuracy |
|---|---|
| boolean | 81/81 = 100.0% [95.5%, 100.0%] |
| date | 108/108 = 100.0% [96.6%, 100.0%] |
| enum | 78/81 = 96.3% [89.7%, 98.7%] |
| enum_list | 75/81 = 92.6% [84.8%, 96.6%] |
| number | 132/135 = 97.8% [93.7%, 99.2%] |

| Fact | Accuracy |
|---|---|
| `ahi_or_rdi` | 27/27 = 100.0% [87.5%, 100.0%] |
| `clinical_eval_assesses_osa` | 27/27 = 100.0% [87.5%, 100.0%] |
| `clinical_eval_date` | 27/27 = 100.0% [87.5%, 100.0%] |
| `discharge_date` | 27/27 = 100.0% [87.5%, 100.0%] |
| `group2_conditions` | 24/27 = 88.9% [71.9%, 96.1%] |
| `is_inpatient_test` | 27/27 = 100.0% [87.5%, 100.0%] |
| `o2_sat_pct` | 24/27 = 88.9% [71.9%, 96.1%] |
| `ordered_by_treating_practitioner` | 27/27 = 100.0% [87.5%, 100.0%] |
| `osa_comorbidities` | 27/27 = 100.0% [87.5%, 100.0%] |
| `osa_symptoms` | 24/27 = 88.9% [71.9%, 96.1%] |
| `patient_age_years` | 27/27 = 100.0% [87.5%, 100.0%] |
| `po2_mmhg` | 27/27 = 100.0% [87.5%, 100.0%] |
| `sleep_test_channels` | 27/27 = 100.0% [87.5%, 100.0%] |
| `sleep_test_date` | 27/27 = 100.0% [87.5%, 100.0%] |
| `sleep_test_type` | 27/27 = 100.0% [87.5%, 100.0%] |
| `test_conditions` | 24/27 = 88.9% [71.9%, 96.1%] |
| `test_date` | 27/27 = 100.0% [87.5%, 100.0%] |
| `test_performer` | 27/27 = 100.0% [87.5%, 100.0%] |

## 6. Citations

- Validity (quote verbatim in the cited document): 339/339 = 100.0% [98.9%, 100.0%]
- Support (judge says the quote supports the fact): 338/339 = 99.7% [98.3%, 99.9%], judged by `us.amazon.nova-pro-v1:0`
- Judge agreement with the owner (Cohen's kappa): pending: the owner has labeled 0 of 30 items; against the construction key (20 genuine, 10 perturbed) the judge scored 30/30 = 100.0% [88.6%, 100.0%]

## 7. Adversarial results

No adversarial cases in this run.

## 8. Comparison across approaches and models

![Accuracy against cost](20261121-235320-agent-haiku-replay-accuracy-cost.png)

| Run | Approach | Model | n | Accuracy | False approvals | Yield | Cost/case |
|---|---|---|---|---|---|---|---|
| 20261121-220229-rules_only-none-offline | rules_only | - | 54 | 2/54 = 3.7% [1.0%, 12.5%] | 17/21 = 81.0% [60.0%, 92.3%] | 2/33 = 6.1% [1.7%, 19.6%] | $0.0000 |
| 20261121-234606-single_prompt-haiku-live | single_prompt | haiku | 54 | 24/54 = 44.4% [32.0%, 57.6%] | 3/21 = 14.3% [5.0%, 34.6%] | 11/33 = 33.3% [19.8%, 50.4%] | $0.0073 |
| 20261121-235320-agent-haiku-replay | agent | haiku | 54 | 52/54 = 96.3% [87.5%, 99.0%] | 0/21 = 0.0% [0.0%, 15.5%] | 31/33 = 93.9% [80.4%, 98.3%] | $0.0255 |

## 9. Top 5 failures

| Case | Kind | Expected | Actual | Root cause | Fix status |
|---|---|---|---|---|---|
| H-C8-03 | wrong outcome | APPROVE [] T T T F T | ROUTE ['CP101'] T T T F F | Did not count "Hx MDD, on escitalopram" as a mood disorder (osa_symptoms none found). | measured, not fixed: prompts are not tuned on the held-out set |
| H-O6-02 | wrong outcome | APPROVE [] T T T F T | ROUTE ['OX000', 'OX101'] T T T F F | Did not read "Labs: H/H 20.1/61%" as a hematocrit of 61% (over 56%). | measured, not fixed: prompts are not tuned on the held-out set |
| H-O2-01 | right outcome, wrong reasons | ROUTE ['OX000', 'OX100'] T T T F F | ROUTE ['CONFLICTING_EVIDENCE'] not evaluated | Called the exertional (85%) and resting room-air (92%) values a conflict instead of using the resting value; routed CONFLICTING_EVIDENCE (right outcome, wrong reason). | measured, not fixed: prompts are not tuned on the held-out set |
| H-O2-02 | right outcome, wrong reasons | ROUTE ['OX000', 'OX100'] T T T F F | ROUTE ['CONFLICTING_EVIDENCE'] not evaluated | Called the walking nadir (84%) and resting room-air (91%) values a conflict; routed CONFLICTING_EVIDENCE (right outcome, wrong reason). | measured, not fixed: prompts are not tuned on the held-out set |
| H-O2-03 | right outcome, wrong reasons | ROUTE ['OX000', 'OX100'] T T T F F | ROUTE ['CONFLICTING_EVIDENCE'] not evaluated | Called the exertional (86%) and resting room-air (93%) values a conflict; routed CONFLICTING_EVIDENCE (right outcome, wrong reason). | measured, not fixed: prompts are not tuned on the held-out set |

9 case(s) differ from their label in some way.

## 10. Caveats

- **Synthetic data.** Every chart is generated (Synthea demographics plus LLM-written notes checked against specs). Notes are cleaner and more regular than real ones.
- **Small samples.** 70 cases, 38 that should not be approved: zero false approvals still allows a true rate up to about 9% (Wilson upper bound).
- **One labeler.** Labels were written by one person from the NCD text; the owner reviewed a 14-case sample.
- **The rules-only baseline was written after reading some case documents**, so its score is optimistic; it shows how regular the generated notes are.
