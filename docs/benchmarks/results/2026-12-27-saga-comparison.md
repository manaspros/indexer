# Two versions, same questions

- Before: commit `bench-before-review-dirty`, code `b70ad12b5450`
- After: commit `bench-candidate-2`, code `75f934669197`

## agent

150 questions in both runs. Cases with leaks: 0 before, 0 after. Finished in only one run and left out: 0.

| Measure | Before | After | Change | Smallest detectable | Verdict |
| --- | ---: | ---: | ---: | ---: | ---: |
| score | 62.1 | 62.1 | 0.0 [-7.0, 7.2] | 10.0 | undecided |
| correct | 63.3 | 63.3 | 0.0 [-7.3, 7.3] | 10.3 | undecided |
| complete | 74.5 | 73.7 | -0.8 [-6.8, 5.1] | 8.5 | undecided |
| claims_supported | 89.5 | 90.9 | 1.4 [-0.9, 3.7] | 3.3 | undecided |
| recall_shown | 80.7 | 80.5 | -0.2 [-3.9, 3.5] | 5.3 | undecided |
| cost_usd | 0.0139 | 0.0117 | -0.0022 [-0.0054, 0.0015] | 0.0049 | undecided |
| tool_calls | 7.4 | 7.3 | -0.0 [-0.6, 0.5] | 0.8 | undecided |
| input_tokens | 250,761 | 216,637 | -34,123 [-80,719, 13,038] | 66,767 | undecided |
| seconds | 32.3 | 23.6 | -8.7 [-10.7, -6.8] | 2.8 | lower |

Differences are after minus before, in points for quality, with 95% intervals over questions. Cases with a forbidden document count only for leaks. Seconds depend on how busy the machine was.


## What this shows

- **No difference shown** in the main measure, the judged score, or in the second, evidence shown to the agent. Both were chosen before the first question was asked of the newer version. This run could only detect a change of about 10 points in the score.
- The before run shared the laptop with more other jobs, so the shorter time is not a result of the product.
- The before commit is marked "dirty" because the newer benchmark code was copied over it. The product code is that of the tag.
- Six sessions of the before run ended early and were repeated: five lost their connection to the server, one gave an invalid final answer. None did in the after run.
- `bench-candidate-2` had not yet passed the full set of connector failure scenarios when this ran. The benchmark uses no connectors.

## Keyword ranking, without an answering model

The same 150 questions, recall of the needed documents.

| Questions | Measure | Before | After | Change |
| --- | --- | ---: | ---: | ---: |
| As written | Recall@10 | 30.3 | 39.0 | +8.7 ± 3.9 |
| As written | Recall@20 | 40.2 | 53.2 | +13.0 ± 4.4 |
| As written | nDCG@10 | 27.9 | 32.1 | +4.1 ± 3.2 |
| Without quote marks | Recall@10 | 39.3 | 39.3 | 0 for every question |
| Without quote marks | Recall@20 | 53.2 | 53.2 | 0 for every question |

The older version required every phrase in quotes to appear in a result. The problem was found on these same questions, so only the sealed ones can confirm the gain.
