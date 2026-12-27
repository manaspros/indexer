# Plan: indexer, Onyx and Omni on the same questions

Draft of 27 December 2026, written before any product was scored. It becomes final, with a commit, after the small trial and before the first sealed question. Later changes go under "Changes", with the reason. **The result is published whoever wins.**

## The question

Given the same documents, questions and AI agent, whose search leads to the best answers?

## What is compared

| Product | Version | Search as its makers recommend it |
|---|---|---|
| indexer | A tag made before the first sealed question | Keyword search, 20 results |
| Omni | 0.2.1 images, digests recorded | Keyword plus meaning (hybrid), `nomic-embed-text-v1.5` |
| Onyx, raw | 6.0.1 | Hybrid, its default embedding model, no language model |
| Onyx, full | 6.0.1 | The same, plus a language model that rewrites queries and picks results |
| Plain BM25 | - | A floor that every product should beat |

Onyx's full search needs a paid model key. If it isn't run, every table says "Onyx without its language-model steps", because that version may understate Onyx.

**Settings changed for the others, always in their favour:** Omni's limit on meaning-based search goes from 1 to 10 seconds, its processor and memory limits go up, and searches ask for hybrid mode. A run counts only if its log shows no fallback to keyword-only search.

## Data

| Role | Dataset | Questions |
|---|---|---|
| Main | EnterpriseSaga | The 430 sealed ones |
| Second | HERB | A random sample, fixed in advance, with and without an answer |
| Side check | EnterpriseRAG-Bench | Its own 300 sealed ones. Onyx made this benchmark, so it is never the headline |

indexer was tuned on 150 EnterpriseSaga questions. Those are used only to get each product working, and are never reported as the comparison.

**Documents.** Our current subset took its wrong-answer documents from keyword search. The new one takes equal numbers from keyword search and from a meaning-based model that none of the products uses, plus random others. It is frozen before any product is scored.

## Same for everyone

- The same text, titles, dates and source names.
- The same agent model, instructions, limit on tool calls, and two tools: search and read.
- The same limit on characters per search reply. The number of results is each product's own, up to that limit.
- The same number of hours for setup and tuning, on the development questions only.
- One reader who can open everything. Access is tested apart, as pass or fail. Onyx sells source permissions separately, so there it says "not offered in the free edition", not "failed".

## Scoring

- **Main measure:** answer score, meaning correct times complete.
- The judge sees the question, the reference and the answer, never the product. A second model from another family judges a sample if a key is available; otherwise a second Claude model does, and the report says so.
- Labels are checked, without product names, on questions where the products disagree.
- Differences are paired by question, with 95% intervals clustered by project where the data names one, and corrected for the number of comparisons.
- 430 questions can detect a difference of about 6 to 7 points. **If the interval includes zero, it is a tie.**
- Failed calls are retried and counted, never scored as wrong answers.
- Also reported: evidence shown, text read, cost, seconds, memory and setup time.

## Ways this can still favour us

- We wrote the harness, the loaders and the other products' settings. They will be public, so their makers can correct them.
- Our tool descriptions were tuned with this agent. The others get descriptions of equal length, based on their own.
- The documents are a small part of the full dataset, which makes every product look better, and perhaps not equally.
- All companies in these datasets are invented.
- A laptop can hold back the heavier products. Speed is described, never ranked.

## Changes

None yet.
