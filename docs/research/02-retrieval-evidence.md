# Retrieval architecture: what the evidence supports

> Corrected 2026-12-26 after an independent source check. Remaining caveats: [papers/claim-audit.md](papers/claim-audit.md).

Research date: 2026-12-26. Scope: an open-source, self-hostable context layer over Slack, Linear, GitHub and docs, called by AI agents over MCP. The goal is the best-quality system first, with cost recorded and optimised later. Ontology approaches and component pricing are covered in other tracks.

How to read this:

- Numbers come from the paper's text or tables unless marked **[abstract only]**, **[snippet only]** or **[repo README]** (self-reported, not peer reviewed). Most 2026 papers are preprints.
- "pts" means percentage points. R@k is recall at k.
- ERB is EnterpriseRAG-Bench, about 512k synthetic company documents from nine sources. It carries much of the enterprise evidence, so several conclusions share its biases.
- Statements marked *Inference* are mine, not a paper's.

## 1. Conclusions

| # | Conclusion | Confidence |
|---|---|---|
| 1 | **Build around an agent that iterates over ranked search and can read documents.** BM25 is the best-tested search tool for this. On ERB, agent + BM25 beat one-shot BM25 by 14.6 pts and a file-tools agent by 32.5 pts at 512k documents. | High on synthetic enterprise data, moderate for real companies: one corpus, one model, 150 questions |
| 2 | **BM25 is a strong baseline that dense retrieval has to beat.** Dense alone loses on ERB with both neural embedders tested (Qwen3-Embedding-0.6B and text-embedding-3-large). The result reverses on obfuscated web questions and in one version of OrgForge. | High that BM25 must be included, moderate that it wins on real data |
| 3 | **Do not ship equal-weight RRF untested.** It fell below its better component in two tests and helped in two others. It can lose when either half is much weaker; in one test the weak half was BM25. Test equal-weight score blending beside it. | Moderate |
| 4 | **Reranking a bounded candidate list is the most consistent add-on to retrieval.** One ERB repo measured recall@10 of 63.6 → 67.6 (hybrid) → 74.5 (rerank), so the reranker itself added 6.9 points on 141 questions. Scorer choice moved recall@10 from 74.2 to 89.7 inside one vendor's multi-hop pipeline, but the scorer also steered expansion there, and size did not explain the order. | Moderate to high on recall, moderate on answers |
| 5 | **LLM-built graphs have weak evidence on quality, before counting cost.** Gains shrink or vanish when context tokens, judge bias or corpus are matched, and the same agent did better over raw files than over HippoRAG 2 at six of seven corpus sizes. Nobody has tested a graph as an extra tool on a strong stack. Following lexical or metadata links has better support for multi-hop reach. | Moderate |
| 6 | **Grep/file agents are excellent on small corpora and degrade with scale.** On ERB the crossover against BM25 was around 10M corpus tokens (roughly 7k–9k documents). | Moderate: the crossover depends on tools and model |
| 7 | **LLM enrichment mostly helps weak retrievers.** With a strong embedder or reranker, a free prefix (title, section path, channel, thread, author) did about as well. Late chunking did not help reliably. | Moderate to high |
| 8 | **Return explicit validity (`superseded_by`, `valid_until`), not just dates.** Show both. Dates settle conflicts when old and new versions are both retrieved; they do little when only the outdated one is. And blind recency decay discards relevant documents. | Moderate: no test on workplace data |
| 9 | **Return few, precise, inspectable results.** Hard distractors and longer context both reduce accuracy, much less so for large models. | High on direction, low on exact size |
| 10 | **Tool output format and answer prompt can matter as much as the retriever.** Hold them fixed in every ablation. | High |

No paper I read tests the full high-quality stack (strong agent, hybrid, large reranker, expansion, links and validity together), so the ceiling in section 7 is a hypothesis.

What the literature does not settle: real (non-synthetic) Slack at scale, answer quality under realistic permissions, and late interaction on this kind of data.

## 2. Enterprise and multi-source findings

This is the most decision-relevant evidence, so it comes first.

### 2.1 BM25 Wins at Scale (Jul 2026)

