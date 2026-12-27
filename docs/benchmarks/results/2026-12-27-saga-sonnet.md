# Benchmark run 2026-12-27-saga-sonnet

No leaks in 150 checked cases. Access rules were on for all of them. Every reply was checked for forbidden refs, and 0 of the 0 cases with a forbidden document also for that document's own words.

Dataset enterprisesaga-M, dev questions, 14,818 documents in 1,838 containers. Answers by `claude-sonnet-5-6`, judged by `claude-sonnet-5-6`. Code `4b469a5ae9d5`, commit `bench-candidate-3`. Brackets are 95% intervals over questions.

## Cost against quality

| Arm | Cost per question | Score | Correct | Complete | Claims supported | Tool calls | Input tokens | Seconds p50 / p95 | Machine load |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| agent | $0.1541 | 91.3 [87.0, 95.2] | 92.7 | 95.2 | 96.4 | 7.8 | 149,785 | 21 / 37 | 43.5% |

Score is correct times complete, averaged over questions. Cost is the answering model only, at list price. Times depend on how busy the machine was.

## Refusals

| Arm | Refused when no answer exists | Refused when one does |
| --- | ---: | ---: |
| agent | 0 of 0 | 0 of 150 |

## Notes

- EnterpriseSaga states no licence. This file holds measurements only, not its text.
- Correctness and all facts of one answer were judged in one call, while the published protocol uses a call for each. Do not compare these scores with leaderboards.
- 1 failed attempts were retried or left out, never scored.

## Compared with Haiku 5.5 answering

Paired over the same 150 questions, with 95% intervals. Same product (`bench-candidate-3`), index, tools, judge and benchmark code. Only the answering model differs.

| Measure | Haiku 5.5 | Sonnet 5.6 | Change | Smallest detectable | Verdict |
| --- | ---: | ---: | ---: | ---: | --- |
| **Score** (main measure) | 71.6 | 91.3 | +19.7 [13.2, 26.5] | 9.7 | Better |
| **Evidence shown** (second) | 88.3 | 97.7 | +9.5 [6.0, 13.2] | 5.2 | Better |
| Correct | 72.7 | 92.7 | +20.0 [13.3, 26.7] | 9.9 | Better |
| Facts | 81.8 | 95.2 | +13.4 [8.6, 18.4] | 7.2 | Better |
| Claims supported | 90.1 | 96.3 | +6.3 [4.0, 8.6] | 3.3 | Better |
| Cost per answer | $0.0120 | $0.1541 | +$0.1421 [0.1307, 0.1536] | $0.0165 | About 13 times as much |
| Tool calls | 6.7 | 7.8 | +1.0 [0.4, 1.6] | 0.9 | More |
| Input tokens | 203,436 | 149,785 | -53,650 [-104,201, -11,849] | 66,066 | Fewer |

- 33 scores rose by half or more and 2 fell. Multi-step questions went from 75.8 to 92.8, summary questions from 48.3 to 83.0 (only 23 of them).
- Sonnet searches better with the same tools: it was shown everything needed for 138 of 150 questions, Haiku for 109. When everything was shown, Sonnet scored 95.2 and Haiku 84.3, over different sets of questions.
- Sonnet left the limit out in 444 of 721 searches, as the tool asks. Haiku did in 13 of 593.
- Seconds are not compared, because other programs ran on the machine. The run was paused once for lack of memory. One session lost its connection and was repeated.

## Does the judge favour its own model?

Sonnet 5.6 judged its own answers here. Opus 5.6 judged 30 of the 150 again, drawn at random, with the same prompts.

| | Verdicts | Agree | Only Sonnet approves | Only Opus approves |
| --- | ---: | ---: | ---: | ---: |
| Answer correct | 30 | 29 | 0 | 1 |
| Fact covered | 222 | 219 | 0 | 3 |

On these 30 the score is 91.1 with Sonnet judging and 94.0 with Opus, so there is no sign that Sonnet is too kind to itself. With 0 in 30, up to about 10% of verdicts could still be too kind. Both judges come from the same company, and neither has been checked against people. Verdicts on Haiku's answers were not judged again.

## Limits

The product's settings were chosen on these same questions, with Haiku answering. Only the sealed questions can confirm the level. At 91 points there is little room left to show improvements on this set with Sonnet.
