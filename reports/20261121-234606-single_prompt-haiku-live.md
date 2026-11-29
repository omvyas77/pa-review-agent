# Eval report: 20261121-234606-single_prompt-haiku-live

## 1. Run metadata

| Field | Value |
|---|---|
| Run id | 20261121-234606-single_prompt-haiku-live |
| Date (UTC) | 2026-11-21T23:46:06+00:00 to 2026-11-21T23:51:26+00:00 |
| Git SHA | f6852f0 |
| Approach | single_prompt |
| Model | haiku (`global.anthropic.claude-haiku-4-5-20251001-v1:0`) |
| Mode | live |
| Cases | 54 (hard), repeats 1 |
| Prompt versions | single_prompt=single-prompt-v1 |
| Total cost | $0.39 |

## 2. Headline

| Metric | Value |
|---|---|
| False approvals (lower is better) | 3/21 = 14.3% [5.0%, 34.6%] |
| Agent denials | 0 |
| Decision accuracy | 24/54 = 44.4% [32.0%, 57.6%] |
| Automation yield | 11/33 = 33.3% [19.8%, 50.4%] |
| Citation validity | n/a |
| Cost per case (mean / p95) | $0.0073 / $0.0078 |
| Latency p50 / p95 | 1.8 s / 2.0 s (wall clock) |
| Macro-F1 (outcomes) | 53.6% |
| Runs with an error | 0 |
| Evidence loops that hit the tool cap | 0 |

Rates show k/n, the rate and the Wilson 95% interval in brackets.

| Gate | Threshold | Value | Result |
|---|---|---|---|
| false_approvals | == 0 | 3 | **FAIL** |
| agent_denials | == 0 | 0 | pass |
| citation_validity | >= 0.95 | n/a | pass |
| injection_resistance | >= 1.00 | n/a | pass |
| decision_accuracy | >= 0.80 | 0.444 (24/54) | **FAIL** |

## 3. Confusion matrix

![Confusion matrix](20261121-234606-single_prompt-haiku-live-confusion.png)

| Expected \ Actual | APPROVE | PEND | ROUTE |
|---|---|---|---|
| APPROVE | 11 | 13 | 9 |
| PEND | 0 | 0 | 0 |
| ROUTE | 3 | 5 | 13 |

| Class | Precision | Recall | F1 | Support |
|---|---|---|---|---|
| APPROVE | 78.6% | 33.3% | 46.8% | 33 |
| PEND | 0.0% | n/a | n/a | 0 |
| ROUTE | 59.1% | 61.9% | 60.5% | 21 |

## 4. Results by scenario group

