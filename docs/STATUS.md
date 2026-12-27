# Status, 27 December 2026

Every module is merged on `build/v0`. Tags: `bench-before-review` (before three outside reviews), `bench-candidate-1` (after their fixes), `bench-candidate-2` (after a fourth review and what the benchmark found). Nothing has run against a live Slack, GitHub or Linear account. No licence is chosen.

## Checks on `bench-candidate-2`

| Check | Result |
|---|---|
| Main tests, run in parts while the last merges went in | Pass |
| Leak suite, small company, store and real HTTP server | Pass |
| 531 connector failure scenarios (Slack 150, Linear 150, GitHub 231) | Running. Slack and Linear were clean just before the last search changes |
| Leak suite at a larger size with another seed | Not run yet |

Don't call the product leak-free until the last two pass. Known limits are in `docs/setup`.

## Measured on the 150 EnterpriseSaga development questions (subset M, 14,818 documents)

| What | Result |
|---|---|
| Agent on `bench-before-review`, Haiku 5.5, judged by Sonnet 5.6, access rules on | Score 62.1 ± 7.6, no leaks |
| Agent on `bench-candidate-2`, without and with ettin | Running |
| Keyword search, recall@20, quote marks removed from the questions | 53.0% |
| The same with the ettin reranker, 30 passages | 55.8% (recall@10: 39.9% to 49.5%) |

These questions were used to choose settings, so the 430 sealed questions must confirm any gain. They are opened once, at the end. EnterpriseSaga states no licence: ask its authors before publishing results.

An early prototype without access rules, over all 809,170 documents: one search 16.8, repeated search by an agent 57.3 (143 paired questions). Not comparable with the table above.

## Next

1. Finish the after runs and the access run (askers who can read 1, 10, 50 and 100%).
2. Test the other optional parts one at a time: dense, entity tools, ontology, terms as text.
3. EnterpriseRAG-Bench as the second check, then the sealed questions.
4. Try real, empty test accounts for Slack, GitHub and Linear.
