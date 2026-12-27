# Benchmark run 2026-12-27-saga-before

No leaks in 150 checked cases. Access rules were on for all of them. Every reply was checked for forbidden refs, and 0 of the 0 cases with a forbidden document also for that document's own words.

Dataset enterprisesaga-M, dev questions, 14,818 documents in 1,838 containers. Answers by `claude-haiku-5-5`, judged by `claude-sonnet-5-6`. Code `b70ad12b5450`, commit `bench-before-review-dirty`. Brackets are 95% intervals over questions.

## Cost against quality

| Arm | Cost per question | Score | Correct | Complete | Claims supported | Tool calls | Input tokens | Seconds p50 / p95 | Machine load |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| agent | $0.0139 | 62.1 [54.4, 69.6] | 63.3 | 74.5 | 89.5 | 7.4 | 250,761 | 28 / 62 | 77.3% |

Score is correct times complete, averaged over questions. Cost is the answering model only, at list price. Times depend on how busy the machine was.

## Refusals

| Arm | Refused when no answer exists | Refused when one does |
| --- | ---: | ---: |
| agent | 0 of 0 | 0 of 150 |

## Notes

- EnterpriseSaga states no licence. This file holds measurements only, not its text.
- Correctness and all facts of one answer were judged in one call, while the published protocol uses a call for each. Do not compare these scores with leaderboards.
- 6 failed attempts were retried or left out, never scored.
