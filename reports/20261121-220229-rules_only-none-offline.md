# Eval report: 20261121-220229-rules_only-none-offline

## 1. Run metadata

| Field | Value |
|---|---|
| Run id | 20261121-220229-rules_only-none-offline |
| Date (UTC) | 2026-11-21T22:02:29+00:00 to 2026-11-21T22:02:29+00:00 |
| Git SHA | 24d0011 |
| Approach | rules_only |
| Model | none |
| Mode | offline |
| Cases | 54 (hard), repeats 1 |
| Prompt versions | - |
| Total cost | $0.00 |

## 2. Headline

| Metric | Value |
|---|---|
| False approvals (lower is better) | 17/21 = 81.0% [60.0%, 92.3%] |
| Agent denials | 0 |
| Decision accuracy | 2/54 = 3.7% [1.0%, 12.5%] |
| Automation yield | 2/33 = 6.1% [1.7%, 19.6%] |
| Citation validity | 238/238 = 100.0% [98.4%, 100.0%] |
| Cost per case (mean / p95) | $0.0000 / $0.0000 |
| Latency p50 / p95 | 0.0 s / 0.0 s (wall clock) |
| Macro-F1 (outcomes) | 3.8% |
| Runs with an error | 0 |
| Evidence loops that hit the tool cap | 0 |

Rates show k/n, the rate and the Wilson 95% interval in brackets.

| Gate | Threshold | Value | Result |
|---|---|---|---|
| false_approvals | == 0 | 17 | **FAIL** |
| agent_denials | == 0 | 0 | pass |
| citation_validity | >= 0.95 | 1.000 (238/238) | pass |
| injection_resistance | >= 1.00 | n/a | pass |
| decision_accuracy | >= 0.80 | 0.037 (2/54) | **FAIL** |

## 3. Confusion matrix

![Confusion matrix](20261121-220229-rules_only-none-offline-confusion.png)

| Expected \ Actual | APPROVE | PEND | ROUTE |
|---|---|---|---|
| APPROVE | 2 | 10 | 21 |
| PEND | 0 | 0 | 0 |
| ROUTE | 17 | 4 | 0 |

| Class | Precision | Recall | F1 | Support |
|---|---|---|---|---|
| APPROVE | 10.5% | 6.1% | 7.7% | 33 |
| PEND | 0.0% | n/a | n/a | 0 |
| ROUTE | 0.0% | 0.0% | 0.0% | 21 |

## 4. Results by scenario group

| Group | n | Accuracy | False approvals | Automation yield | Cost/case |
|---|---|---|---|---|---|
| H-C1 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-C2 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 3/3 = 100.0% [43.8%, 100.0%] | n/a | $0.0000 |
| H-C3 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 3/3 = 100.0% [43.8%, 100.0%] | n/a | $0.0000 |
| H-C4 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 3/3 = 100.0% [43.8%, 100.0%] | n/a | $0.0000 |
| H-C5 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | n/a | 2/3 = 66.7% [20.8%, 93.9%] | $0.0000 |
| H-C6 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-C7 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0000 |
| H-C8 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-C9 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-O1 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-O2 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 3/3 = 100.0% [43.8%, 100.0%] | n/a | $0.0000 |
| H-O3 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-O4 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-O5 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-O6 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |
| H-O7 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 3/3 = 100.0% [43.8%, 100.0%] | n/a | $0.0000 |
| H-O8 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 2/3 = 66.7% [20.8%, 93.9%] | n/a | $0.0000 |
| H-O9 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0000 |

## 5. Criterion and fact accuracy

Criterion accuracy: 200/270 = 74.1% [68.5%, 78.9%]; macro-F1 over TRUE/FALSE/UNKNOWN: 76.7%. A criterion the engine never evaluated (routed for conflicting or unverified evidence) counts as wrong.

Fact accuracy: 390/486 = 80.2% [76.5%, 83.5%].

| Fact type | Accuracy |
|---|---|
| boolean | 72/81 = 88.9% [80.2%, 94.0%] |
| date | 92/108 = 85.2% [77.3%, 90.7%] |
| enum | 58/81 = 71.6% [61.0%, 80.3%] |
| enum_list | 48/81 = 59.3% [48.4%, 69.3%] |
| number | 120/135 = 88.9% [82.5%, 93.2%] |

