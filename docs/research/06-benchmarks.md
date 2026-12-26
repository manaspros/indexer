# Track 6: which evaluation data to use, and whether it works here

Research date: 2026-12-26. OpenVINO model tests added 2026-12-27.

**Labels**

- **[M]** Measured on this laptop, from the downloaded files.
- **[P]** Published, at the linked page.
- **[C]** Computed from [M] or [P] figures, with the formula or inputs given.

## 1. Recommendation

| Role | Dataset | Why | Main problem |
|---|---|---|---|
| **Primary** | [EnterpriseSaga](https://arxiv.org/abs/2612.25235), Open split (580 questions) | Most room above current systems; multi-hop; gold files and answers | No licence stated; no conflict or unanswerable labels |
| **Secondary** | [EnterpriseRAG-Bench](https://huggingface.co/datasets/onyx-dot-app/EnterpriseRAG-Bench) ("ERB", 500 questions) | MIT; has Slack, Linear and GitHub; tests conflicts and missing answers | Nearly saturated; about 6% of questions have disputed gold documents |
| **Ontology test only** | [EntLORE](https://huggingface.co/datasets/Akrin-scitix/EntLORE) (907 questions) | Asks about ownership, membership and relations no document states; 2.1M tokens, so cheap to index | Non-commercial licence; only three source types, no chat |

1. **Use Saga to compare strong configurations.** The best published score is 67.5, against 95.7 when the reader is given the right evidence [P]. ERB's leader scores 98.4 [P], so good configurations bunch together there.
2. **Do not decide between components on a gap under about 6 points of answer score on Saga (580 questions).** That is the smallest difference it can reliably detect [C]. With 150 questions the limit is about 10 to 12 points.
3. **Run expensive LLM indexing on subset M, not S.** M has all 580 questions, 14,818 documents and 9.0M tokens [M]. S (150 questions, 3.1M tokens) is for smoke tests and for ruling out clear losers.
4. **Never build a subset from gold documents plus random ones.** That raised BM25 recall@10 from 33 to 69 [M]. Subsets need hard distractors.
5. **Test permissions ourselves.** No dataset above covers them. Section 7 lists two small starting points.
6. **Rerank locally with `ettin-reranker-150m-v1` or Qwen3-Reranker-0.6B.** On subset S, BM25 found 46.9% of the evidence in its top 20. Fusing BM25 with Qwen3-Embedding-0.6B and reranking 50 documents raised that to about 61.5% with either reranker [M]. ettin took about a third of Qwen's time on the Arc GPU (section 9).
7. **Do not use MiniLM or tiny embedders as the quality tier.** MiniLM reranking gave no detectable gain. `arctic-embed-xs` alone was far worse than BM25 [M].

**Before publishing results:** ask the Saga authors for a licence. I found no licence in the [download repository](https://github.com/Yang-Ch-iao/enterprisesaga-dataset), the Open zip or the site. Treat it as local evaluation only, and do not redistribute the corpus or our subsets. I have not contacted them.

## 2. Can each benchmark separate strong configurations?

The minimum detectable effect (MDE) is the true gap that a paired test finds 80% of the time at 95% confidence: `2.8 x SD of per-question differences / sqrt(n)`.

For ERB I computed the SD from the [per-question leaderboard results](https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard/tree/main/data/raw_data) of 20 systems. Saga publishes no per-question results, so its answer-score row borrows ERB's SDs of 45 to 52 points for mid-accuracy systems. Replace that with our own SD after the first two runs.

| Dataset | Metric | n | Best published | Room above it | MDE, points |
|---|---|---:|---:|---|---|
| Saga Open | Answer score | 580 | 45.0 on Open (Bash agent); 67.5 on Blind (Opus 5.5 agent) | 28 to the gold-evidence reference on Blind | **5.2 to 6.0** [C] |
| Saga Open | Recall@20 | 580 | 52.0 (all 966 questions) | 48 | **2.7 to 4.0** [C, SD measured on subset S] |
| ERB | Answer score, top-10 systems | 500 | 98.4 | 1.6 | **3.0** [C] |
| ERB | Answer score, basic systems | 500 | 50.6 (BM25) | Large | **6.5** [C] |
| EntLORE L3 | Accuracy | 234 | 43.1 | 26 to the gold-document reference | About 9 [C, assumes SD 50] |

**ERB is poor for top-end choices:**

- All ten leading systems get the same 417 of 500 questions right. Only 83 questions separate them [M].
- The gap between first and tenth is 7.5 points, and label disputes touch 5.8% of questions (section 4).
- It still works for basic systems and as a regression test.

**Saga caveats:**

- The 67.5 is an organiser's own run, listed as an "upload test", on the 386 Blind questions ([leaderboard](https://enterprisesaga-leaderboard.onrender.com/)). It is not independently verified.
- MDE covers question sampling only. It excludes variation between runs and judge error, so repeat close comparisons.

## 3. Primary dataset: EnterpriseSaga

### Published facts [P]

- 966 questions: 802 multi-hop, 143 synthesis, 21 single-file. 580 are Open (answers released) and 386 are Blind.
- One fictional software company over 18 months, 12 source systems, 809,170 files, 1.213B tokens.
- Two reviewers checked 100 questions before final corrections. 22 had partly unsupported reference answers and 6 had substantive problems in the answer breakdown. The authors say these were fixed. No post-fix error rate is given.

| System, all 966 questions | Score | Recall@20 | Input tokens per question | Median seconds |
|---|---:|---:|---:|---:|
| BM25 + reader | 20.5 | 40.5 | 27,041 | 11.2 |
| Dense (Qwen3-Embedding-4B) | 18.4 | 27.7 | 28,492 | 11.5 |
| Hybrid | 25.5 | 41.8 | 26,928 | 12.6 |
| Hybrid + Qwen3-Reranker-4B | 37.3 | 52.0 | 29,323 | 13.6 |
| Bash agent + reader | 45.9 | 48.2 | 1,322,055 | 499.7 |
| GPT-6.1-sol agent | 43.6 | 51.2 | 92,777 | 331.5 |
| Claude Sonnet 5 agent | 33.6 | 46.7 | 292,140 | 200.5 |
| Reader given gold evidence | 96.2 | n/a | n/a | n/a |

Score is the mean of correctness x completeness. Pipeline times cover the reader only.

### What I checked [M]

- The archive's SHA-256 matches. It holds 809,170 files with no duplicate paths or contents.
- All 2,220 annotated evidence files exist, and every per-file hash matches.
- I read 10 random questions against excerpts of their gold files. The key facts I looked for were there, and I found no wrong label. I did not re-derive every hop.
- 439 of 580 questions use evidence from more than one source.
- My BM25 gets recall@20 of 39.5 on the Open split, against 40.5 published for all 966 questions.

### Problems

- **Raw API JSON.** I removed markup, duplicate renderings, ids and URLs. That cut 1,199M tokens to **342M** and lost answer terms on 21 of 580 questions [M]. Index the normalised file, or parsing will dominate the comparison.
- **Skewed evidence.** Google Workspace supplies 1,702 of 2,568 evidence links. Slack has 358, Jira 232 and GitHub 2 [M]. There is no Linear. **Saga cannot tell us whether GitHub retrieval works.**
- **Unnatural questions.** The median is 58 words, full of role and phase descriptions [M]. Real users ask shorter ones.
- **No unanswerable questions.** The protocol scores every abstention as zero.
- **New.** The files are dated October 2026, and I found no independent audit.

### Tokens by source [M, estimated from 400 files per source, `o200k_base`]

| Source | Files | Raw, M tokens | Normalised, M tokens |
|---|---:|---:|---:|
| Google Workspace | 446,521 | 621.5 | 147.7 |
| Email | 163,093 | 46.6 | 46.6 |
| Jira | 72,397 | 335.5 | 59.2 |
| Confluence | 29,946 | 21.7 | 10.9 |
| Slack | 24,461 | 138.2 | 59.7 |
| Salesforce | 24,186 | 7.0 | 4.9 |
| GitHub | 14,507 | 16.1 | 4.4 |
| Five others | 34,059 | 12.3 | 8.1 |
| **Total** | **809,170** | **1,199** | **342** |

### Subsets [M]

Questions in S are sampled in proportion to question family and evidence-set size. Each subset holds:

- every annotated gold file for its questions
- hard distractors: the BM25 top 20 for the question and the top 10 for the gold answer
- random background files

| | S | M | Full |
|---|---:|---:|---:|
| Questions | 150 | 580 | 580 |
| Documents | 5,248 | 14,818 | 809,170 |
| Gold / hard / random | 644 / 3,104 / 1,500 | 2,220 / 8,598 / 4,000 | n/a |
| Normalised tokens | 3.14M | 8.99M | 342M |
| BM25 recall@10 | 36.4 | 34.0 | S questions 33.2; all 31.1 |
| BM25 recall@20 | 46.9 | 45.0 | S questions 40.8; all 39.5 |
| BM25 recall@50 | 66.6 | 59.7 | S questions 48.6; all 48.4 |
| Same size, random distractors only, recall@10 | 68.9 | 55.6 | n/a |

**LLM indexing cost.** A [scaling study on ERB](https://arxiv.org/abs/2607.26497) reports 724M build tokens for a 154.7M-token corpus with HippoRAG 2, 190M for 10.6M with MS-GraphRAG, and 73M for 3.0M with LightRAG [P]. At those ratios:

| Method | S, M tokens [C] | M, M tokens [C] |
|---|---:|---:|
| HippoRAG 2 | 15 | 42 |
| MS-GraphRAG | 56 | 161 |
| LightRAG | 76 | At least 219; its cost grows faster than the corpus |

### How subsetting biases results

- **Deep recall is inflated.** Recall@10 rises about 3 points, but recall@50 rises 11 to 18. Rerankers and agents that read deep lists will look better than they are.
- **It is unfair to BM25.** The distractors are the ones BM25 finds confusing. Dense retrieval faces few of its own hard cases, so its scores will be optimistic. Adding a strong embedder's top 20 would fix this.
- **It favours file-browsing agents and graph methods.** The same study found that a file-browsing agent led on small ERB corpora, and that BM25 overtook it at about 10M tokens [P]. Both our subsets are below that point.
- **Graphs will look cleaner.** Fewer repeated names means fewer entity-merging mistakes.

**Rule:** use M to choose between LLM-indexing methods. Then rerun the winner and BM25 at a larger size before believing the ranking.

### Ownership, status and relation questions

Saga has many, but the Open files do not label them. A keyword count finds people or ownership terms in 307 of 580 questions, status terms in 256 and dependency terms in 353 [M]. These overlap and overcount. The Blind split does label them: 99 of 386 are "responsibility and handoff" and 51 are "state change" ([leaderboard data](https://enterprisesaga-leaderboard.onrender.com/api/leaderboard)) [P].

These questions follow stated links across documents, so they test an ontology indirectly. EntLORE tests it directly.

## 4. Secondary dataset: EnterpriseRAG-Bench

### What I checked [M]

- 511,962 rows and 500 questions, as the card says. Every gold document exists.
- Total size is about **611M tokens**. Slack is 237M and Gmail 227M.
- My BM25 gets recall@10 of 67.4, against [68.4 published](https://arxiv.org/abs/2605.05253).
- I read 12 questions across nine types against excerpts of their gold documents. The answerable ones were supported. I did not verify that the "info not found" answer is truly absent.
- Ownership terms appear in only 27 of 500 questions. The separate 100 metadata questions have 31 and also ask about ticket status and deal stage.

### Label problems

The leaderboard publishes corrected gold sets for 50 systems. I compared them all with the original:

- **29 questions (5.8%) had the same gold-document change made for five or more systems** [M]. 13 are "conflicting info" and 8 "project related". Many of these remove an outdated document, which matters only if we require citing both sides.
- The IDs are in `erb-leaderboard\label_disputes.json` (path in section 8). Report scores with and without them.

Confirmed by reading the documents [M]:

| Question | Problem |
|---|---|
| `qst_0149`, `qst_0176` | They ask about the same GPU launch, and their gold answers differ: 7 April and 6 April 2026. A third Slack post says 8 April. |
| `qst_0016` | Gold says contractor access expires after 30 days. Another playbook says 90. The question names neither clearly. |
| `qst_0439` | Gold counts four incidents but lists five documents. The fifth describes fallback triggered by mistake. |

### Other flaws

- **110,471 of 121,390 Gmail documents are Python list text with literal `\n` characters** [M]. Clean them before chunking.
- Four document IDs appear twice [M].
- The authors list synthetic artefacts and overly focused chat threads as [limitations](https://arxiv.org/abs/2605.05253) [P].
- All three baselines score 100% on the 20 "info not found" questions [P], so they barely test abstention.
- The licence is MIT. Someone asked whether that covers the data ([issue 17](https://github.com/onyx-dot-app/EnterpriseRAG-Bench/issues/17)); the issue is closed and I saw no reply. The dataset card itself says MIT.

## 5. Ontology test: EntLORE

- **Contents [M]:** 2,341 documents (1,194 weekly reports, 794 knowledge-base pages, 353 incident tickets) and 907 questions: 469 L1 lookup, 204 L2 composition, 234 L3 latent relation. All 2,620 evidence pointers name a real document.
- **Relevant question types [M]:** incident responders in common (45), campaign attribution (40), departments affected (25), project roster (23), hierarchy (19), a person's projects (17), a person's department (17), component responsibility (12), project leadership (6).
- **Published L3 accuracy, mean of 8 models ([paper](https://arxiv.org/abs/2608.10679)) [P]:** GraphRAG 36.2, BM25 34.0, LLM-written wiki 27.7, flat RAG 18.9, agentic 13.5, gold documents 69.6.
- **Why it matters:** the average gain from a graph is small, but it is concentrated. On 42 department-attribution questions GraphRAG scored 53% and BM25 2% [P]. Report results by relation type.

Problems I found in 10 sampled questions and follow-up checks [M]:

- Dates were shifted for anonymity, but 523 documents with 2027 IDs still contain 2026 dates. Avoid it for time questions.
- Some "affected departments" answers look like lists of departments whose reports mention the tool. For Claude, Codex and Doris, another department's reports also mention it but gold omits it. For SGLang, gold includes "Rigel", "Sirius" and "Vega", which are not in the department names I matched.
- The licence is CC BY-NC-SA 4.0. Get advice before using it for a commercial product.

## 6. Other benchmarks considered

| Benchmark | Sources and size | Questions | Gold labels | Licence | Known flaws | Published baseline |
|---|---|---|---|---|---|---|
| [HERB](https://huggingface.co/datasets/Salesforce/HERB) | Slack, documents, meetings, PRs, URLs; I count 38,600 artefacts [M], paper says 39,190 | 815 answerable, 699 unanswerable [M] | Answers and citations; all resolve [M] | CC BY-NC 4.0 | Averages 71 citations per question [M], so recall@10 means little; Slack schema differs from the card [M] | Best agent 32.96 ([paper](https://arxiv.org/abs/2506.23139)) |
| [EnterpriseBench](https://github.com/ast-fri/EnterpriseBench) | HR, CRM, email, chat, GitHub, policies; 78 MB | [500 tasks](https://arxiv.org/abs/2510.27287), with access control | Not inspected | MIT | Hugging Face copy is gated, so I did not download it; tasks rather than document QA | Best agent 41.8% |
| [WixQA](https://huggingface.co/datasets/Wix/WixQA) | One help centre, 6,221 articles [M] | 200 expert, 200 simulated, 6,221 synthetic | Article IDs; all resolve for the first two sets [M] | MIT | One source; 79 of the 400 need several articles [M] | Expert set: context recall 0.73 BM25, 0.81 E5 ([paper](https://arxiv.org/abs/2505.08643)) |
| [LongMemEval](https://github.com/xiaowu0162/LongMemEval) | Personal chat histories | 500: multi-session, temporal, updates, abstention | Not inspected | MIT | Smaller set is [about 115K tokens per question](https://dev.to/penfieldlabs/we-audited-locomo-64-of-the-answer-key-is-wrong-and-the-judge-accepts-up-to-63-of-intentionally-33lg), so it fits in context | 30% accuracy drop for long-context models ([paper](https://arxiv.org/abs/2410.10813)) |
| [LongMemEval-V2](https://huggingface.co/datasets/xiaowu0162/longmemeval-v2) | 1,870 agent task histories; about 10 GB | 451 | Not inspected | Apache-2.0 | Over our disk limit; tests agent memory, not company search | Not checked |
| [LoCoMo](https://github.com/snap-research/locomo) | Ten long two-person chats | 1,540 in the audited set | Dialogue IDs | CC BY-NC 4.0 | [Audit by a memory vendor](https://dev.to/penfieldlabs/we-audited-locomo-64-of-the-answer-key-is-wrong-and-the-judge-accepts-up-to-63-of-intentionally-33lg): 6.4% wrong answers; judge accepted 63% of vague wrong ones | Not used |
| [TheAgentCompany](https://github.com/TheAgentCompany/TheAgentCompany) | Live GitLab, Plane, ownCloud, RocketChat; needs 30+ GB | 175 tasks | Task checkers | MIT | Tests doing work, not retrieval | [30% of tasks](https://arxiv.org/abs/2412.14161) |
| [WinSyn](https://arxiv.org/abs/2609.12171) | Synthetic project email | Not checked | Gold answers | Not checked | Email only | Below 80% on each set |
| [EnterpriseClawBench](https://arxiv.org/abs/2606.23654) | Real workplace sessions | 852 tasks | n/a | n/a | **Data not released** | 0.663 |

LoCoMo's audit applies to us too: **test our judge with deliberately wrong answers before trusting it.**

## 7. Permissions

- [clearance-bench](https://huggingface.co/datasets/NagaYu/clearance-bench) (synthetic) has 4,000 documents with access lists, 600 users, 240 queries and 50 revocation cases. It covers leaks through summaries and caches, which suits a context layer. Its card gives the licence as "other".
- [Partial Evidence Bench](https://arxiv.org/abs/2605.05379) has 72 tasks on whether a system admits that hidden documents limit its answer.

I read the clearance-bench card and the paper's abstract, and downloaded neither dataset. For our own test, add access lists to subset M and require zero leaks. Do not average leaks into a quality score.

## 8. Metrics

**Retrieval**

- Recall@10 and @20 on Saga: the best match to any one sufficient file set, as its protocol defines. Do not use the union of all evidence files.
- All-evidence@20: the share of questions with every needed file. Full-corpus BM25 gets only **9.7%** [M], which shows why multi-hop fails.
- nDCG@10, plus recall@50 to judge the candidate list before reranking.

**Answers**

- Correctness x completeness, using each dataset's published prompts and one fixed judge.
- Citation support: the share of claims that the cited text supports, and the share of citations that are gold or otherwise valid.
- Abstention: correct refusals on unanswerable questions and wrong refusals on answerable ones, always as a pair. ERB has 20 unanswerable questions, EntLORE 18 and HERB 699. Only HERB has enough for a usable rate.

**Cost**

- Indexing: LLM tokens, embedding tokens, wall time and disk.
- Per question: input, cached and output tokens, tool calls, and p50 and p95 latency.
- Plot score against cost per question, with indexing cost spread over a stated number of questions.

**Statistics**

- Use the same questions for every system, with a paired bootstrap over questions.
- Fix the reader when comparing retrievers. Change one component at a time from the best configuration.
- Develop on part of Open. Keep the rest untouched until the final comparison.

## 9. Local models on this laptop

### Qwen3, ettin and MiniLM on OpenVINO

Tested 2026-12-27 with OpenVINO 2026.5.1 on a Core Ultra 9 185H, its Arc iGPU and its AI Boost NPU. All models are int8.

**Quality on subset S, 150 questions [M].** Every reranker gets the same 50 fused documents, one 400-token chunk each. The chunk is the document's best match by Qwen embedding.

| Method | R@5 | R@10 | R@20 | nDCG@10 |
|---|---:|---:|---:|---:|
| BM25 | 27.0 | 36.4 | 46.9 | 31.2 |
| Dense, Qwen3-Embedding-0.6B | 27.9 | 37.4 | 44.6 | 32.2 |
| BM25 + dense, rank fusion | 27.6 | 39.1 | 50.9 | 32.6 |
| Fusion + MiniLM-L6 | 26.0 | 36.1 | 47.3 | 33.2 |
| Fusion + Qwen3-Reranker-0.6B | 38.7 | 50.6 | **61.6** | 44.2 |
| Fusion + ettin-reranker-150m-v1 | 37.5 | 51.5 | **61.5** | 46.2 |

Paired differences in R@20, with 95% intervals:

| Comparison | Points |
|---|---:|
| Qwen reranker over fusion | +10.7 ± 3.5 |
| ettin over fusion | +10.6 ± 3.4 |
| ettin over Qwen reranker | -0.1 ± 2.3 |
| MiniLM over fusion | -3.6 ± 4.2 |
| Fusion over BM25 | +4.1 ± 4.3 |
| Qwen reranker over BM25 | **+14.7 ± 4.2** |
| ettin over BM25 | **+14.6 ± 4.3** |
| MiniLM over BM25 | +0.4 ± 4.5 |
| Qwen dense over BM25 | -2.3 ± 5.1 |

- The reranker is where the gain is. ettin and Qwen cannot be told apart on 150 questions.
- Fusion's recall@50 is 69.4, which caps what any reranker of 50 documents can reach.
- Subset S flatters dense retrieval and deep lists (section 3). Confirm the ranking on subset M or the full corpus.
- The reranker instruction was the model card's default web-search one. I did not tune it.

**Speed [M], taken under load.** Other work on the machine used 22 to 91% of the CPU during these runs, so treat the times as upper bounds. Each run is 8 queries on the GPU or 2 on the CPU. Rerankers get 50 documents per query, averaging 420 to 575 tokens per pair including the prompt.

| Model | Device | Best run | Median run | Runs | Other CPU load |
|---|---|---:|---:|---:|---:|
| Qwen3-Reranker-0.6B | Arc GPU | 13.3 s | 13.4 s | 3 | 70 to 91% |
| ettin-150m | Arc GPU | 4.1 s | 4.1 s | 3 | 64 to 83% |
| MiniLM-L6 | Arc GPU | 0.55 s | 0.60 s | 3 | 40 to 90% |
| Qwen3-Reranker-0.6B | CPU | 80 s | 129 s | 2, and 1 over the 10-minute limit | 23 to 69% |
| ettin-150m | CPU | 36 s | 48 s | 3 | 71 to 88% |
| MiniLM-L6 | CPU | 4.2 s | 5.2 s | 3 | 65 to 88% |
| Qwen3-Embedding-0.6B | Arc GPU | 5.7 chunks/s | 5.5 chunks/s | 3 | 70 to 87% |
| Qwen3-Embedding-0.6B | CPU | 0.69 chunks/s | 0.63 chunks/s | 2, and 1 over the limit | 50 to 67% |

Reranker figures are each run's median query. Over all 150 questions on the GPU, also under load:

| Model | Median | p95 | Other CPU load |
|---|---:|---:|---:|
| Qwen3-Reranker-0.6B | 17.2 s | 21.8 s | 90% |
| ettin-150m | 5.9 s | 11.4 s | 82% |
| MiniLM-L6 | 0.96 s | 4.0 s | 90% |

**Embedding time.** All 10,484 chunks of subset S ran on the GPU at 5.45 chunks/s, averaging 335 Qwen tokens each. Full Saga (1.22M chunks) would take about **62 hours on the GPU** and about 20 days on the CPU under this load [C]. Subset M (about 30,000 chunks) would take about 1.5 hours on the GPU [C].

**Memory.** Python process, GPU runs, at the end: Qwen embedding 2.3 GB, Qwen reranker 2.0 GB, ettin 1.0 GB, MiniLM 0.8 GB. This includes the test data and may miss memory the GPU driver holds. The Qwen reranker used 2.3 GB on the CPU.

**NPU.** All four models compile and run with a fixed 512-token input, one sequence at a time. I timed random tokens only and did not measure retrieval quality.

| Model | ms per sequence | 50 documents [C] | Compile | Output similarity to CPU |
|---|---:|---:|---:|---:|
| MiniLM-L6 | 33 | 1.7 s | 17 s | 1.000 |
| ettin-150m | 125 | 6.3 s | 59 s | 0.986 |
| Qwen3-Reranker-0.6B | 315 | 15.8 s | 143 s | 0.991 |
| Qwen3-Embedding-0.6B | 330 | n/a | 195 s | 1.000 |

**Rerun on a quiet machine** (`ROOT` is the folder in section 10):

```
ROOT\bench-venv\Scripts\python.exe -I -X utf8 ROOT\bench-scripts\time_models.py ROOT\bench-data 3 20 20 640 3600
```

The arguments are repeats, GPU queries, CPU queries, chunks and the time limit per job in seconds. It prints a table with the CPU load beside each row.

### Earlier CPU tests with fastembed

Core Ultra 9 185H, 32 GB RAM, CPU only, mains power, fastembed on ONNX, 14 threads. Text is normalised Saga in 400-token chunks, averaging 285 tokens [M].

| Embedder | Licence | Chunks/s | Full Saga, 1.22M chunks [C] | Full ERB [C] |
|---|---|---:|---:|---:|
| `potion-retrieval-32M` (static vectors) | MIT | 5,993 | Minutes | Minutes |
| `snowflake-arctic-embed-xs` | Apache-2.0 | 33.7 | 10 to 13 h | 17 h |
| `bge-small-en-v1.5` | MIT | 14.1 | 24 h | 41 h |
| `granite-embedding-small-english-r2` | Apache-2.0 | 10.1 | 34 h | 58 h |
| `nomic-embed-text-v1.5-Q` | Apache-2.0 | 7.1 | 48 h | 82 h |

A complete run on subset S (10,484 chunks) with `arctic-embed-xs` took 400 seconds, or 26.2 chunks/s. That sets the slower end of its range. Expect the other models to slow down on long runs too.

| Reranker, 50 candidates | Licence | Seconds |
|---|---|---:|
| `ms-marco-MiniLM-L-6-v2` | Apache-2.0 | 1.4 on random chunks; **4.9 median, 6.9 p95 on real results** |
| `jina-reranker-v1-turbo-en` | Apache-2.0 | 2.8 on random chunks |
| `bge-reranker-v2-m3-int8` | Apache-2.0 | 14.6 on random chunks |

BM25 (Tantivy) indexed all 809,170 Saga files in 41 seconds, with a 228 MB index and queries at 30 ms p50 and 50 ms p95.

**Quality on subset S, 150 questions [M]:**

| Method | R@5 | R@10 | R@20 | R@50 | nDCG@10 |
|---|---:|---:|---:|---:|---:|
| BM25 | 27.0 | 36.4 | 46.9 | 66.6 | 31.2 |
| Dense, `arctic-embed-xs` | 14.2 | 23.1 | 30.3 | 41.6 | 19.6 |
| Both, rank fusion | 22.4 | 33.2 | 47.3 | 64.6 | 28.3 |
| Fusion + MiniLM reranker | 27.5 | 35.7 | 46.3 | 64.6 | 34.3 |

- Dense is worse than BM25 by 16.6 points at R@20 (95% interval 11.1 to 22.1).
- Fusion against BM25 (+0.4 ± 4.3) and reranking against fusion (-1.0 ± 3.7) show no detectable difference.
- The published gains came from 4B-parameter models [P]. The 0.6B and 150M models above show similar-sized reranking gains on subset S.
- nDCG treats every annotated file as relevant, uses the smallest sufficient set as the ideal, and is capped at 100. Do not compare it with other papers.
- Among the fastembed models, I measured quality for this embedder and reranker only.

**What this means:** use BM25 as the low-cost baseline, and fusion plus the ettin reranker as the first local quality tier. Hosted and 4B models are still untested here.

## 10. Reproducing this

Root: `C:\Users\manas\AppData\Local\Temp\claude\s\218274979183\scratchpad`. **This is a temporary folder that a reboot or cleanup can clear.** Move it if the work continues. Data and environment use about 6.2 GB, including the model files.

| Item | Path under the root |
|---|---|
| Python environment | `bench-venv\Scripts\python.exe` (run with `-I`) |
| Saga, raw and normalised | `bench-data\saga\corpus.parquet`, `corpus_norm.parquet` |
| Saga questions and answers | `bench-data\saga\open\` |
| Saga subsets | `bench-data\saga\subset_S.parquet`, `subset_M.parquet`, each with `_questions.json` |
| ERB | `bench-data\erb\documents\test.parquet`, `bench-data\erb\questions\test.parquet` |
| ERB label disputes | `bench-data\erb-leaderboard\label_disputes.json` |
| EntLORE | `bench-data\entlore\data\`, `bench-data\entlore\golden_packets.jsonl` |
| HERB, WixQA | `bench-data\herb\`, `bench-data\wixqa\` |
| Full-corpus BM25 results | `bench-data\saga\bm25_top100.json`, `bench-data\erb\bm25_top100.json` |

Scripts are in `bench-scripts`. Run order for Saga: `saga_to_parquet.py`, `saga_normalize.py`, `bm25.py <data> saga`, `subset.py`, `subset_quality.py`. `power.py` computes the ERB detectable differences.

For the OpenVINO tests, run `chunk_and_bm25.py <data>`, then `ov_bench.py <data> emb GPU 999999 32`, then `ov_bench.py <data> qwen|ettin|minilm GPU 150 10`, then `compare_rerankers.py <data>`. The model files are in `bench-data\ov\`.

## 11. Not done

- No LLM ran, so there are no answer scores, judge checks or agent costs of our own.
- Saga's answer-score MDE rests on ERB's variance.
- The subsets have no dense-retrieval distractors yet.
- No hosted or 4B embedder or reranker was tested.
- OpenVINO timings were taken on a busy machine. Rerun them with the command in section 9.
- The new rerankers were not run on subset M or the full corpus.
