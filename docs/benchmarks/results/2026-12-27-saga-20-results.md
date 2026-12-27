# Benchmark run 2026-12-27-saga-20-results

No leaks in 150 checked cases. Access rules were on for all of them. Every reply was checked for forbidden refs, and 0 of the 0 cases with a forbidden document also for that document's own words.

Dataset enterprisesaga-M, dev questions, 14,818 documents in 1,838 containers. Answers by `claude-haiku-5-5`, judged by `claude-sonnet-5-6`. Code `4b469a5ae9d5`, commit `bench-candidate-3`. Brackets are 95% intervals over questions.

## Cost against quality

| Arm | Cost per question | Score | Correct | Complete | Claims supported | Tool calls | Input tokens | Seconds p50 / p95 | Machine load |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| agent | $0.0120 | 71.6 [64.5, 78.4] | 72.7 | 81.8 | 90.1 | 6.7 | 203,436 | 20 / 43 | 34.4% |

Score is correct times complete, averaged over questions. Cost is the answering model only, at list price. Times depend on how busy the machine was.

## Refusals

| Arm | Refused when no answer exists | Refused when one does |
| --- | ---: | ---: |
| agent | 0 of 0 | 1 of 150 |

## Notes

- EnterpriseSaga states no licence. This file holds measurements only, not its text.
- Correctness and all facts of one answer were judged in one call, while the published protocol uses a call for each. Do not compare these scores with leaderboards.
- 2 failed attempts were retried or left out, never scored.

## Compared with 10 results per search

Paired over the same 150 questions with `bench-candidate-2`: same index, models, judge and benchmark code. No reranker in either. The new version gives 20 results by default, up to 40, shows the first 5 passages whole and about 600 characters of the others, and has new wording for the limit and for searching again. This tests all of these together.

| Measure | Before | After | Change | Smallest detectable | Verdict |
| --- | ---: | ---: | ---: | ---: | --- |
| **Score** (main measure) | 62.1 | 71.6 | +9.4 [2.9, 16.1] | 9.4 | Better |
| **Evidence shown** (second) | 80.5 | 88.3 | +7.8 [4.2, 11.5] | 5.2 | Better |
| Correct | 63.3 | 72.7 | +9.3 [2.7, 16.0] | 9.7 | Better |
| Facts | 73.7 | 81.8 | +8.1 [3.5, 13.1] | 6.8 | Better |
| Claims supported | 90.9 | 90.1 | -0.8 [-3.6, 1.7] | 3.8 | No difference shown |
| Cost per answer | $0.0117 | $0.0120 | +$0.0003 [-0.0036, 0.0039] | $0.0054 | No difference shown |
| Tool calls | 7.3 | 6.7 | -0.6 [-1.2, -0.0] | 0.8 | Slightly fewer |
| Input tokens | 216,637 | 203,436 | -13,201 [-63,584, 31,475] | 69,549 | No difference shown |
| Seconds | 23.6 | 22.5 | -1.1 [-2.7, 0.3] | 2.2 | No difference shown |

**The gain may be flattered.** The settings were chosen on these same questions, after reading why answers failed. Only the sealed questions can confirm it. The interval also allows a gain as small as 3 points.

- Multi-step questions went from 67.3 to 75.8 (127 questions), summary questions from 33.5 to 48.3 (23 questions, too few to judge alone).
- 21 scores rose by half or more and 7 fell.
- Text sent to the agent per question stayed the same: about 92,000 characters before and 93,000 after.

### Limits agents sent

| Limit | Before | After |
| --- | ---: | ---: |
| 10 or fewer | 64% of 748 searches | 3% of 593 |
| Left out | 88 | 13 |
| Most common | 10 | 20, then 30 and 25 |

The first 10 questions were a check of these limits. Nothing changed after them, so they count. Two sessions ended without a valid final answer and were repeated.
