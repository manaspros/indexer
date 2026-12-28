# Status, 27 December 2026

Every module is merged on `build/v0`. Tags: `bench-before-review` (before three outside reviews), `bench-candidate-1` (after their fixes), `bench-candidate-2` (after a fourth review and what the benchmark found), `bench-candidate-3` (20 results per search). Nothing has run against a live Slack, GitHub or Linear account. Licence: Apache 2.0.

## Checks on `bench-candidate-2`

| Check | Result |
|---|---|
| Full test suite | 1,777 passed, 1 skipped |
| Leak suite, small company, store and real HTTP server | Pass |
| 531 connector failure scenarios (Slack 150, Linear 150, GitHub 231) | No leak found |
| Leak suite, 80 people and 15,000 records, seed 7, MCP in process and real HTTP | No leak found, 10,425 questions each |
| Leak suite, 200 people and 100,000 records | Stopped when the laptop ran low on memory: 2 of 10 categories done, no leak found, HTTP not run |

Say "no leak found", not "leak-free": the sources were fakes, one kind of request failed at a time, and at the 15,000-record size the 95% upper limit on the leak rate is 0.4% to 3.6%, depending on the category. Timing side channels are not tested. Known limits are in `docs/setup`.

## Search order since then

Search now ranks a passage higher when words that stand side by side in the question stand side by side in it, and shows different items first. On 150 development questions of EnterpriseSaga, an agent's searches together found 91.1% of the needed documents instead of 89.2%. This change was chosen on those same questions, so it still needs a test on questions we have not seen. The median search took 0.17 seconds instead of 0.13, and the 95th percentile, 0.225 seconds, misses our target of 0.2.

An AI agent that did not write it checked it twice and found no leak. 1,894 tests pass and 1 is skipped. The work per search is limited, so with long Chinese passages or much code, results far down the list may miss this step.

## The index tidies itself

The keyword index now merges its small pieces in the background, hourly and after a first import. On a test set of 10,000 documents, a keyword lookup over everything went from 28 to 10 milliseconds, with the same results. Known limit: batches of more than 4,096 passages stay as separate pieces, about 250 for a million passages.

## Connector fixes since then

The connectors were compared with those of Omni and Onyx, fixed, and reviewed twice more. On the merged code, 1,855 tests pass and 1 is skipped, and the leak suite finds nothing in a small company through the MCP server.

- **Losing access:** in random tests with rate limits, access ends as fast as before on average, but slower in some cases. It ended within the one-hour limit for restricted places every time.
- **Known limit:** while GitHub tells us to wait, something deleted there can stay readable until the wait ends (238 minutes in a test with a four-hour wait), but only to people who can still open the repository.
- **Not shown:** that the real services limit requests the way our fakes do. No live account has been used.

## Measured on the 150 EnterpriseSaga development questions (subset M, 14,818 documents)

| What | Result |
|---|---|
| Agent on `bench-before-review`, Haiku 5.5, judged by Sonnet 5.6, access rules on | Score 62.1 ± 7.6, no leaks |
| Agent on `bench-candidate-2` | Score 62.1, change 0.0 [-7.0, +7.2]: no difference shown, no leaks |
| Agent on `bench-candidate-2` with ettin | Score 65.3, change +3.2 [-4.0, +10.4]: no difference shown, about 10 s slower per question |
| Agent on `bench-candidate-3`, 20 results per search | Score 71.6, change +9.4 [+2.9, +16.1] against `bench-candidate-2`, no leaks |
| The same, Sonnet 5.6 answering | Score 91.3, change +19.7 [+13.2, +26.5], about $0.154 per answer instead of $0.012, no leaks |
| Access on `bench-candidate-3` | No leak in 148 of 148 cases. With a needed document hidden, 25 of 28 answers say something is missing; so do 58 of 120 with nothing hidden |
| Keyword search, recall@20, quote marks removed from the questions | 53.0% |
| The same with the ettin reranker, 30 passages | 55.8% (recall@10: 39.9% to 49.5%) |

These questions were used to choose settings, so the 430 sealed questions must confirm any gain. They are opened once, at the end. EnterpriseSaga states no licence. Only our measurements are published here, never its text, and its authors haven't been asked yet.

An early prototype without access rules, over all 809,170 documents: one search 16.8, repeated search by an agent 57.3 (143 paired questions). Not comparable with the table above.

## Next

1. Finish the access run on `bench-candidate-3` (askers who can read 1, 10, 50 and 100%).
2. Test the other optional parts one at a time: a stronger answering model, entity tools, dense. Ontology and terms were skipped for now, not measured: no failure pointed to them.
3. EnterpriseRAG-Bench as the second check, then the sealed questions.
4. Try real, empty test accounts for Slack, GitHub and Linear.
