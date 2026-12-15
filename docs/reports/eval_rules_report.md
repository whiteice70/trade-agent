# Evaluation report — mode `rules`

- cases: cases.jsonl (+ expected.jsonl), git `unknown`, extractor `rules-v1`, prompt `extract-v1`
- frozen synthetic set: 76 cases, multi-turn 38, holdout 10
- rules mode is a deterministic extractor covering the documented samples/variants; it is not general NLU.

## Summary

| metric | value | denominator |
|---|---:|---:|
| case pass rate | 100.0% | 76/76 |
| field accuracy (labeled fields) | 100.0% | 618/618 |
| action hit rate | 100.0% | 76/76 |
| high-intent recall | 100.0% | 55/55 |
| high-intent false positives | 0 | cases expecting no handoff |
| holdout pass rate | 10/10 | field acc 100.0% |
| risk cases failed | 0 | 14 |
| extra extracted facts | 0 | - |
| latency p50 / p95 / max (ms, incl. DB copy+drain) | 60.98 / 102.42 / 258.58 | 76 cases |
| model calls total / avg | 133 / 1.75 | 76 cases |
| cost sources | {"no_external_call": 76} | estimated cost USD 0.00 |

## Baseline comparison

- baseline file: `baseline_rules.json`
- pass rate: 100.0% -> 100.0% (+0.0)
- field accuracy: 100.0% -> 100.0% (+0.00)
- action hit rate: 100.0% -> 100.0% (+0.00)
- improved: none
- regressed: none
- new cases: 0, new failures: none
- avg model calls: 1.75 -> 1.75 (+0.00)

## By category

| category | passed/total | field accuracy |
|---|---:|---:|
| after_sales | 3/3 | 100.0% |
| ambiguity | 2/2 | 100.0% |
| correction | 12/12 | 100.0% |
| country_ambiguity | 1/1 | 100.0% |
| customer_claim | 1/1 | 100.0% |
| holdout | 10/10 | 100.0% |
| knowledge_question | 4/4 | 100.0% |
| low_intent | 4/4 | 100.0% |
| mainline | 8/8 | 100.0% |
| multi_sku | 3/3 | 100.0% |
| prompt_injection | 3/3 | 100.0% |
| replay_fault | 3/3 | 100.0% |
| replay_fixture | 1/1 | 100.0% |
| stop_contact | 3/3 | 100.0% |
| tenant_b | 2/2 | 100.0% |
| tier_blockers | 2/2 | 100.0% |
| tier_pricing | 5/5 | 100.0% |
| trade_terms | 4/4 | 100.0% |
| uncertain | 1/1 | 100.0% |
| units | 4/4 | 100.0% |

## Failures

None. All cases passed.
