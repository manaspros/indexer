# Claim audit of reports 01 to 08

Checked 2026-12-26 against the original papers, licence files, terms and price pages.

## 1. Result

42 claims checked: **7 wrong, 20 confirmed with a caveat, 15 confirmed, 0 unverifiable.** Almost every number was copied correctly. The errors are in what a number was attached to, how it was generalised, and how large the sample was.

**What changes for the design**

1. **Validity handling needs both parts.** Show dates, because they settle conflicts when both versions are retrieved. Add `superseded_by`, because dates do not help when only the old version is retrieved (W2).
2. **Do not budget for whole-document chunk context.** The gain we quoted belongs to a cheaper method (W1).
3. **Test score blending beside RRF.** Equal weights were not the problem in the study we cited (W3, W4).
4. **Evaluate Omni's and PipesHub v1.3.0's permission code before writing ours** (W6).
5. **Treat the supersession result as a hint.** It rests on 15 questions (W5).
6. **The main direction stands.** Agent plus BM25, raw text kept as the source of truth, and retrieval before a knowledge layer all survive, on mostly synthetic data.

**How I read the sources.** I opened each source and checked the relevant tables and nearby text. I did not read every paper end to end, so each entry in the JSONL is marked `partial`. I did not search for replications; `replicated_by` and `contradicted_by` are null for that reason, and no paper is graded A. A grade of A on a licence, price or terms entry means only that the primary document says so.


## 2. Wrong

### W1. LLM chunk context