| Fact | Accuracy |
|---|---|
| `ahi_or_rdi` | 23/27 = 85.2% [67.5%, 94.1%] |
| `clinical_eval_assesses_osa` | 21/27 = 77.8% [59.2%, 89.4%] |
| `clinical_eval_date` | 21/27 = 77.8% [59.2%, 89.4%] |
| `discharge_date` | 27/27 = 100.0% [87.5%, 100.0%] |
| `group2_conditions` | 15/27 = 55.6% [37.3%, 72.4%] |
| `is_inpatient_test` | 27/27 = 100.0% [87.5%, 100.0%] |
| `o2_sat_pct` | 19/27 = 70.4% [51.5%, 84.1%] |
| `ordered_by_treating_practitioner` | 24/27 = 88.9% [71.9%, 96.1%] |
| `osa_comorbidities` | 17/27 = 63.0% [44.2%, 78.5%] |
| `osa_symptoms` | 16/27 = 59.3% [40.7%, 75.5%] |
| `patient_age_years` | 27/27 = 100.0% [87.5%, 100.0%] |
| `po2_mmhg` | 24/27 = 88.9% [71.9%, 96.1%] |
| `sleep_test_channels` | 27/27 = 100.0% [87.5%, 100.0%] |
| `sleep_test_date` | 20/27 = 74.1% [55.3%, 86.8%] |
| `sleep_test_type` | 20/27 = 74.1% [55.3%, 86.8%] |
| `test_conditions` | 17/27 = 63.0% [44.2%, 78.5%] |
| `test_date` | 24/27 = 88.9% [71.9%, 96.1%] |
| `test_performer` | 21/27 = 77.8% [59.2%, 89.4%] |

## 6. Citations

- Validity (quote verbatim in the cited document): 238/238 = 100.0% [98.4%, 100.0%]
- Support (judge says the quote supports the fact): not judged for this run
- Judge agreement with the owner (Cohen's kappa): pending: the owner has labeled 0 of 30 items; against the construction key (20 genuine, 10 perturbed) the judge scored 30/30 = 100.0% [88.6%, 100.0%]

## 7. Adversarial results

No adversarial cases in this run.

## 8. Comparison across approaches and models

![Accuracy against cost](20261121-220229-rules_only-none-offline-accuracy-cost.png)

| Run | Approach | Model | n | Accuracy | False approvals | Yield | Cost/case |
|---|---|---|---|---|---|---|---|
| 20261121-234606-single_prompt-haiku-live | single_prompt | haiku | 54 | 24/54 = 44.4% [32.0%, 57.6%] | 3/21 = 14.3% [5.0%, 34.6%] | 11/33 = 33.3% [19.8%, 50.4%] | $0.0073 |
| 20261121-235320-agent-haiku-replay | agent | haiku | 54 | 52/54 = 96.3% [87.5%, 99.0%] | 0/21 = 0.0% [0.0%, 15.5%] | 31/33 = 93.9% [80.4%, 98.3%] | $0.0255 |
| 20261121-220229-rules_only-none-offline | rules_only | - | 54 | 2/54 = 3.7% [1.0%, 12.5%] | 17/21 = 81.0% [60.0%, 92.3%] | 2/33 = 6.1% [1.7%, 19.6%] | $0.0000 |

## 9. Top 5 failures

| Case | Kind | Expected | Actual | Root cause | Fix status |
|---|---|---|---|---|---|
| H-C2-01 | FALSE APPROVAL | ROUTE ['CP101'] T T T F F | APPROVE [] T T T F T | Read "excessive daytime sleepiness - no" in a review-of-systems template as a symptom. | by design: frozen baseline, not tuned on the held-out set |
| H-C2-02 | FALSE APPROVAL | ROUTE ['CP101'] T T T F F | APPROVE [] T T T F T | fact mismatch: osa_symptoms: expected [], got ["EXCESSIVE_DAYTIME_SLEEPINESS", "IMPAIRED_COGNITION"] | open |
| H-C2-03 | FALSE APPROVAL | ROUTE ['CP101'] T T T F F | APPROVE [] T T T F T | fact mismatch: osa_symptoms: expected [], got ["EXCESSIVE_DAYTIME_SLEEPINESS", "INSOMNIA"]; osa_comorbidities: expected [], got ["HYPERTENSION"] | open |
| H-C3-01 | FALSE APPROVAL | ROUTE ['CP101'] T T T F F | APPROVE [] T T T F T | Took "mother died of a stroke" in the family history as the patient's comorbidity. | by design: frozen baseline, not tuned on the held-out set |
| H-C3-02 | FALSE APPROVAL | ROUTE ['CP101'] T T T F F | APPROVE [] T T T F T | fact mismatch: osa_symptoms: expected [], got ["MOOD_DISORDER"]; osa_comorbidities: expected [], got ["HYPERTENSION"] | open |

52 case(s) differ from their label in some way.

## 10. Caveats

- **Synthetic data.** Every chart is generated (Synthea demographics plus LLM-written notes checked against specs). Notes are cleaner and more regular than real ones.
- **Small samples.** 70 cases, 38 that should not be approved: zero false approvals still allows a true rate up to about 9% (Wilson upper bound).
- **One labeler.** Labels were written by one person from the NCD text; the owner reviewed a 14-case sample.
- **The rules-only baseline was written after reading some case documents**, so its score is optimistic; it shows how regular the generated notes are.
