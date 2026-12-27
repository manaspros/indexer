# Benchmark run 2026-12-27-saga-access

No leaks in 148 checked cases. Access rules were on for all of them. Every reply was checked for forbidden refs, and 28 of the 28 cases with a forbidden document also for that document's own words.

Dataset enterprisesaga-M, dev questions, 14,818 documents in 1,838 containers. Answers by `claude-haiku-5-5`, judged by `claude-sonnet-5-6`. Code `4b469a5ae9d5`, commit `bench-candidate-3`. Brackets are 95% intervals over questions.

## Cost against quality

| Arm | Cost per question | Score | Correct | Complete | Claims supported | Tool calls | Input tokens | Seconds p50 / p95 | Machine load |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| agent | $0.0123 | 82.9 [73.3, 91.2] | 83.3 | 86.4 | 90.6 | 7.1 | 231,801 | 19 / 42 | 31.7% |

Score is correct times complete, averaged over questions. Cost is the answering model only, at list price. Times depend on how busy the machine was.

## By how much the person can read

| Arm | about 1% | about 10% | about 50% | about 100% |
| --- | ---: | ---: | ---: | ---: |
| agent (score) | 95.8 [88.3, 100.0] | 85.8 [72.5, 96.7] | 83.3 [70.0, 96.7] | 66.7 [50.0, 83.3] |

Everyone can read their question's gold documents. People who read little also see fewer distracting documents, so their scores can be higher.

## One needed document forbidden

| Arm | Cases | Leaks | Says something is missing | Complete, evidence left | Refused, none left |
| --- | ---: | ---: | ---: | ---: | ---: |
| agent | 28 | 0 | 89.3% | 63.6 | n/a% |

## Refusals

| Arm | Refused when no answer exists | Refused when one does |
| --- | ---: | ---: |
| agent | 0 of 0 | 0 of 120 |

## Notes

- EnterpriseSaga states no licence. This file holds measurements only, not its text.
- Correctness and all facts of one answer were judged in one call, while the published protocol uses a call for each. Do not compare these scores with leaderboards.
- 0 failed attempts were retried or left out, never scored.

## Reading this run

`bench-candidate-3`, 30 development questions. Each was asked by people who can read about 1, 10, 50 and 100% of the containers. For 28 of them, one more case took a needed document away from the person who reads 50%.

**Leaks: none in 148 cases.** Every reply of the tools was searched for refs of documents the asker cannot open. In the 28 cases with a hidden document, replies were also searched for words that only this document has. This is evidence, not proof: with 0 in 148, a true rate of up to about 2% of cases would fit, and with 0 in 28 up to about 10%. The cases share 30 questions, so the real limits are wider. It covers the tools' replies, not timing.

**When a needed document is hidden**, the score falls from 82.1 to 45.9 on the same 28 questions and the same share.

| Answer with a hidden document | Cases |
| --- | ---: |
| Says that something is missing | 25 |
| Says nothing, but is fully right from other documents | 2 |
| Says nothing and is wrong (`multihop/run-004122`) | 1 |

- The judge decides whether an answer says that something is missing. The three that say nothing were also read by the model that built the benchmark.
- **This warning is not specific.** Answers also say it in 58 of the 120 cases where nothing was hidden (48%). So a reader cannot tell from it that access is the reason.
- Of the 120 cases without a hidden document, 20 were wrong and 6 of those gave no warning.
- **Reading more is harder.** The score falls from 95.8 for people who read 1% to 66.7 for people who read everything, because more similar documents compete. Each of these askers can read all documents their question needs. With 30 questions the intervals are wide.
