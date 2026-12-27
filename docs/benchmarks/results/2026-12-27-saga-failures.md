# Why answers fail: EnterpriseSaga, `bench-candidate-2`

The agent run on 150 development questions scored 62.1. 88 answers were fully right. The other 62 lost 37.9 points: 55 scored zero and 7 were partly right. Each has one main cause here.

| Main cause | Questions | Points lost | Multi-step questions | Summary questions |
| --- | ---: | ---: | ---: | ---: |
| a. A needed document was never shown | 38 | 24.8 | 27 (18.0) | 11 (6.8) |
| b. Document shown, but the needed text was not opened | 4 | 2.7 | 3 (2.0) | 1 (0.7) |
| c. The needed text was visible, but the answer is wrong, partial or hedged | 13 | 5.8 | 6 (3.7) | 7 (2.1) |
| d. Conflicting information used | 1 | 0.7 | 1 (0.7) | 0 |
| e. Stopped too early | 0 | 0 | 0 | 0 |
| f. The question, reference or verdict is doubtful | 6 | 4.0 | 5 (3.3) | 1 (0.7) |
| g. A refused call got in the way | 0 | 0 | 0 | 0 |

There were 127 multi-step questions (score 67.3) and 23 summary questions (score 33.5).

**Examples** (multi-step ids start with `multihop/`, `agg` with `aggregate/v12_143/`):

- a: `run-008759`, `run-010855`, `agg-000104`
- b: `run-004936`, `run-005246`, `agg-000494`
- c: `run-001881`, `run-003181`, `agg-000062`
- d: `run-006088`
- f: `run-004585`, `run-012073`, `run-013478`

## How they were sorted

- **By rule:** the searches of the 62 answers were run again on the same index. The evidence shown matched the original run in all 62. For each failed fact, a rule looked for the 70 words that best match it, in what the agent saw and in the needed documents.
- **By reading:** one reader (the model that built the benchmark, not a person) read all 62 questions, references and verdicts, 14 of the answers, and searched for key names and dates in the unclear cases. The rule and the reading agree on 41 of 62. The table uses the reading. The other 21 are judgement calls.
- Everyone could read everything in this run, so access rules explain none of it.
- The two answers that said "not found" had not been shown a needed document, so they count under a. Fourteen of the 62 had a refused call, but none was the main cause.
- Cause d is one case where two sources disagree. The four documents needed for it have no date of their own, so all show the same one. With a single case, this run says little about outdated information.
- In 15 of the 55 zero scores at least 60% of the facts were right. The judge gives zero when an essential part is missing, so these are not empty answers.

## Missing documents are the main problem

| Evidence shown | Questions | Score |
| --- | ---: | ---: |
| All of it | 81 | 83.4 |
| Some missing | 69 | 37.1 |

This is a link, not proof: harder questions may lose both. The 38 answers under a missed 68 documents. Ranked separately for each of the agent's own queries, 28 of them were in the top 10, 42 in the top 20, 54 in the top 100, and 14 were not in the top 100 at all. The question itself, used as one query, found all missing documents in its top 20 for only 5 of the 38.

One search merges up to three queries into one list, usually of 10 results. The agents' own searches were run again with other lists, without a model:

| Results per search | Evidence shown | Questions with everything shown | Reply size |
| --- | ---: | ---: | ---: |
| As the agents asked, usually 10 | 80.5 | 81 | 1 |
| 20 | 88.6 | 107 | 1.8 |
| 25 | 90.7 | 115 | 2.2 |
| 5 for each query, separately | 81.7 | 93 | 1.2 |
| 10 for each query, separately | 87.7 | 106 | 2.2 |

Reply size was measured on the 69 questions with something missing. A real agent would also search differently after seeing more.

## What each change could win, at most

| Change | At most | Why |
| --- | ---: | --- |
| 20 results per search | 8.7 points | 13 of the 38 would have been shown everything |
| 25 results per search | 10.7 points | 16 of the 38 |
| Finding all needed documents, by any means | 24.8 points | All of a |
| Showing more of each result, or prompting the agent to open sources | 2.7 points | All of b |
| A stronger answering model | 5.8 points, plus part of a | All of c, and better queries |
| Clearer handling of conflicting sources | 0.7 points | One case |
| Accepting other source names | About 0 | No main cause |

Even with all evidence shown the score was 83.4, so expect less than these limits. Entity tools could help with a, because many multi-step questions go from a person or project to the next document. The replay did not test that. Terms and ontology have no cause here that points to them.

## How much is chance

34 scores changed between the before and after runs, 30 of them by half or more: 15 up and 15 down. In 17 of the 30 the evidence shown moved the same way as the score. In the other 13 the amount of evidence was equal, so the answer or verdict varied. 47 questions fell short in both runs, and they hold 27.9 points that repeating the run did not win.

These causes were found on the development questions. Changes made because of them need the sealed questions as proof.

## What comes next

- **More results per search** is tried first: 20 by default, with shorter passages for lower ranks. The recorded searches are replayed on that version before any paid run. Chosen on 27 December 2026 from the table above, on development questions, before any sealed question was opened.
- **Entity tools** stay as a later arm.
- **Terms and ontology are skipped for now.** They were not measured. Nothing in these failures points to them.

## Corrections

- **27 December 2026, dates:** this report first said that the documents carry no dates. That was wrong. 5,703 of the 14,818 documents have a date of their own, and 2,900 of those lie after the day of the run. The other 9,115 share one placeholder date, 1 January 2026. The sorting of the 62 answers does not change.