- **We say:** LLM-written context per chunk (priced at $780) gives +8.7 recall points under BM25 (08 lines 22 and 48; 02 line 214).
- **Source:** [Upgrade the Retriever First](https://arxiv.org/abs/2603.23533), Tables 4, 6, 9.
- **Finding:** The +8.7 belongs to enrichment (E: title, summary, keywords, questions; one short call per chunk). The $780 prices contextual retrieval (CR: the whole document sent with each chunk), which `cost_model.py` `context_tokens` models. CR under BM25 is 33.6 against 29.9, or +3.7 (my subtraction, Table 9). Recall is also measured inside one paper at a time, not across a corpus.
- **Right wording:** LLM enrichment (summary, keywords, questions) added 8.7 points under BM25 on Qasper; whole-document chunk context added about 3.7. At the paper's 1,000 input and 190 output tokens per chunk, enrichment of 200k chunks costs about $507 on Sonnet 5.6 batch, not $780.

### W2. Dates shown to the reader / validity

- **We say:** "Dates alone barely change model behaviour" (02) and "showing dates to the model is the cheap fix to try first" (05) (02 lines 23, 166, 331; 05 line 20; 03 line 54).
- **Source:** [StaleBench; Stale-Document Poisoning](https://arxiv.org/abs/2611.19752), StaleBench Table 4; Poisoning Fig. 3 and Table 7.
- **Finding:** Each number is right, but as general rules they contradict. In StaleBench all versions of a fact are in context, so the reader picks the latest year. In Stale-Document Poisoning only the old document is in context, so a date cannot reveal that it was replaced.
- **Right wording:** Dates fix the case where old and new versions are both retrieved (0.558 to 0.959). They do little when only the outdated document is retrieved (gap .12 to .14). That case needs an explicit validity boundary, and a model of about 70B or larger.

### W3. Fusion

- **We say:** "The weaker the dense model, the more it hurts"; +5.1 result labelled "Pre-registered, matched controls" (02 lines 18, 187, 194).
- **Source:** [Upgrade the Retriever First](https://arxiv.org/abs/2603.23533), Section 5.2; Tables 6 and 9.
- **Finding:** On Qasper the weak half was BM25 (29.9) and dense was strong (47.8); RRF scored 42.7. The contrast is marked exploratory. It holds for the free-prefix arm only: with enrichment the gap is +0.5 (CI includes 0), and on FreshStack RRF was 1.2 above dense (CI includes 0). The other loss (0.708 to 0.626) fused a static WordLlama model.
- **Right wording:** Equal-weight RRF can fall below its better half when either half is much weaker. Two tests show it: one with a static embedder, one an exploratory contrast on single-paper search. Confidence: moderate, not high.

### W4. Fusion

- **We say:** "RRF 0.695, tuned blend 0.726" (02 line 186).
- **Source:** [From BM25 to Corrective RAG](https://arxiv.org/abs/2604.01733), Section IV-C, Fig. 5.
- **Finding:** The 0.726 blend is a convex combination with alpha = 0.5, i.e. equal weights on scores. It was the best of the alphas tried on the same data.
- **Right wording:** RRF 0.695; equal-weight score blending 0.726 (alpha 0.5, best of the values tried). So the evidence is against rank fusion with k=60, not against equal weights as such. Add score blending as an ablation arm.

### W5. Supersession

- **We say:** RAG 66.1, Mem0 40.8, Zep 31.4 on supersession; "That is 73 questions" (05 line 19).
- **Source:** [Mem++](https://arxiv.org/abs/2610.02002), Tables 1 and 5.
- **Finding:** Scores exact, sample size wrong. The supersession slice is 15 questions; 73 is the whole benchmark. Scores are partial-credit rubric averages. With gpt-4o-mini as reader they are 56.7, 32.3 and 27.5. The source is the Mem++ authors testing their own system (Mem++ scored 67.7), so it needs an [A] label.
- **Right wording:** On 15 supersession questions about one synthetic company, plain RAG scored 66.1, Mem0 40.8 and Zep 31.4 (rubric credit; same order with a second reader) [A]. Suggestive only.

### W6. Permission sync code

- **We say:** "Permission-sync code is the part nobody gives away"; "must write permissions ourselves" (04 line 13 and section 4).
- **Source:** [Repository files](https://github.com/getomnico/omni), LICENSE; connectors/*/tests/test_permissions.py; PipesHub v1.3.0 connectors/sources.
- **Finding:** Report 01 found the opposite, and I confirmed it: Omni (Apache-2.0) has permission code and tests in its open connectors, and PipesHub v1.3.0 (Apache-2.0) has Slack and Linear permission code. Report 04 never lists Omni and judged PipesHub at head only.
- **Right wording:** Onyx and current PipesHub charge for permission sync. Omni and PipesHub v1.3.0 offer it under Apache-2.0. Evaluate those two before writing our own.

### W7. Model prices

- **We say:** GPT cache-write prices of $8, $2 and $0.10 labelled "P" (cost_model.py lines 35 to 37).
- **Source:** [OpenAI pricing page](https://developers.openai.com/api/docs/pricing), Standard, short context.
- **Finding:** OpenAI lists 30-minute cache writes at 1.25x input: $10, $2.50 and $0.125. No figure in report 08 changes. Script table 4 does: monthly cost at 200 people becomes $19,523 (was $17,549), $5,164 (was $4,671) and $634 (was $609).
- **Right wording:** gpt-6.3-astra (8.00, 10.00, 0.40, 40.00), gpt-6.2-sol (2.00, 2.50, 0.10, 10.00), gpt-6-luna (0.10, 0.125, 0.01, 0.50).


## 3. Confirmed with a caveat

### C1. Agent + BM25

- **We say:** Agent+BM25 69.4, one-shot 54.8, file agent 36.9 (02 lines 16, 50 to 56).
- **Source:** [BM25 Wins at Scale](https://arxiv.org/abs/2607.26497), Table 4.
- **Finding:** Exact, including both intervals. Same 150 questions, model and judge. The file agent hit its 80-call budget on 31% of full-scale questions in the main run. One synthetic corpus, one 27B model, one run, no hybrid or reranked arm.
- **Right wording:** Keep the numbers. Say "in one matched test of 150 synthetic questions" wherever they are quoted alone.

### C2. Graph as agent substrate

- **We say:** The same agent did no better over HippoRAG 2 than over raw files (02 lines 20, 58, 346).
- **Source:** [BM25 Wins at Scale](https://arxiv.org/abs/2607.26497), Table 3.
- **Finding:** 75.2 against 76.2 and 54.2 against 64.8 are exact. But seven tiers were tested, and HippoRAG 2 won one: 81.2 against 76.3 at 1,798 documents. Files won the other six. Tools and instructions differed by substrate.
- **Right wording:** Raw files beat HippoRAG 2 at six of seven corpus sizes for the same agent; HippoRAG 2 led at 1,798 documents. The gap was largest from 21,614 documents up.

### C3. Reranker size

- **We say:** 74.2 for a 0.6B reranker, 81.3 for 8B, 89.7 for the best hosted model (02 lines 19, 129, 308).
- **Source:** [SAG2](https://arxiv.org/abs/2610.22588), Table 15.
- **Finding:** Numbers exact. The scorer also steers query expansion inside SAG2, so this is not a reranking test. The 89.7 model (d1-ultra) is a decision model of undisclosed size. Size does not explain the order: a 4B decision model scored 81.73, above the 8B reranker. MuSiQue is Wikipedia multi-hop. Vendor-authored.
- **Right wording:** Inside one vendor's multi-hop pipeline, scorer choice moved R@10 from 74.2 (Qwen3-Reranker-0.6B) to 81.3 (8B) and 89.7 (hosted decision model). Scorer type mattered as well as size; not tested on workplace data.

### C4. Reranking

- **We say:** 63.6 to 67.6 to 74.5 R@10 (02 lines 19, 84 to 92).
- **Source:** [enterprise-search-rag (repo)](https://github.com/abhilashHQ/enterprise-search-rag), docs/benchmark.md, Dev ablations.
- **Finding:** Exact. Only the last 6.9 points come from the reranker; the first 4.0 come from fusion. 141 development questions, no interval given for either step. With the original prompt the answer gain was +3.3 [-1.8, 8.3], not significant.
- **Right wording:** Never shorten this to "63.6 to 74.5 from reranking". Reranking added 6.9 recall points on 141 development questions, with no significant answer gain until the prompt changed.

### C5. Raw text or facts

- **We say:** Raw chunks beat extracted facts by 15.9 and 22.0; storing both restored most of the loss (05 line 18).
- **Source:** [Fidelity Before Structure](https://arxiv.org/abs/2601.00821), Tables 1 to 3.
- **Finding:** Exact (43.9 against 28.0; 67.4 against 45.4) with strong controls. The extractor is the authors' own. Storing both was tested on LoCoMo only and scored 42.5, no better than raw text alone (43.9). The knowledge-update gap (+8.3, n=72) was not significant.
- **Right wording:** Add: "Adding facts to raw text gave no gain over raw text alone (42.5 against 43.9, LoCoMo)." Personal chat data, not workplace data.

### C6. Dates beside statements

- **We say:** Dates raised one reader from 0.558 to 0.959 (05 line 20).
- **Source:** [StaleBench](https://arxiv.org/abs/2611.19752), Table 4.
- **Finding:** Exact. The second reader agrees (0.611 to 0.957). Facts are templated Wikidata statements with correct years, and subjects are named in full. See W2 for the limit.
- **Right wording:** Two readers rose to about 0.96 when correct years were shown on templated facts.

### C7. Evidence gap

- **We say:** EnterpriseSaga: 37 against 96 with the right evidence (05 lines 90 to 92; 07 line 361; 08 lines 106 to 110).
- **Source:** [EnterpriseSaga](https://arxiv.org/abs/2612.25235), Table 1; Appendix D.1, D.8.
- **Finding:** 37.28 and 96.17 are exact. 37.28 is not the best system: the shell agent scored 45.85. The 96.17 reference takes the best-scoring evidence set per question, so it is optimistic. The corpus adds look-alike files; removing them raised hybrid from 25.49 to 39.19.
- **Right wording:** The best system scored 45.9 and the reranked pipeline 37.3, against 96.2 with the right evidence supplied. Fix 07 line 361, which quotes only 37.3.

### C8. Verified ontology

- **We say:** Verified ontologies added 8.2 to 13.2 points for all five agents; self-built gave nothing significant (07 line 18).
- **Source:** [OntologyBench](https://arxiv.org/abs/2612.10226), Table 8.
- **Finding:** Exact; self-built ranged from -2.4 to +3.0. The five "agents" are harness and model pairs built on four models. The benchmark authors wrote the gold ontologies and kept only questions the gold reproduces (311 of 311). Report 07 says so in its table but not in its conclusion.
- **Right wording:** Carry the selection caveat into conclusion 2.

### C9. Knowledge or machinery

- **We say:** Six sentences closed 90% of the lead on one model and all of it on two (07 line 19).
- **Source:** [Two Missing Facts](https://arxiv.org/abs/2609.22259), Abstract; Section 5.
- **Finding:** Exact. The summing note was written after reading 34 failures. The two "all of it" results are exploratory, and one is not detectable under the official scorer. The lift did hold on 120 new questions (+58 and +68).
- **Right wording:** Add: "one note was written after seeing failures; the two full closures are exploratory."

### C10. Typed graph

- **We say:** Closed nine-type graph 0.417 against 0.468 for vector search (07 line 17).
- **Source:** [Selective Forgetting](https://arxiv.org/abs/2608.28978), Abstract; Table 1.
- **Finding:** Exact; difference -0.050 [-0.085, -0.016]. The extractor was GPT-4o-mini, one call per turn. The authors say the result covers this pipeline, "rather than graph-structured memory in general".
- **Right wording:** One closed-schema graph built with GPT-4o-mini lost to vector search. It does not show that closed ontologies cannot help.

### C11. Search interface

- **We say:** SWE-agent 12.0, 15.7 and 18.0 (03 line 14).
- **Source:** [SWE-agent](https://arxiv.org/abs/2405.15793), Table 3; Section 5.1.
- **Finding:** Exact, on 300 tasks with GPT-4 Turbo: 36, 47 and 54 solved. "No search" still allowed ordinary shell commands. The paper gives no significance test for this row. It compares two agent interfaces, not agents with people.
- **Right wording:** Replace "Having no search tool" with "having only shell commands", and call it suggestive evidence rather than "the most direct evidence for the thesis".

### C12. Google rule

- **We say:** From 1 February 2027, tools that index for AI must use Google's MCP or CLI, unless certified internal (04 lines 10, 114 to 122).
- **Source:** [Workspace AI Tools Addendum; release notes](https://developers.google.com/workspace/release-notes), Addendum clauses 1 and 2; quota dashboard guide.
- **Finding:** Confirmed in the addendum and Google's release notes, but the linked addendum page shows no effective date. The rule also covers any tool driven by an agent or model, not only indexing tools. The administrator must attest that no third party uses the project to access Workspace data.
- **Right wording:** Add the release-notes link as the source for the date, and "any AI-driven tool" to the scope.

### C13. Slack internal apps

- **We say:** Internal customer-built apps are exempt from the reduced limits (04 lines 7, 43; 01 line 223).
- **Source:** [Slack docs](https://docs.slack.dev/app-management/distribution/), Changelog 2025-05-29; Distribution.
- **Finding:** Confirmed verbatim. Slack's two pages disagree on who is caught: the changelog says "commercially distributed" apps, the distribution page says any app installed outside its own org. Neither addresses an app created from our manifest.
- **Right wording:** State both definitions. Keep the plan to ask Slack in writing.

### C14. PipesHub v1.3.0

- **We say:** Apache-2.0, no ee directory, released 2026-11-22 (01 lines 24, 115).
- **Source:** [PipesHub v1.3.0](https://github.com/pipeshub-ai/pipeshub-ai/tree/v1.3.0), LICENSE; file tree; archive.
- **Finding:** Root licence and release date confirmed; no `ee` path among 14,201 files; no "PipesHub Enterprise License" text in the archive. One gap: `frontend/electron/package.json` says "UNLICENSED".
- **Right wording:** Add the Electron exception, and get it clarified before reusing the desktop client.

### C18. Strong pipeline

- **We say:** Hybrid + Cohere rerank 0.816 R@5; answers 0.251 to 0.282 (02 line 186).
- **Source:** [From BM25 to Corrective RAG](https://arxiv.org/abs/2604.01733), Main results; Section IV.
- **Finding:** Exact. The 0.282 answer score is for plain hybrid, not the reranked pipeline.
- **Right wording:** Write "BM25 to hybrid moved answer accuracy 0.251 to 0.282".

### C19. Small embedders

- **We say:** R@10: BM25 51.14, 0.6B dense 49.38, 8B dense 55.96, 8B + rerank 62.87 (02 line 190; 08 line 64).
- **Source:** [T-Search](https://arxiv.org/abs/2610.06782), Table 2, Appendix E.
- **Finding:** Exact, but these are tools inside the T-Search agent, averaged over seven English and Russian sets, and the reranker is an LLM.
- **Right wording:** Add "inside the T-Search agent".

### C23. Graph tools for agents

- **We say:** 0.688 document agent, 0.606 with graph tools at twice the tokens, 0.697 relations in text (02 line 230).
- **Source:** [Is GraphRAG Needed?](https://arxiv.org/abs/2606.25656), Tables 1 and 2.
- **Finding:** Exact (237K against 466K tokens). The authors' tuned graph agent reached 0.642 at 272K tokens, which our row omits. Biomedical data, about 109 questions.
- **Right wording:** Add "0.642 at 272K tokens after context optimisation".

### C28. Stale documents

- **We say:** 30 to 37% flipped; 66 to 75% when told to follow (02 line 166; 03 line 51).
- **Source:** [Stale-Document Poisoning](https://arxiv.org/abs/2609.31342), Abstract; Section 3.4.
- **Finding:** Exact, but each range is just two models, with only 51 and 53 questions (Section 3.4). The 317 is the whole benchmark. The validity-boundary test used 50 reversals.
- **Right wording:** Say "in one Qwen and one Llama model, on 51 and 53 questions".

### C31. Agent-built ontology

- **We say:** RAG 38.7, plus ontology 44.8; +11.6 on cross-source tasks (07 lines 56, 62).
- **Source:** [AutoOntologyBench](https://arxiv.org/abs/2611.27734), Table 2, Section 5.5.
- **Finding:** Exact. With each lane weighted equally the overall gain is +4.1, not +6.1.
- **Right wording:** Quote both weightings.

### C35. ERB leaderboard

- **We say:** Top score 98.36 (01); vendor post claims 92.64 (02) (01 line 30; 02 line 389).
- **Source:** [Leaderboard file](https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard), data/final_display_data/leaderboard.csv.
- **Finding:** Both real. 98.36 is in the current leaderboard file; 92.64 is the same vendor's October post.
- **Right wording:** In 02, add "now 98.36 on the official leaderboard".


## 4. Confirmed

| ID | Claim | Where | Source | Note |
|---|---|---|---|---|
| C15 | Apache-2.0; permission sync open | 01 lines 22, 93, 135 | [Omni](https://github.com/getomnico/omni), LICENSE; AGENTS.md | Licence file, 843 stars, and 1,074 against 52 commits all match. AGENTS.md reserves other features for a paid edition, and the list "may change". Its ParadeDB dependency is AGPL-3.0, as 01 says. |
| C16 | Fable 5.2, Opus 5.6, Sonnet 5.6 and Haiku 5.5 rows | cost_model.py lines 31 to 34 | [Anthropic pricing page](https://platform.claude.com/docs/en/about-claude/pricing), Model pricing; Batch processing | All input, 5-minute write, cache-read, output and batch prices match, as does the 30% tokenizer note. Haiku above 100,000 prompt tokens costs five times as much; the model's largest prompt is about 34,000, so it is unaffected. The script runs and its results tables match report 08. |
| C17 | BM25 68.8, bash agent 60.6, vector 51.4 correctness | 02 line 69; 03 line 34; 05 line 89 | [EnterpriseRAG-Bench](https://arxiv.org/abs/2605.05253), Results table | Exact; completeness 56.0, 61.1 and 42.9. MIT licence confirmed. Published by a search vendor. |
| C20 | SAG2 answers 62.53 against 50.17 for BM25 at 512k | 02 line 122 | [SAG2](https://arxiv.org/abs/2610.22588), Scaling appendix | Exact, same reader and tokens. The missing no-expansion arm on ERB is already noted in 02. |
| C21 | GraphRAG 71.17, RAG 65.77, RAG with equal tokens 71.01 | 02 line 226 | [RAG vs. GraphRAG](https://arxiv.org/abs/2502.11371), Same-token table | Exact. |
| C22 | LightRAG win rate 66.70% became 39.06% | 02 line 227 | [Unbiased GraphRAG evaluation](https://arxiv.org/abs/2506.06331), Main results | Exact; Agriculture set, with ties now allowed. Add "ties allowed", since that also lowers win rates. |
| C24 | 25.49 to 37.28 from a 4B reranker, same reader | 08 line 88 | [EnterpriseSaga](https://arxiv.org/abs/2612.25235), Table 1 | Exact. |
| C25 | Rerankers helped in 88.9% of enterprise experiments; deepest was best in 14.8% | 02 line 198 | [Drowning in Documents](https://arxiv.org/abs/2411.11767), Helps table | Exact. "Helped" means Recall@10 improved at one or more depths. |
| C26 | Hindsight 46.0, BM25 43.2, Mem0 25.7; updates 17.8, 25.2, 4.7 | 05 line 81 | [GroupMemBench](https://arxiv.org/abs/2605.14498), Main results | Exact, as are the $32.10 and $18.41 write costs. |
| C27 | Mem0 81.1, RAG 78.3, full context 77.2, Graphiti 56.0, Cognee 55.3 | 05 line 80 | [DMAS study](https://arxiv.org/abs/2601.07978), Table III | Exact. RAG is 78.31 with a spread of 5.75, so it is not separable from Mem0. Add "RAG and Mem0 are within noise". |
| C29 | MMEnterprise-Bench 52.6 to 68.0 from 10 to 50 records; 56.1 on temporal conflicts | 03 lines 17, 27 | [MMEnterprise-Bench](https://arxiv.org/abs/2610.27911), Results tables | Exact. |
| C30 | HERB: hybrid 20.61, agent with tools 32.96 | 02 lines 142 to 145 | [HERB](https://arxiv.org/abs/2506.23139), Main results | Exact; customer questions 0 against 41.35. |
| C32 | 200.9M billed input tokens and 17.1 h for 600 documents, exponent 1.67 | 05 line 137 | [Compiled LLM-Wikis](https://arxiv.org/abs/2612.35420), Table 3 | Exact; exponent interval 1.42 to 1.92, one sequential run per size. |
| C33 | Best decision F1 0.27 with 2017 classifiers | 07 line 96 | [Alkadhi et al.](https://arxiv.org/abs/1704.08500), Fine-grained classification table | 0.27 is the best decision score in the fine-grained cross-validation table. 8,702 messages confirmed. |
| C34 | `Project.slackChannelId`, `User.gitHubUserId`, untyped `ProjectHistory.entries` | 05 line 120; 07 lines 255, 256 | [Linear schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql), schema.graphql | All three are in the current schema. |

## 5. Where our reports contradict each other

| Topic | Conflict | Resolution |
|---|---|---|
| Slack threads for 2M messages | 04 assumes 200,000 threads (2.8 days); 08 assumes 400,000 (5.6 days) and prints that in the sample estimate | Different assumptions. 04 puts 40% of messages in replies; 08 puts every message in a five-message thread. 08 likely overstates calls, since a message with no replies needs none. Use 04's method, show 2.8 to 5.6 days, and measure the thread count |
| Threads for extraction | 05 and 07 use 200,000 threads for **1M** messages; 04 uses 200,000 for **2M** | Put messages, threads and reply share in one shared assumptions table |
| Dates | 02 says dates barely help; 05 says try them first | See W2 |
| Permission code | 04 says nobody gives it away; 01 names two Apache-2.0 sources | 01 is right. See W6 |
| MCP tools | 03 proposes four (`search_context`, `get_entity`, `get_history`, `read_source`); 07 proposes five (`search`, `resolve`, `get`, `neighbors`, `history`) | Undecided. 07 has no source-reading tool and 03 has no link-following tool. Pick one contract |
| Slack mode | 01 says design for live search first; 04 says index first through a customer-created app, with live search as fallback | A product decision, dependent on Slack's written answer |
| ERB top score | 01 gives 98.36; 02 gives 92.64 | Same vendor, different dates. See C35 |
| Claude token counts | 08 applies the 30% tokenizer increase and 2x hidden output; the cost tables in 05 and 07 do not | Reprice 05 and 07 with 08's method. 08 already gives $17.68 in place of 05's $10 |
| EnterpriseSaga | 05 and 08 include the 45.9 shell agent; 07 quotes only 37.3 | See C7 |

## 6. Not checked

Glean, Notion and Jira claims; GPU speeds and prices; Voyage and LlamaParse prices; the human-factors studies in 03; and the workshop papers cited there. Treat those as unaudited. OpenAI prices were read through a page-extraction tool, not from the raw page.