[arXiv 2607.26497](https://arxiv.org/abs/2607.26497), v3. ERB corpus in nested tiers, 500 questions, reader Qwen3.6-27B, dense model Qwen3-Embedding-0.6B, 1,200-token chunks, top 5. Score is completeness gated by correctness.

| System | 1,144 docs | 6,980 | 42,587 | 131,876 | 511,959 |
|---|---|---|---|---|---|
| BM25, one shot | 74.7 | 70.1 | 61.2 | 55.2 | 50.5 |
| File-system agent | 77.4 | 69.9 | 58.9 | 50.9 | 30.7 |
| HippoRAG 2 | 66.2 | 58.6 | 50.5 | 41.0 | not run |
| Dense, one shot | 58.1 | 51.0 | 40.7 | 36.0 | 29.9 |
| LinearRAG | 46.2 | 38.8 | 31.3 | 29.8 | not run |
| MS-GraphRAG | 45.9 | 38.4 | not run | not run | not run |

Matched control on 150 questions, which is the single most useful result for this project:

| System | 1,144 docs | 511,959 docs | Tool calls (full scale) | Tokens per question (full scale) |
|---|---|---|---|---|
| BM25, one shot | 81.3 | 54.8 | n/a | 5.8K |
| File-system agent | 87.1 | 36.9 | 36.1 | 895K |
| **Agent + BM25 tool** | **90.1** | **69.4** | 5.79 | 101K |

- At full scale, agent + BM25 beats one-shot BM25 by 14.56 pts [9.22, 20.12] and the file agent by 32.52 [24.07, 40.90].
- On paraphrased questions (1,144 docs) BM25 falls to 63.9 and the file agent to 73.3. Dense is still lower at 51.8.
- The same agent over different indexes (all 500 questions at 1,144 docs, 150 at 42,587): raw files 76.2 and 64.8, HippoRAG 2 75.2 and 54.2. At 1,144 docs LightRAG reached 70.8 and MS-GraphRAG 40.9.
- Index build at 1,144 docs: 7.5M LLM tokens for HippoRAG 2, about 35M each for MS-GraphRAG and LightRAG. BM25 needs none.

**Weaknesses.** Synthetic corpus. No hybrid and no reranker. The dense model is small and the chunks long. The file agent's tools were poor: `grep` matched fixed strings and returned up to 30 paths with no content. Some distractors were mined with BM25. One run per question.

### 2.2 EnterpriseRAG-Bench (May 2026, vendor-authored)

[arXiv 2605.05253](https://arxiv.org/abs/2605.05253), from Onyx, which sells enterprise search. About 512k documents, of which 285,605 are Slack. 500 questions, GPT-5.4 as reader and judge.

| Metric | BM25 | Vector (text-embedding-3-large) | Bash agent |
|---|---|---|---|
| Correctness | 68.8 | 51.4 | 60.6 |
| Completeness | 56.0 | 42.9 | 61.1 |
| Document recall | 68.4 | 46.0 | 55.8 |
| Correctness on 125 low-overlap "semantic" questions | 44.8 | 32.8 | 42.4 |
| Correctness on 20 "completeness" questions | 40 | 40 | 35 |

- Low word overlap hurts every method, and here dense does not rescue it.
- The unanswerable slice is saturated (100/100/100), so it cannot test abstention.
- No hybrid or reranked baseline. The authors say their generated Slack threads are more focused than real ones.
- MIT-licensed, which makes it a good test-bed.

### 2.3 Independent ERB implementations **[repo README]**

[abhilashHQ/enterprise-search-rag](https://github.com/abhilashHQ/enterprise-search-rag) (evaluation in `docs/benchmark.md`) used a 150-question dev split and a held-out 350-question test run once. It reproduced the published BM25 recall (68.4). It is the best component-level ablation I found on ERB.

| Dev stage (141 questions with gold docs) | R@10 |
|---|---|
| BM25 | 63.6 |
| Dense, Qwen3-Embedding-0.6B, 512-token chunks | 48.4 |
| Hybrid, RRF k=60 | 67.6 |
| + Qwen3-Reranker-0.6B, top 100 | 74.5 (depth 20: 74.1; depth 50: 75.3) |

- On the held-out test, hybrid + rerank + a cited-answer prompt scored 67.9 against 47.7 for BM25 (+20.2 [15.8, 24.4]). Recall@10 was 81.6 against 70.2.
- **Most of that score gain is the prompt.** On dev, reranking with the original prompt added only 3.3 pts [−1.8, 8.3]. Adding the cited-answer prompt took it to +15.7.
- Recall on semantic questions rose from 51.1 to 68.2 on test for the headline system, which also includes a source router.
- That source router gained 4.4 pts on dev and −0.1 on test. It is a warning about tuning on 150 questions.
- A file agent on a frontier model tied the pipeline without the router (+0.6 [−6.2, 7.9]) at 7.6 times the cost.
- Reranking 100 long documents took 34 s at the median on an RTX 3050 laptop GPU.
- Binary vectors plus rescoring matched exact search (67.5 against 67.6) using 197 MB of RAM.
- Caveat: the generator and the judge are the same model, checked against 100 hand labels.

[BehroozRazeghi/enterprise-search](https://github.com/BehroozRazeghi/enterprise-search) ran the full corpus on two CPU cores, 470 questions.

| System | R@10 | MRR@10 |
|---|---|---|
| BM25, section chunks | 0.708 | 0.603 |
| Hybrid, semantic weight 0.2 | 0.711 | 0.569 |
| Hybrid, equal weights | 0.626 | 0.490 |
| Static embeddings (WordLlama) | 0.339 | 0.271 |

- Equal-weight fusion lost 8.1 pts of recall [4.9, 11.3]. The dense side was a very weak static model, so this shows the danger of fusing a weak model rather than the ceiling for hybrid.
- Chunking strategy moved BM25 by under 1 pt at equal chunk size. Tokenizer variants made no measurable difference.
- BM25 P95 latency was 68 ms, so CPU is no obstacle to lexical search at this scale.

### 2.4 SAG2: BM25 with query-time link following (Nov 2026, vendor-authored)

[arXiv 2610.22588](https://arxiv.org/abs/2610.22588), v2, from Zleap AI, evaluating its own method. The index is plain SQLite with no embeddings and no LLM. At query time a small decision model scores BM25 candidates, picks terms from good passages, and searches again.

| Corpus | BM25 | SAG2 |
|---|---|---|
| ERB R@5, 1,144 docs | 90.26 | 97.54 |
| ERB R@5, 511,959 docs | 62.40 | 77.16 |
| ERB R@10, full corpus | 68.4 (published) | 81.12 |
| ERB answer score, full corpus, same reader and tokens | 50.17 | 62.53 |
| MuSiQue R@10, 1,000 questions | 54.50 | 86.62 |

- On MuSiQue, scoring BM25 candidates without expansion gave 67.93, so expansion supplied most of that gain. The authors do not report this split for ERB, where plain reranking might explain much of the lift.
- HippoRAG 2 reached 73.76 R@10 on MuSiQue (reported from another paper).
- The full ERB index built in 653 s on a 24-core machine.
- It needs about 330 model judgments per question.
- Scorer strength mattered. MuSiQue R@10 was 74.18 with Qwen3-Reranker-0.6B, 81.27 with Qwen3-Reranker-8B, 86.80 with an open 35B decision model and 89.72 with the best hosted one.

### 2.5 HERB (Jun 2025)

[arXiv 2506.23139](https://arxiv.org/abs/2506.23139). 39,190 synthetic artifacts (Slack, meetings, documents, pull requests), 815 answerable questions plus unanswerable ones. GPT-4o average score:

| System | Score |
|---|---|
| No retrieval | 4.55 |
| GraphRAG | 10.31 |
| RAPTOR | 14.77 |
| Vector | 16.77 |
| HippoRAG 2 | 17.21 |
| Hybrid | 20.61 |
| **ReAct agent with vector search and eight structured tools** | **32.96** |

- Customer questions scored 0 for every standard RAG system and 41.35 for the agent. Structured lookups answered what text search could not.
- With oracle evidence Gemini-2.5-Flash reached 85.76, so retrieval was the bottleneck.
- The comparison is confounded: the agent had both iteration and structured tools. There is no BM25-only row.

### 2.6 Conversational and evolving corpora

- **OrgForge** ([arXiv 2603.14997](https://arxiv.org/abs/2603.14997), Mar 2026; I read the abstract and structure). Simulated Slack, Jira, Confluence, pull requests and email. Baselines appear only in a [dataset commit](https://huggingface.co/datasets/aeriesec/orgforge/commit/4632e0860760dca3a6877fe8f143ecdae32c9946). Before it, BM25 led dense (R@10 0.466 against 0.269). After it, dense led (0.539 against 0.451, 81 questions). The winner flipped between versions of the same generator.
- **CDR** ([arXiv 2510.02938](https://arxiv.org/abs/2510.02938), EMNLP 2025 Industry). 1,583 queries over 9,146 synthetic user–assistant chats. The best NDCG@10 was only about 0.51, and turn, window and session granularity were nearly equal for top models. These are not workplace threads, and there is no BM25 baseline.
- **SlackBench** ([NeurIPS 2026 poster](https://neurips.cc/virtual/2026/poster/139475)) **[abstract only]**. 140 queries built from re-enactments of real research projects across chat, GitHub and Google Docs. The best system scores around 80% and most agents score below 66%. It is closest to our use case, so check whether the data is available.

### 2.7 Permission-filtered retrieval

This is the thinnest area. I found **no paper measuring answer quality or recall under realistic Slack or GitHub permissions**, and none testing how a system should behave when an answer exists but the caller cannot see it.

- **Veda** ([arXiv 2605.01342](https://arxiv.org/abs/2605.01342), 2026; tables skimmed). In a shared approximate index, searching and then discarding unauthorised vectors wastes work and lowers recall unless the search is widened. Tested with synthetic roles on vector benchmarks, with no answer-quality measure.
- A survey ([arXiv 2610.30193](https://arxiv.org/abs/2610.30193)) lists a result where engine-level row security cut tenant leakage from 0.2% to 0% over 1,000 queries. **[second-hand, original not read]**

*Inference:* at laptop scale, filter by permission before scoring, using BM25 filters and an exact vector scan. That avoids the approximate-index recall problem. One repo above measured exact search at a P95 of 29 ms for 239k vectors.

### 2.8 Stale and conflicting documents

- **Stale-Document Poisoning** ([arXiv 2609.31342](https://arxiv.org/abs/2609.31342), Sep 2026). 317 reversals in medicine, law, software and policy; 12 models. An outdated document flipped 30–37% of previously correct answers under a neutral prompt, and 66–75% when told to follow the document. Dates alone barely helped (applicability gap .12–.14 for 70B-class models). An explicit validity boundary raised it to .94–1.00, but only .18–.42 for 7–8B models. Recency-aware reranking cut poisoning by 4.6–10.0 pts when dates were right and failed when they were wrong.
- **HoH** ([arXiv 2503.04800](https://arxiv.org/abs/2503.04800), v3 Jul 2025). 96,124 questions. Adding one outdated passage cut Llama-70B's perfect answers from 93.24 to 83.00. Time decay cut outdated hits@5 from .884 to .495 but also relevant hits from .871 to .702.
- **FRESCO** ([arXiv 2604.14227](https://arxiv.org/abs/2604.14227), Apr 2026). Rerankers often prefer obsolete passages. Fixes that favour recency improved evolving questions (70.45 → 82.73) and damaged stable ones (79.68 → 58.29).
- **CONFLICTS** ([arXiv 2506.08500](https://arxiv.org/abs/2506.08500), Jun 2025). 458 queries. Telling Gemma-3-27B the conflict type raised expected behaviour from 59.4 to 87.6. That is an oracle label, so it is an upper bound.

A reranker can therefore make staleness worse. Test the two together.

### 2.9 Unanswerable questions

- **Sufficient Context** ([arXiv 2411.06037](https://arxiv.org/abs/2411.06037), ICLR 2025, Google). An LLM rater judged whether context was sufficient with 0.930 accuracy. Models often answered wrongly instead of abstaining when it was not.
- **CRUMQs** ([arXiv 2510.11956](https://arxiv.org/abs/2510.11956), ECIR 2026). On multi-hop unanswerable questions, acceptable responses were only 0.23–0.34 across systems.
- **HERB** (above): accuracy on unanswerable questions was 25.3 for hybrid and 23.0 for the GPT-4o agent. Agents are not inherently better at stopping.
- In the first ERB repo above, the reranker's top score barely separated right from wrong answers (AUROC 0.56). A raw score threshold is not a usable "not found" signal.

## 3. Lexical, dense, hybrid, reranking and chunking

### 3.1 Which first stage wins depends on the questions

| Source | Data | Result | Notes |
|---|---|---|---|
| [BM25 to Corrective RAG](https://arxiv.org/abs/2604.01733), Apr 2026 | 23,088 questions, 7,318 financial docs | R@5: BM25 0.644, dense 0.587, RRF 0.695, equal-weight score blend 0.726 (alpha 0.5, best of the values tried), **hybrid + Cohere rerank 0.816** | Strong baselines. BM25 to plain hybrid moved answer accuracy far less: 0.251 → 0.282, oracle 0.350 |
| [Upgrade the Retriever First](https://arxiv.org/abs/2603.23533), v4 Oct 2026 | Qasper 951, FreshStack 235 | Untuned RRF was 5.1 pts **below** its dense half on Qasper | Exploratory contrast. BM25 was the weak half (29.9 against 47.8). On FreshStack RRF was level with dense |
| [SAGE](https://arxiv.org/abs/2602.05975), Feb 2026 | 600 short-form science questions, agent | BM25 81.2, gte-Qwen 63.0, ReasonIR 49.3 (k=10) | Near tie on open-ended questions |
| [BrowseComp-Plus](https://arxiv.org/abs/2508.06600), Aug 2025 | 830 questions, about 100k web docs | GPT-5 agent: BM25 55.90, Qwen3-Embedding-8B **70.12** | Questions are deliberately obfuscated |
| [T-Search](https://arxiv.org/abs/2610.06782), Oct 2026 | Several agentic sets | R@10: 8B dense + rerank 62.87, 8B dense 55.96, BM25 51.14, **0.6B dense 49.38** | A laptop-size embedder only matches BM25 |
| [CeQe](https://arxiv.org/abs/2608.00452), Aug 2026 | Seven BEIR sets | Hybrid R@100 never lost (MS MARCO 0.66 → 0.80) | Deep recall, not top-10 |
| [LIMIT](https://arxiv.org/abs/2508.21038), Aug 2025, Google DeepMind | Synthetic | BM25 R@100 93.6, single-vector models under 20 | Adversarial. BM25 collapses with synonyms |

The RRF conflict has a plausible explanation. Fusion helps when both halves are comparable and hurts when one is much weaker. Tune the weight on held-out questions, and drop dense if it earns nothing.

### 3.2 Rerankers

- **Drowning in Documents** ([arXiv 2411.11767](https://arxiv.org/abs/2411.11767), Nov 2024). Rerankers helped at some depth in 88.9% of enterprise experiments, but reranking as deep as possible was best in only 14.8%. Cap the depth.
- The ERB repo result agrees: depths of 20, 50 and 100 were within noise.
- **Conflict:** a biomedical study ([arXiv 2605.02520](https://arxiv.org/abs/2605.02520)) reports rerank, dense and hybrid nearly tied at 0.827, 0.822 and 0.820. **[snippet only]**

### 3.3 Late interaction

The evidence is thin for this use case.

- On LIMIT, GTE-ModernColBERT reached R@100 of 54.8, above single-vector models and below BM25's 93.6.
- **SmallReason-ColBERT** ([arXiv 2609.29652](https://arxiv.org/abs/2609.29652), Sep 2026; authors' own model; tables read). On BRIGHT, NDCG@10 was 14.53 for BM25, 21.41 for a 32M-parameter ColBERT and 22.51 for the Qwen3 7B-class embedder. Small late-interaction models look competitive on reasoning queries.
- **LIRK-Bench** ([arXiv 2612.13986](https://arxiv.org/abs/2612.13986), Dec 2026; abstract and introduction read). CPU scoring libraries disagree with each other, and int4 scoring cost answerai-colbert-small up to 21% of its NDCG@10. Verify any CPU kernel against exact scores.

I found no enterprise-corpus result.

### 3.4 Contextual enrichment and late chunking

- **Upgrade the Retriever First** compared LLM-written chunk context with a free section-path prefix. LLM enrichment (summary, keywords, questions) added 8.7 pts under BM25 (whole-document chunk context added about 3.7) and 5.5 under untuned hybrid on Qasper. With a strong embedder it added 1.5 and 0.3 across the two datasets, and with a reranker 0.4 and 0.8.
- It also found late chunking 11.4 pts worse on Qasper and indistinguishable on FreshStack.
- **Reconstructing Context** ([arXiv 2504.19754](https://arxiv.org/abs/2504.19754), Apr 2025; small subsets) found late chunking inconsistent. BGE-M3 fell from 0.246 to 0.070.
- **Apparent conflict:** BM25 to Corrective RAG reports a gain from contextual hybrid (0.695 → 0.717). It did not test context plus reranking, so both results fit "enrichment helps weaker pipelines".

*Inference:* if we stay BM25-first, we are in the regime where enrichment could pay. It deserves a test against the free prefix.

## 4. Graph approaches

| Source | Finding | Check on the claim |
|---|---|---|
| [HippoRAG 2](https://arxiv.org/abs/2502.14802), Feb 2025, method authors | R@5 78.2 against 73.4 for NV-Embed-v2. Answer F1 59.8 against 57.0 | No hybrid or rerank baseline. LightRAG's F1 of 6.6 suggests a setup problem |
| [RAG vs GraphRAG](https://arxiv.org/abs/2502.11371), v3 | On the 70B model, GraphRAG scored 71.17 against RAG 65.77. **RAG given the same tokens scored 71.01** | The gap was context size. GraphRAG did win temporal questions, 49.91 against 30.70 |
| [Unbiased GraphRAG evaluation](https://arxiv.org/abs/2506.06331), v2 Aug 2026 | LightRAG's claimed 66.70% win rate over naive RAG on one set became **39.06%** after removing judge bias | A system judged against itself could "win" 90:10 |
| [GraphRAG-Bench](https://arxiv.org/abs/2506.05690), ICLR 2026 | Fact lookup: RAG + rerank about equal to HippoRAG 2. Complex reasoning on novels: 42.93 against 53.38 | Best pro-graph evidence, but on tiny corpora |
| [Do We Still Need GraphRAG?](https://arxiv.org/abs/2604.09666), Apr 2026 | Claims about +27 pts on multi-hop | **Confounded.** The appendix shows dense RAG searched full Wikipedia while graphs were built from each question's own documents |
| [Is GraphRAG Needed?](https://arxiv.org/abs/2606.25656), GEM 2026 | Agent with document search: Hit@1 0.688. Agent with graph tools: 0.606 at twice the tokens, or 0.642 at 272K tokens after tuning. Writing relations into document text: 0.697 | About 109 questions. Some table rows were hard to align |
| BM25 Wins at Scale (section 2.1) | HippoRAG 2 below BM25 at every tier it ran | **Conflicts** with GraphRAG-Bench's claim that HippoRAG 2 stays stable with scale |

**Indexing cost.** On MuSiQue (11,656 passages), input tokens were 9.2M for HippoRAG 2, 68.5M for LightRAG and 115.5M for GraphRAG. On ERB, HippoRAG 2 is extrapolated to about 2.9B tokens and MS-GraphRAG to about 7.9B. LightRAG's cost grew faster than the corpus.

**Reading.** Graphs plausibly help multi-hop and temporal questions. SAG2 (section 2.4) and relations-as-text suggest cheaper ways to get that. Our sources already contain explicit links (PR to issue, thread to ticket), so test those before inferred relations. An LLM-built graph stays in the ablation as an extra tool (candidate 7).

## 5. Agentic search against single-shot retrieval

| Source | Finding | Check on the claim |
|---|---|---|
| BM25 Wins at Scale (section 2.1) | Agent + BM25 beats both one-shot BM25 and the file agent | Same model across arms |
| [Direct Corpus Interaction](https://arxiv.org/abs/2605.05242), May 2026 | BrowseComp-Plus: raw tools 80.0%, agent with an 8B embedder 69.0%, lower cost | **Degrades with scale:** −13.6 pts from 100k to 200k docs, 37.5% at 400k. Its multi-hop QA comparison uses much weaker baseline models |
| [Is Grep All You Need?](https://arxiv.org/abs/2605.15184), May 2026, PwC on its own harness | Grep beat vector in all ten inline harness/model pairs. One harness fell from 93.1 to 55.2 when results were delivered as files | **Weak support for grep.** Its own harness seeds every run with 15 vector results, tables disagree at nominally equal settings, and there is no BM25. 116 questions |
| [Keyword search is all you need](https://arxiv.org/abs/2602.23368), Dec 2025, Amazon | A keyword agent reached 88–95% of RAG quality | It is slightly *worse* than RAG. Weak baseline and tiny corpora |
| [SIRA](https://arxiv.org/abs/2605.06647), May 2026 | BEIR R@10: grep agent .280, BM25 .530, E5 .648, LLM-expanded BM25 .691 | Method authors. A small model drove the grep agent |
| [Boolean queries](https://arxiv.org/abs/2607.11362), Jul 2026 | GPT-5.5 with Boolean search 0.686 NDCG@10, dense 0.618, reranked pipelines 0.80–0.82 | Up to 100 calls per topic |
| [AgentIR](https://arxiv.org/abs/2603.04384), Mar 2026 | Adding the agent's reasoning to the query: 48.67 → 55.54, no training | Only +0.4 with another model |

**When simple tools win:** a small corpus, distinctive terms, a strong model, and tools that show content in place. **When they fail:** large corpora, weak models, and output the agent has to dig out of files.

*Inference:* a strong agent rewrites its own queries, which should shrink the benefit of dense retrieval, multi-query and HyDE. No paper I read isolates this on enterprise data. Candidate 2 tests it for dense retrieval.

## 6. Context quantity, ordering and distractors

- **First Drop of Ink** ([arXiv 2605.10828](https://arxiv.org/abs/2605.10828), v2 Aug 2026). Same-length contexts with more hard distractors. For Qwen3-Next-80B on Natural Questions, going from 0% to 100% hard distractors cost 93.0 → 88.0 at 4K tokens and 91.5 → 77.5 at 128K. For Qwen2.5-7B at 128K the drop was 68.0 → 32.5.
- **Context Length Alone Hurts** ([arXiv 2510.05381](https://arxiv.org/abs/2510.05381), Oct 2025). Length degraded small models even without distracting content (Llama-3-8B lost 19.6 pts on GSM8K at 30K tokens). GPT-4o lost 7.0. The models are old.
- **More Documents, Same Length** ([arXiv 2503.04388](https://arxiv.org/abs/2503.04388), v3 Nov 2025). At fixed length, splitting context across more documents cut Llama-3.1-70B on MuSiQue from 0.45 to 0.40 F1. Qwen2.5 was unaffected.
- **Separating Semantic Competition** ([arXiv 2605.27294](https://arxiv.org/abs/2605.27294), May 2026). Replacing BM25-hard negatives with unrelated ones recovered 4.5–6.0 pts of exact match. Tiny models only.
- **Ordering.** In HoH, newest-first helped a 70B model (72.95 → 83.88) and hurt Qwen-7B (33.93 → 7.76). There is no universal ordering rule.
- **Counter-evidence on depth.** On ERB, going from 5 to 10 to 20 documents gave 55.0, 57.9 and 59.3, with 10 against 20 within noise. BM25 at 1,144 docs also improved from top 5 to top 10. With a capable model, missing evidence costs more than a few extra documents.

**Reading.** Return about 10 compact results and let the agent open what it needs. Do not cut to 3–5 to avoid distractors, and do not send 50.

## 7. Ranked candidates for ablation

Ranked by expected answer quality. Cost is recorded so it can be plotted against quality, and it neither removes nor demotes a candidate. Expected effects are my estimates from the evidence above. No paper I read tests the full combination.

### Shared protocol

- **Build the ceiling first, then remove one component at a time.** These components overlap, so testing them only as additions to a baseline would overstate each one. Also run the main ones as single additions to the baseline (candidate 8), to see which work only in combination.
- **Corpus.** Nested ERB subsets of about 1k, 10k and 50k documents, each keeping all gold and distractor documents, then the full 512k for finalists. Add HERB for structured questions. Hand-write about 100 questions on real workspace data, because every large corpus here is synthetic.
- **Extra slices.** Superseded documents, permission-restricted views, and unanswerable questions harder than ERB's.
- **Controls.** Same agent model, prompt, tool format and judge across arms. Report results at natural token use and at a matched context budget, because extra context alone closed the GraphRAG gap in section 4.
- **Statistical power.** The ERB repo's paired interval was about ±4.4 pts on 350 questions and ±6.6 on 150. Effects under about 4 pts will not be resolved end to end, and ERB's 20–40 question slices are only indicative. Use recall to diagnose, and answer score to decide.
- **Log for every run:** index LLM tokens (in and out), embedding tokens, build time, index size, query tokens (in and out), tool calls, model judgments, and P50/P95 latency.

### Summary

"Local" means it runs on the 32 GB CPU laptop. Every arm needs a hosted agent and judge model, so the last column covers the retrieval side only.

| Rank | Candidate | Expected quality | Retrieval side runs |
|---|---|---|---|
| 1 | Quality ceiling: everything below combined | Highest | Hosted; BM25, links and filters local |
| 2 | Agent + strong hybrid + strong reranker | Most of the ceiling | Hosted; small-model version local |
| 3 | Query-time expansion with a strong scorer | Best single add-on for multi-hop | Hosted scorer; index local |
| 4 | Metadata links and structured lookups | Largest on exhaustive and cross-source questions | Local |
| 5 | Validity and conflict annotations | Largest on stale questions | Local with source metadata; hosted if an LLM derives labels |
| 6 | LLM enrichment at index time | Small on top of a strong stack | Hosted |
| 7 | LLM-built graph as an extra tool | Uncertain, small or none | Hosted |
| 8 | Controls: agent + BM25, and raw-file agent | Lower bound | Local |

### 1. Quality ceiling

- **Agent:** the strongest available model, with `search`, `read`, structured lookup and related-item tools.
- **First stage:** field-aware BM25 plus a large embedder (Qwen3-Embedding-8B class or the best hosted model), with tuned fusion and about 100 candidates.
- **Scoring:** a large reranker or LLM judge, with query-time expansion from good passages.
- **Index:** metadata prefix plus LLM enrichment, deterministic links, and validity labels.
- **Answering:** cited-answer prompt, a check that the evidence is sufficient, and a verifier.
- **Optional arms:** an LLM-built graph tool, and several agent runs with fused results.

- **Hypothesis:** gains from broader recall, better scoring, structure and validity add up, because they fix different failures.
- **Expected:** +8 to +15 pts over agent + BM25 at 50k documents or more, and little at 1k.
- **Falsified if:** it beats candidate 2 by under 4 pts overall and by under 5 pts on the pooled multi-hop, exhaustive and stale questions. Then candidate 2 is the practical ceiling.

### 2. Agent + strong hybrid + strong reranker

- **Hypothesis:** first-stage coverage and candidate scoring are the main limits, and model size matters for both.
- **Evidence:** inside the same SAG2 pipeline, R@10 on MuSiQue was 74.18 with Qwen3-Reranker-0.6B, 81.27 with the 8B version and 89.72 with the best hosted decision model. In T-Search, moving from a 0.6B to an 8B embedder raised R@10 from 49.38 to 55.96.
- **Arms:** small against large embedder, small against large reranker, depth 20/50/100, tuned fusion against equal RRF, and dense removed.
- **Expected:** +5 to +10 pts over agent + BM25 at large scale, most of it from the reranker.
- **Falsified if:** the gain is under 4 pts. Drop dense if removing it costs nothing on held-out low-overlap questions. Reject any reranker that raises the stale-answer rate.

### 3. Query-time expansion with a strong scorer (SAG2-style)

- **Hypothesis:** following terms from good passages reaches evidence that never resembles the question.
- **Expected:** +3 to +8 pts on multi-document questions over candidate 2. Less overall, because the agent already does a version of this.
- **Falsified if:** it does not beat candidate 2 on multi-document questions with the same scorer. That is the comparison the SAG2 paper omits for ERB.

### 4. Metadata links and structured lookups

Links come from source metadata only: PR, issue, thread, author, project and status.

- **Hypothesis:** exhaustive and cross-source questions need lookups, not better similarity.
- **Expected:** +10 pts or more on HERB customer questions and ERB project and completeness questions, with little change overall.
- **Falsified if:** the pooled gain on those slices is under 5 pts, or agents rarely call the tools. Check first that ERB has usable link metadata.

### 5. Validity and conflict annotations

Arms: explicit `superseded_by` and `valid_until`, dates only, recency decay, and LLM-derived labels.

- **Hypothesis:** when only an outdated version is retrieved, models act on explicit status but not on timestamps.
- **Expected:** at least a one-third cut in stale answers against dates only, with no loss on stable questions.
- **Falsified if:** the stale-answer rate falls by under 5 pts with correct labels, or LLM-derived labels lose most of that gain.

### 6. LLM enrichment at index time

- **Hypothesis:** generated context adds vocabulary that the source text lacks.
- **Expected:** +3 to +8 pts recall under BM25 alone, and 0 to +2 on top of candidate 2. The best controlled study found it equivalent to a free prefix once retrieval was strong.
- **Falsified if:** removing it from the ceiling costs under 2 pts of recall. Slack threads are the best chance for it to pay, since they lack the headers a free prefix relies on.

### 7. LLM-built graph as an extra tool

Use a HippoRAG 2-style index alongside search rather than instead of it.

- **Hypothesis:** inferred relations add multi-hop reach that metadata links and expansion miss.
- **Expected:** 0 to +3 pts on multi-hop questions. It ranks low on quality evidence, not on cost: as the only substrate for the same agent, HippoRAG 2 scored 75.2 against 76.2 for raw files at 1,144 documents, and 54.2 against 64.8 at 42,587. Nobody has tested it as an addition to a strong stack.
- **Falsified if:** adding it to candidates 3 and 4 gains under 3 pts on multi-hop questions at matched context tokens.

### 8. Controls: agent + BM25, and raw-file agent

- **Hypothesis:** ranked search plus iteration captures most of the available gain, and small corpora need no index at all.
- **Expected:** agent + BM25 lands +10 to +15 pts above one-shot BM25 at large scale. The raw-file agent (regex `grep` with matching lines, `glob`, `read`) ties it at 1k documents and loses clearly by 50k.
- **Falsified if:** agent + BM25 beats one-shot BM25 by under 5 pts, or the raw-file agent still ties at 50k documents.
- If the ceiling cannot beat agent + BM25 by 4 pts, the added architecture is not justified on quality either.

### Cost data already published

Use these as starting points for the cost axis. They come from different setups, so they are not directly comparable.

| Component | Index cost | Query cost | Source |
|---|---|---|---|
| BM25, one shot | No model tokens; about 7 min for 512k docs on 2 cores | 5.8K tokens per question; 68 ms P95 for search | Section 2.1; section 2.3, second repo |
| Agent + BM25 | Same as BM25 | 101K tokens, 5.8 calls (512k docs) | Section 2.1 |
| Raw-file agent | None | 226K tokens at 1,144 docs; 895K tokens and 36 calls at 512k | Section 2.1 |
| Dense, 0.6B embedder | Every corpus token embedded once; 3.15 GB for 1.54M chunks, or 197 MB in RAM as binary | 4.9K tokens per question, one shot | Section 2.1; section 2.3, first repo |
| Reranker, 0.6B, 100 long docs | None | 34 s median on a laptop GPU | Section 2.3, first repo |
| Hybrid + rerank + cited answer | As dense plus BM25 | 15.7K input tokens per question | Section 2.3, first repo |
| Query-time expansion | No model tokens; 653 s for 512k docs on 24 cores | About 335 judgments and 150K scorer input tokens per question | Section 2.4 |
| LLM enrichment | About 1,000 input and 190 output tokens per chunk | None extra | Upgrade the Retriever First |
| HippoRAG 2 | 7.5M tokens at 1,144 docs; 724M at 155M corpus tokens; about 2.9B extrapolated at 512k docs | 6.5K tokens per question | Section 2.1 |
| LightRAG | 34.6M tokens at 1,144 docs; about 102B extrapolated at 512k docs | 8.5K tokens per question on ERB; about 100K in GraphRAG-Bench | Section 2.1; GraphRAG-Bench |
| MS-GraphRAG | 35.1M tokens at 1,144 docs; about 7.9B extrapolated at 512k docs | 10.4K tokens per question on ERB; about 331K in GraphRAG-Bench (global mode) | Section 2.1; GraphRAG-Bench |
| Metadata links, validity from source | No published figure; no model tokens by design | Not published | Measure |

*Inference:* enriching 1.54M chunks would take about 1.5B input and 0.3B output tokens, the same order as HippoRAG 2. On a 32 GB CPU laptop, 8B embedders and rerankers are too slow for corpus-scale use, so treat them as hosted.

### Left out on quality grounds

- **MS-GraphRAG and LightRAG.** Both scored below one-shot BM25 on ERB at every tier they ran, and one of LightRAG's published wins reversed after bias correction. HippoRAG 2 is the stronger representative, so candidate 7 uses it.
- **Late chunking.** Two studies show losses or inconsistent results.
- **HyDE and multi-query as fixed steps.** Both were at or below plain BM25 on financial documents (0.544 and 0.640 against 0.644 R@5), and the agent already rewrites queries.
- **Late interaction** is not ruled out. It has no enterprise evidence yet, so test it as a swap for the reranker or the dense stage in candidate 2. Small models run locally.

## 8. Main risks to these conclusions

1. **Shared corpus.** Conclusions 1, 2, 4 and 6 lean on ERB. Its questions were generated from its documents, which favours word matching. The OrgForge flip shows how easily a synthetic corpus changes the winner.
2. **Real Slack is messier.** Short messages, missing context, jargon and typos could favour dense retrieval or thread-level enrichment.
3. **Moving models.** Results come from many models of different strength. Stronger agents may reduce the value of every retrieval add-on.
4. **Vendor leaderboards.** A [vendor post](https://www.codos.ai/blog/aethos-enterpriserag-benchmark-512k) claims 92.64 on ERB (now 98.36 on the official leaderboard) with an undisclosed architecture. It suggests headroom and says nothing about which design achieves it.
