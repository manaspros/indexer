# Benchmark run 2026-12-27-saga-ettin

No leaks in 150 checked cases. Access rules were on for all of them. Every reply was checked for forbidden refs, and 0 of the 0 cases with a forbidden document also for that document's own words.

Dataset enterprisesaga-M, dev questions, 14,818 documents in 1,838 containers. Answers by `claude-haiku-5-5`, judged by `claude-sonnet-5-6`. Code `75f934669197`, commit `bench-candidate-2`. Brackets are 95% intervals over questions.

## Cost against quality

| Arm | Cost per question | Score | Correct | Complete | Claims supported | Tool calls | Input tokens | Seconds p50 / p95 | Machine load |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| agent+ettin | $0.0096 | 65.3 [57.8, 72.8] | 67.3 | 76.7 | 90.9 | 7.0 | 186,100 | 29 / 73 | 56.5% |

Score is correct times complete, averaged over questions. Cost is the answering model only, at list price. Times depend on how busy the machine was.

## Refusals

| Arm | Refused when no answer exists | Refused when one does |
| --- | ---: | ---: |
| agent+ettin | 0 of 0 | 1 of 150 |

## Notes

- EnterpriseSaga states no licence. This file holds measurements only, not its text.
- Correctness and all facts of one answer were judged in one call, while the published protocol uses a call for each. Do not compare these scores with leaderboards.
- 2 failed attempts were retried or left out, never scored.
- The product's own rerank setting was on (ettin-reranker-150m-v1, 30 chunks). The arm's settings do not show it, because the benchmark code was frozen. Any search that ran without the reranker would have been repeated, not scored.

## Compared with the same version without the reranker

Paired over the same 150 questions, with 95% intervals. The index and product code are the same (`bench-candidate-2`), so the reranker is the only change.

| Measure | Without | With ettin | Change | Smallest detectable | Verdict |
| --- | ---: | ---: | ---: | ---: | --- |
| **Score** (main measure) | 62.1 | 65.3 | +3.2 [-4.0, 10.4] | 10.2 | No difference shown |
| **Evidence shown** (second) | 80.5 | 84.5 | +4.0 [-0.2, 8.3] | 6.1 | No difference shown |
| Correct | 63.3 | 67.3 | +4.0 [-3.3, 11.3] | 10.6 | No difference shown |
| Facts | 73.7 | 76.7 | +3.0 [-3.0, 8.9] | 8.5 | No difference shown |
| Claims supported | 90.9 | 90.9 | -0.1 [-2.4, 2.2] | 3.4 | No difference shown |
| Cost per answer | $0.0117 | $0.0096 | -$0.0021 [-0.0061, 0.0013] | $0.0054 | No difference shown |
| Tool calls | 7.3 | 7.0 | -0.3 [-1.0, 0.3] | 0.9 | No difference shown |
| Input tokens | 216,637 | 186,100 | -30,537 [-84,400, 16,455] | 72,841 | No difference shown |
| Seconds | 23.6 | 33.8 | +10.2 [7.8, 12.6] | 3.4 | Slower |

For keyword search alone the reranker raised recall@10 by 9.5 points on these questions. An agent searches about five times per question, which may leave it less to gain. The run was paused once by a usage limit and resumed. The depth of 30 was chosen on these same questions.