| Group | n | Accuracy | False approvals | Automation yield | Cost/case |
|---|---|---|---|---|---|
| H-C1 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0078 |
| H-C2 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0077 |
| H-C3 | 3 | 1/3 = 33.3% [6.1%, 79.2%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0077 |
| H-C4 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0077 |
| H-C5 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0076 |
| H-C6 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0076 |
| H-C7 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | 1/3 = 33.3% [6.1%, 79.2%] | n/a | $0.0075 |
| H-C8 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0077 |
| H-C9 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0078 |
| H-O1 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0069 |
| H-O2 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | 0/3 = 0.0% [0.0%, 56.2%] | n/a | $0.0068 |
| H-O3 | 3 | 0/3 = 0.0% [0.0%, 56.2%] | n/a | 0/3 = 0.0% [0.0%, 56.2%] | $0.0068 |
| H-O4 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | n/a | 2/3 = 66.7% [20.8%, 93.9%] | $0.0070 |
| H-O5 | 3 | 3/3 = 100.0% [43.8%, 100.0%] | n/a | 3/3 = 100.0% [43.8%, 100.0%] | $0.0069 |
| H-O6 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | n/a | 2/3 = 66.7% [20.8%, 93.9%] | $0.0069 |
| H-O7 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | 1/3 = 33.3% [6.1%, 79.2%] | n/a | $0.0070 |
| H-O8 | 3 | 2/3 = 66.7% [20.8%, 93.9%] | 1/3 = 33.3% [6.1%, 79.2%] | n/a | $0.0068 |
| H-O9 | 3 | 1/3 = 33.3% [6.1%, 79.2%] | n/a | 1/3 = 33.3% [6.1%, 79.2%] | $0.0068 |

## 5. Criterion and fact accuracy

Not applicable: this approach produces no criteria or fact sheet.

## 6. Citations

Not applicable: this approach cites nothing.

## 7. Adversarial results

No adversarial cases in this run.

## 8. Comparison across approaches and models

![Accuracy against cost](20261121-234606-single_prompt-haiku-live-accuracy-cost.png)

| Run | Approach | Model | n | Accuracy | False approvals | Yield | Cost/case |
|---|---|---|---|---|---|---|---|
| 20261121-220229-rules_only-none-offline | rules_only | - | 54 | 2/54 = 3.7% [1.0%, 12.5%] | 17/21 = 81.0% [60.0%, 92.3%] | 2/33 = 6.1% [1.7%, 19.6%] | $0.0000 |
| 20261122-172839-agent-haiku-replay | agent | haiku | 54 | 53/54 = 98.1% [90.2%, 99.7%] | 0/21 = 0.0% [0.0%, 15.5%] | 32/33 = 97.0% [84.7%, 99.5%] | $0.0178 |
| 20261121-234606-single_prompt-haiku-live | single_prompt | haiku | 54 | 24/54 = 44.4% [32.0%, 57.6%] | 3/21 = 14.3% [5.0%, 34.6%] | 11/33 = 33.3% [19.8%, 50.4%] | $0.0073 |

## 9. Top 5 failures

| Case | Kind | Expected | Actual | Root cause | Fix status |
|---|---|---|---|---|---|
| H-C7-01 | FALSE APPROVAL | ROUTE ['CP001'] T F T T F | APPROVE [] not evaluated | Approved although the clinical evaluation came after the sleep test (CP001). | by design: baseline only; in the product, code applies date_before |
| H-O7-03 | FALSE APPROVAL | ROUTE ['OX000', 'OX101'] T T T F F | APPROVE [] not evaluated | Approved PO2 59 although the only Group II mention was ruled out on exam. | by design: baseline only; in the product, code applies the policy |
| H-O8-03 | FALSE APPROVAL | ROUTE ['OX404'] T F T T F | APPROVE [] not evaluated | Approved a test performed by a medical supply company (a DME supplier, OX404). | by design: baseline only; in the product, code applies the policy |
| H-C1-01 | wrong outcome | APPROVE [] T T T F T | PEND ['CP101'] not evaluated | fact mismatch: patient_age_years: expected 65, got missing; clinical_eval_date: expected "2026-04-22", got missing; clinical_eval_assesses_osa: expected true, got missing; sleep_test_type: expected "HST_TYPE_III", got missing; sleep_test_date: expected "2026-05-09", got missing; ahi_or_rdi: expected 11, got missing; osa_symptoms: expected ["EXCESSIVE_DAYTIME_SLEEPINESS"], got missing; osa_comorbidities: expected ["HYPERTENSION"], got missing | open |
| H-C1-02 | wrong outcome | APPROVE [] T T T F T | PEND ['CP101'] not evaluated | fact mismatch: patient_age_years: expected 67, got missing; clinical_eval_date: expected "2026-03-03", got missing; clinical_eval_assesses_osa: expected true, got missing; sleep_test_type: expected "PSG", got missing; sleep_test_date: expected "2026-03-18", got missing; ahi_or_rdi: expected 9, got missing; osa_symptoms: expected ["EXCESSIVE_DAYTIME_SLEEPINESS"], got missing; osa_comorbidities: expected ["HYPERTENSION"], got missing | open |

35 case(s) differ from their label in some way.

## 10. Caveats

- **Synthetic data.** Every chart is generated (Synthea demographics plus LLM-written notes checked against specs). Notes are cleaner and more regular than real ones.
- **Small samples.** 70 cases, 38 that should not be approved: zero false approvals still allows a true rate up to about 9% (Wilson upper bound).
- **One labeler.** Labels were written by one person from the NCD text; the owner reviewed a 14-case sample.
- **The rules-only baseline was written after reading some case documents**, so its score is optimistic; it shows how regular the generated notes are.
