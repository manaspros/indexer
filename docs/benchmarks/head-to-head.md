# Plan: indexer, Onyx and Omni on the same questions

Draft of 27 December 2026, written before any product was scored. It becomes final, with a commit, after the small trial and before the first sealed question. Later changes go under "Changes", with the reason. **The result is published whoever wins.**

## The question

Given the same documents, questions and AI agent, whose search leads to the best answers?

## What is compared

| Product | Version | Search |
|---|---|---|
| indexer | A tag made before the first sealed question | Keyword search, 20 results |
| Omni | 0.2.1 images, digests recorded | Keyword plus meaning (hybrid), `nomic-embed-text-v1.5` |
| Onyx without its language-model steps | 6.0.1 | Hybrid, its default embedding model |
| Onyx, full | 6.0.1 | The same, plus a language model that rewrites queries and picks results |
| Plain BM25 | - | A floor: our chunks, one ranked list of 20, without our merging, phrase handling or shortening |
| indexer, earlier | `bench-candidate-2` | 10 results. Only to confirm our own gain from 20 results; not part of the comparison |

**Main comparisons, fixed now:** indexer against Omni, and indexer against the best Onyx version that was run. Only these two are corrected for multiple comparisons; the rest is description.

Onyx's full search needs a paid model key. If it isn't run, every table says "Onyx without its language-model steps", because that version may understate Onyx.

**Settings changed for the others, always in their favour:** Omni's limit on meaning-based search goes from 1 to 10 seconds, its processor and memory limits go up, and searches ask for hybrid mode. Its embedding service uses the processor build, because the default build needs an NVIDIA card. Its suggested model is pinned to the last version that this service can load (`e5cf08a`), because a later change to the model's settings file [stops it from starting](https://github.com/huggingface/text-embeddings-inference/issues/927). If the log shows a fallback to keyword-only search, the question is run again, up to three times. If it still happens, the answer counts as Omni's result on this laptop, and is marked.

## Data

| Role | Dataset | Questions |
|---|---|---|
| Main | EnterpriseSaga | The 430 sealed ones |
| Second | HERB | A random sample, fixed in advance, with and without an answer |
| Side check | EnterpriseRAG-Bench | Its own 300 sealed ones. Onyx made this benchmark, so it is never the headline |

indexer was tuned on 150 EnterpriseSaga questions. Those are used only to get each product working, and are never reported as the comparison.

**Documents.** Our current subset took its wrong-answer documents from keyword search. The new one searches all 809,170 documents twice, with keywords and with a small, fast meaning-based model that none of the products uses. It takes equal numbers from both, for the question and for the reference answer, plus random others. The small model is `e5-small-v2`, reading the first 1,000 characters of each document.

How it was chosen: its top 20 had to overlap with a stronger model's (Qwen3 0.6B) on 5,248 documents.

| Model | Overlap with Qwen | Used by |
|---|---:|---|
| potion-retrieval-32M | about 26% | rejected |
| e5-small-v2 | 31.9% | this document set |
| nomic-embed-text-v1.5 | 34.7% | Omni |
| granite-embedding-97m | 34.2% | Onyx |

**The bar was changed after e5's first result.** It was 50%, set without a reference, and e5 missed it. The products' own models then turned out to miss it too. The new bar, set before their numbers were seen, was the lower of those two minus 5 points. e5 finds as many needed documents as both (about 35%). It agrees more with nomic (40.4%) than with granite (31.8%), so Omni may meet slightly more of its own hard cases than Onyx does. It is frozen before any product is scored.

## Same for everyone

- The same text, titles and source names.
- **One fixed date, 1 January 2026, on every document.** In the EnterpriseSaga subset, 2,900 of 14,818 documents are dated in the future and 9,115 have no date of their own. Omni and Onyx favour recent documents and indexer doesn't. In a trial, a few future dates gave Omni scores in the millions and pushed out almost every other keyword result. The real dates stay in the text. The price: this comparison says nothing about how well a product uses recency.
- The same agent model, instructions and limit on tool calls.
- The same two tools, with the same names, descriptions and fields: search, with one to three queries, and read. Nobody gets filters, exact terms or paging, because each product's differ. **So this compares search quality, not full products,** and indexer is tested with less than it ships with.
- Reading a document comes from one shared copy, so it never depends on the product.
- 20 documents asked for per query, and the merged list is cut at 20. A product that returns fewer by design keeps that: Onyx returns at most 10 per query, and Omni drops weak keyword matches. Because a longer list can win by length alone, a fixed random part of the questions is also run with everyone cut at 10. If that changes the order, the report says so beside the main result.
- Several passages from one document count as one result.
- For several queries in one call, Onyx and Omni get each query separately and the lists are merged by rank with the method and constant that we use. That merging is ours, not theirs.
- At most 40,000 characters per search reply, a limit that our own replies stay under. Each product's own passages are passed on as they are. Above the limit, the first 5 stay whole and the others are shortened around the product's own highlight, so that no document disappears.
- Products take turns, question by question, with the same Claude Code version, so usage limits and model changes affect all of them alike.
- One reader who can open everything. Access is tested apart, as pass or fail. Onyx sells source permissions separately, so there it says "not offered in the free edition", not "failed".

**Tuning was not equal, and can't be made equal now.** We tuned indexer on the 150 development questions through a failure analysis and four versions. Onyx and Omni each get a fixed budget of settings to try and one failure analysis of the same kind, on the same questions.

## Scoring

- **Main measure:** answer score, meaning correct times complete.
- The judge sees the question, the reference and the answer, never the product. A second model from another family judges a sample if a key is available; otherwise a second Claude model does, and the report says so.
- Labels are checked, without product names, on questions where the products disagree.
- Differences are paired by question, with 95% intervals clustered by project where the data names one, and corrected for the number of comparisons.
- 430 questions can probably detect a difference of about 6 to 7 points. **If the interval includes zero, the report says "no difference shown", not "equal".**
- A failed call is tried up to three times. After that it stays out of the score and gets its own line, with a second score that counts it as wrong.
- Also reported: evidence shown, text read, cost, seconds, memory and setup time.

## Ways this can still favour us

- We wrote the harness, the loaders and the other products' settings. They will be public, so their makers can correct them.
- The shared tool description is ours, though it names no product feature.
- The documents are a small part of the full dataset, which makes every product look better, and perhaps not equally.
- All companies in these datasets are invented.
- A laptop can hold back the heavier products. Speed is described, never ranked.

## Changes

- 27 December 2026, before any score: identical tools for every product, and a second reading with 10 results.
- 27 December 2026, before any score: the bar for the model that picks documents, as explained under Data.
- 27 December 2026, before any score: one fixed date for all documents, after the trial with Omni showed what future dates do.
- 27 December 2026, before any score: a review of the first draft changed the queries per call, reply limit, document choice, tuning statement, retries and main comparisons.
