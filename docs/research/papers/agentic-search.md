# Agentic search: what makes a searching agent answer better

Research date 2026-12-26. Claims with table references are in `agentic-search.jsonl`. Grades follow the brief. Scores are the papers' own. "Points" are percentage points.

**How much was read.** The JSONL marks each paper `full` or `partial`. `full` means the main text, tables and limitations, plus the appendices I needed. `partial` means the abstract, main tables, ablations and relevant sections. No code or model was run. Most of the controlled evidence comes from one benchmark, BrowseComp-Plus (BC+): 830 hard web questions over 100,195 fixed documents. None of it uses Slack, Linear or GitHub data.

**Who controls what.** *Server* means our context server can do it. *Owner* means only the person running the agent can. We can recommend owner choices and use them in our evaluation harness, but we can't rely on them.

## 1. Conclusions

1. **Better ranking is the largest proven gain a server can deliver (A).** With the agent unchanged, a stronger retriever added 7 to 22 points on BC+ for the four models in section 4. Reranking helped in three independent studies. The agent also makes fewer searches.
2. **Small agents gain a lot, but only if they keep searching (A for the gain, B for the condition).** Qwen3.5-4B went from 23.6 to 48.1 with a better retriever, and to 58.9 when its owner also hid old results. Qwen3-32B made fewer than one search per question and gained only 7 points. Given the right evidence, it scored 83. **The weakness of small models is finding evidence more than reading it.**
3. **"Small models gain most" is not a law.** On BC+ the mid-tier models gained most from a better retriever. The useful predictor is a model that iterates but has not yet saturated.
4. **Index short passages for keyword search, and add a read tool whenever results are cut off (B for passages, A for the read tool).** Passages beat truncated documents by 31 points under default BM25. With neural retrievers, truncated documents plus a read tool did as well or better, by 1 to 10 points. A read tool slightly hurt one agent when passages were already complete.
5. **Offer keyword and semantic search (A for adding semantic search to keyword search).** Removing semantic search costs more than removing keyword search. No study tested one fused tool against two separate tools.
6. **Exact match counts and reusable result sets look valuable and are cheap (C).** Removing them cost 8 to 12 points, but on one run of 100 questions.
7. **Hiding stale tool results helps small and mid-size agents (A, owner only).** Gains were 6 to 12 points on most small and mid-size models. Saturated models gained nothing or lost.
8. **Search makes agents worse at saying "I don't know" (A).** A prompt fixes more of this than server-side negative documents do. The server should report facts such as counts and coverage. It should not issue a confidence verdict.
9. **Use one agent by default (B).** At equal thinking budgets a single agent matched or beat multi-agent designs. Studies that favour subagents did not match budgets.
10. **Citations need checking (B).** Across 14 models, links usually worked (81 to 100%), but only 24 to 77% of cited claims were supported by the source.

### Two corrections for other notes

- `03-agent-vs-human-context.md` cites 93.1% against 87.1% as evidence for adaptive tool lists. Those figures count only the cases where the right tool was shown. **End to end the fixed list of five wins, 73.3 to 71.7** ([study](https://arxiv.org/abs/2605.24660), Table 1).
- `retrieval-components.md` recommends BM25 k1=0.9, b=0.4. That is fine for passages. On long, unsplit documents the same setting is poor: 25.9 against 50.6 after tuning. Our chunks avoid the problem.

## 2. What each side controls

### Server: tool shape, results, metadata, hints

| Choice | Best evidence | Grade |
|---|---|---|
| Stronger retriever | GPT-5 55.9 to 70.1, gpt-4.1 14.6 to 35.4 ([BC+](https://arxiv.org/abs/2508.06600), Table 1) | A |
| Rerank the first stage | gpt-oss-20b 57.2 to 68.9, GLM-4.7-Flash 44.5 to 58.6 ([Meng](https://arxiv.org/abs/2602.21456), Tables 8 and 9) | A |
| Passages, not truncated documents, for BM25 | 25.9 to 57.2 (Meng, Table 3) | B |
| Documents plus read tool, for neural retrievers | Qwen3-8B: 41.7 to 45.5 and 35.7 to 45.6 on two agents (Meng, Tables 3 and 4) | B |
| Read tool over truncated results | gpt-4.1 35.4 to 43.6 (BC+, Table 5) | A |
| Read tool over complete passages | 57.2 to 54.2 (Meng, Table 6) | X |
| Semantic plus keyword search | Without semantic: -4.7 ([A-RAG](https://arxiv.org/abs/2602.03442)) and -7.2 EM ([GRASP](https://arxiv.org/abs/2607.10463)). Without keyword: -1.5 and -1.2 | A / B |
| Ten results, not five | 75.8 to 81.2, one agent ([SAGE](https://arxiv.org/abs/2602.05975)) | B |
| Exact counts, not just "found" | 62 to 74, n=100 ([IndexAct](https://arxiv.org/abs/2610.07960), Table 2) | C |
| Reusable result sets | 66 to 74, n=100 (IndexAct, Table 3) | C |
| Agent's reason added to a dense query | +6.9, +3.7 and +0.4 on three agents, no training ([AgentIR](https://arxiv.org/abs/2603.04384), Table 2) | B |
| Better tool descriptions | +5.85 median, 67% more steps, 17% of cases worse ([study](https://arxiv.org/abs/2602.14878)) | B |
| JSON, not TOON | One 24B model fell from 89 to 53 on function calling with TOON, but gained 13 on another benchmark ([study](https://arxiv.org/abs/2605.29676)) | B |

### Owner: model, loop, context, stopping

| Choice | Best evidence | Grade |
|---|---|---|
| Hide old tool results, keep the last 5 | +10.8 for a 4B agent, +0.1 for gpt-oss-120B ([masking](https://arxiv.org/abs/2606.00408), Table 1) | A small, X saturated |
| Compact when a sub-task closes | 45.6 to 54.1 at 67% lower cost, n=150 ([SelfCompact](https://arxiv.org/abs/2606.23525), Table 4) | B |
| Abstention prompt | Abstention 50.2 to 60.2, answers 71.4 to 69.9 ([Over-Searching](https://arxiv.org/abs/2601.05503), Table 6) | B |
| Plan and reflect prompt | Qwen3-14B +12.5, o4-mini +1.1 ([BCAS](https://arxiv.org/abs/2603.08877), Table 2) | B |
| Separate verifier | GAIA 52.2 to 60.1 after four rounds ([DeepVerifier](https://arxiv.org/abs/2601.15808), Table 3) | B |
| Automatic multi-agent systems | Best system 81.6 against 83.9 for self-consistency ([study](https://arxiv.org/abs/2606.13003), Table 4) | X |

## 3. Recipes to adopt

### 3.1 Ranking
1. Index passages of at most about 250 words, with the title prepended.
2. Retrieve with BM25 and dense search, then rerank 50 to 100 candidates.
3. Return about 10 results. Use the models chosen in `retrieval-components.md`, and keep its no-reranker check, because a weak reranker can hurt a strong retriever.

The published settings were:
- **Meng:** BM25, then monoT5-3B over the top 50, returning 5. The repo [has code](https://github.com/ChuanMeng/text-ranking-in-deep-research) but no licence file, so reimplement it.
- **BCAS:** BGE-M3 hybrid, then `bge-reranker-v2-m3`, 100 candidates down to 5 ([code](https://github.com/kmccleary3301/BCAS_RAG), MIT). Gains levelled off after about three searches on multi-hop QA.

### 3.2 Search, page, read
Copy the interface of [Pi-Serini](https://github.com/justram/pi-serini) (MIT):
- `search` returns a `search_id` and the first results, and caches the full ranking.
- `read_search_results(search_id, offset, limit)` pages through that ranking.
- `read_document(docid, offset, limit)` returns numbered lines, 200 by default, with the total and `next_offset`.
- Each call takes a short `reason`. The paper requires it but never tests it.

With GPT-5 the bundle scored 74.6 against 58.3, and cost $95 instead of $400 (B). BM25 tuning, depth and tools are mixed together in that gain. Agents used the paging tool less than once per question, so fold paging into `search`.

### 3.3 Stateful search
From [IndexAct](https://github.com/legenduck/IndexAct) (no licence file, so reimplement):
- Every result set has a reference and an exact count.
- A later search can run inside an earlier set.
- Sets can be intersected, combined or subtracted.
- Text is returned only when the agent reads it.

The full system scored 73.5 against 69.4 for the best alternative on all 830 questions (B). It held at 70 to 74 as the corpus grew eightfold. Start with counts and "search within". Add set operations only if our test supports them.

### 3.4 Stale-result masking, for the harness
- Keep the last five tool results in full. Replace older ones with a one-line stub.
- Keep the stub's ref or URL and any error text. Wrong `open` calls rose from 18.6% to 22.6% when errors were hidden (4B model, n=100).
- Switch masking off for frontier models until tested. The paper covers no proprietary frontier model.
- Keeping the last three results also worked in SelfCompact: 45.6 to 51.4.

### 3.5 Rubric for compaction
SelfCompact ([code](https://github.com/tianjianl/selfcompact), MIT) compacts only if all of these hold:
- The current thread of work is closed.
- It reduces to three to five facts, each with a verbatim citation.
- Something new was learned since the last compaction.
- The agent is not stuck. "Stuck" means three of the last four searches found nothing new.

### 3.6 Stopping
- Show the remaining budget at each step.
- At 70% of the time budget, tell the agent to answer now and block the tools (Pi-Serini).
- Always force a final answer or an abstention. In Meng's replication, GPT-5.2 hit the 100-step cap on 354 of 830 questions and scored only 45.1.

These rules prevent wasted runs. No study isolates their effect on accuracy.

## 4. Frontier against small models

The same change produces very different gains. Read down each block.

| Change | Model | Before | After | Gain |
|---|---|---:|---:|---:|
| BM25 to Qwen3-Embedding-8B (BC+) | GPT-5 | 55.9 | 70.1 | 14.2 |
| | Claude Sonnet 4 | 14.3 | 36.8 | 22.4 |
| | gpt-4.1 | 14.6 | 35.4 | 20.8 |
| | Qwen3-32B | 3.5 | 10.4 | 6.9 |
| BM25 to AgentIR-4B (masking paper, unmasked) | Qwen3.5-4B | 23.6 | 48.1 | 24.5 |
| | Qwen3.5-9B | 28.9 | 54.9 | 26.0 |
| | gpt-oss-20B | 32.7 | 63.3 | 30.6 |
| Hybrid and rerank (BCAS, HotpotQA) | Llama-3.1-8B | | | 8.8 |
| | Qwen3-14B | | | 17.9 |
| | o4-mini | | | 1.1 |
| Masking (AgentIR-4B retriever) | Qwen3.5-4B | 48.1 | 58.9 | 10.8 |
| | gpt-oss-120B | 79.4 | 79.5 | 0.1 |

What this means for the product:
- **The target user is a recent small or mid-size open model that calls tools reliably.** On easier multi-hop QA, a strong model such as o4-mini had almost nothing left to gain.
- **Old or untrained small models won't use a rich tool set.** Qwen3-32B called the read tool 0.27 times per question. The first search response must therefore be good enough to answer from.
- **Small models under-search.** A distilled Qwen3-1.7B made 1.9 searches against its teacher's 3.0. Training it to always search raised HotpotQA F1 from 47.9 to 57.6 ([ASP](https://arxiv.org/abs/2604.04651)) (B).

### Small search agents for a local tier

| Model | Size | Evidence | Licence | Grade |
|---|---|---|---|---|
| [LiteResearcher-4B](https://huggingface.co/simplex-ai-inc/LiteResearcher-4B) | 8.8 GB on Hugging Face | GAIA 28.2 untrained, 55.6 after SFT, 71.3 after RL. BrowseComp only 20.3 | Apache-2.0 | B |
| [DR-Venus-4B-RL](https://huggingface.co/inclusionAI/DR-Venus-4B-RL) | 8.8 GB | BrowseComp 29.1. A 30B model summarises its pages | None stated | B |
| [AgentCPM-Explore](https://huggingface.co/openbmb/AgentCPM-Explore) | 8.8 GB | GAIA 63.9, as quoted by the two papers above | Apache-2.0 | C |
| [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B) | 9.3 GB | BC+ 48.1 with AgentIR-4B, 58.9 with masking | Apache-2.0 | B |
| [Harness-1](https://huggingface.co/pat-jj/harness-1) | 20B base, 42.8 GB | Trained for retrieval, not answering | Card states none | C |

RL after supervised training adds real gains (A), but the design matters: plain GRPO made DR-Venus slightly worse. **Start with Qwen3.5-4B.** It has the best evidence on a fixed corpus, needs no web-specific tools and has a clear licence. LiteResearcher-4B is the second arm. A 4B model should fit in 32 GB of RAM, but nobody has measured search runs of 30 or more calls on our laptop's CPU.

## 5. Evidence by topic

### Loops
Almost every strong result uses a plain ReAct loop: think, call a tool, read, repeat. Gains come from what surrounds the loop. On short multi-hop questions, returns flatten at about three searches (BCAS). On BC+, agents make 20 to 40.

### Grep against an index
On 100 BC+ questions, GPT-5.4-nano with only `read` and `grep` scored 61, against 45 with dense search and 32 with BM25 ([DCI](https://arxiv.org/abs/2605.05242), Table 5). It found fewer gold documents but used them better. This breaks with scale: a stronger agent fell to 37.5% at 400,000 documents. IndexAct offers the same precise operations over an index and did not degrade. **So give the agent exact phrase and term matching, but serve it from an index.**

In [the PwC grep study](https://arxiv.org/abs/2605.15184), changing the harness moved scores as much as changing the retriever. Delivering results as files instead of inline cut one setup from 93.1 to 55.2. Return results inline (C).

### Snippets against full text
The evidence is mixed:
- **Near tie:** A-RAG scored 74.1 with snippets plus read and 73.6 with full chunks.
- **Snippets win:** a trained 3B agent gained 12.2 EM points from sentence hits plus a read tool (GRASP).
- **More text didn't help:** automatic previews on every filter step cost 4 points, within noise (IndexAct). Three search APIs with different snippet richness tied at 25 to 26 of 100 ([study](https://arxiv.org/abs/2607.10198)).

The dependable benefit is fewer tokens. A-RAG used about a tenth as many retrieved tokens as naive agentic retrieval.

### Query decomposition and parallel work
- **Several queries in one call** mostly saves turns. Removing it raised calls from 4.8 to 6.8 without hurting Recall@1 ([AgenticRAG](https://arxiv.org/abs/2605.05538)). With GPT-5, three calls per turn scored 68 against 55 at a 25-turn cap, but the best scores at any cap were 73 and 70 ([W&D](https://arxiv.org/abs/2602.07359), n=100).
- **Against subagents:** at 1,000 thinking tokens, a single agent averaged .418 and parallel subtasks .369 ([Stanford](https://arxiv.org/abs/2604.02460)). That study used no live search tool.
- **For subagents:** splitting planner and searcher raised EM by 4.5 to 8.6 points at six model sizes ([study](https://arxiv.org/abs/2607.07548)). Budgets were not matched, and a fixed 32B model wrote the final answers in the split setup. Grade C.
- **A useful detail from the same study (B):** planner quality moved EM by about 11 points and searcher quality by about 2.6. A trained 1.7B searcher matched a frontier one under a strong planner. A frontier planner with a small local searcher is worth testing.

### Abstention
Search lowered average abstention accuracy from 54.7 to 47.7. When every retrieved item said the answer was unknown, models abstained 89 to 99% of the time. Planting such documents in the corpus still moved the average only to 53.8, against 60.2 for a prompt. An explicit "no match" field is a reasonable inference from this, not a tested result.

### Verification and citations
- Verifier passes helped in three separate systems. None matched total compute, and Argus was the only one compared with voting over repeated runs.
- They also break right answers. In DeepVerifier's first round, 12.8% of correct answers became wrong. Stop after three or four rounds.
- As tool calls rose from 2 to 150, supported citations fell from 78.6 to 16.7% for GPT-5.4 and from 80.0 to 57.9% for Claude Opus 4.6 ([PwC](https://arxiv.org/abs/2605.06635)). Only two models were tested, so grade C.

## 6. What failed or did not hold up

- **Query expansion without the agent's context.** 34.9 against 50.2 for plain dense search (AgentIR, Table 1).
- **Adding agent reasoning to BM25 queries.** 57.2 to 55.7. Use the reason for dense search only.
- **Reasoning rerankers.** No advantage over monoT5 in Meng, in line with `retrieval-components.md`.
- **Paging through results one at a time.** In [SWE-agent](https://arxiv.org/abs/2405.15793) it scored 12.0, worse than having no search tool at 15.7.
- **An untrained small model managing context.** 22.0 against 24.2 for doing nothing ([AdaCoM](https://arxiv.org/abs/2605.30785)).
- **Deduplication in Harness-1.** Turning it off slightly improved results. Mark repeats instead of silently removing them.
- **Voting across eight runs.** It added 1.2 points on one agent and lost 3 to 4 on two others (Argus, Table 2).

## 7. Recommended MCP tool contract

Three tools cover what was tested. `get_entity` and `get_history` from `03` may still be right for company data, but nothing here tests them. Add them as a separate arm.

### `search_context`

```json
{
  "queries": ["1 to 3 short queries"],
  "exact": ["ENG-1423", "connection reset"],
  "reason": "optional: the gap this search should fill",
  "filters": {"source": ["slack"], "after": "2026-10-01"},
  "within": "optional result_id",
  "limit": 10,
  "offset": 0
}
```

```json
{
  "result_id": "r7",
  "matches": {"exact_terms": 14, "after_filters": 6, "ranked_candidates": 100},
  "results": [{
    "ref": "slack:C12/1718.22#3",
    "title": "#payments: retry storm",
    "source": "slack", "author": "…", "date": "2026-11-02",
    "text": "passage of up to about 250 words",
    "complete": false, "seen_before": false
  }],
  "coverage": {"searched": ["slack", "github"], "not_searched": ["linear: sync failed"]},
  "next_offset": 10
}
```

| Choice | Why | Grade |
|---|---|---|
| Hybrid retrieval and reranking behind one tool | BC+, Meng, BCAS, AgentIR. One tool against two is untested | A for ranking, untested for the merge |
| `exact` terms and phrases, served by the index | DCI 61 against 45. Removing phrase and proximity search: 74 to 70, n=100 | B / C |
| Up to three queries per call | Fewer turns, about equal quality | C |
| Optional `reason`, used for dense search only | AgentIR and Meng used the full reasoning trace. A short argument is untested | B for the method, C for the argument |
| `within` an earlier result | IndexAct 66 to 74, n=100 | C |
| `limit` 10 | SAGE 75.8 to 81.2 | B |
| Passage text inline, not links or files | Meng: passages win for BM25, documents plus read for neural retrievers. The grep study on file delivery | B / C |
| Exact counts for exact terms only | IndexAct 62 to 74. Dense search has no true match count, so label ranked candidates separately | C |
| `complete` flag | A read helps only when text was cut (BC+, Meng) | A for the condition, untested as a flag |
| `seen_before` flag, repeats kept | A-RAG design. Harness-1 dedup result | C |
| Title and metadata in the indexed text | SAGE: BM25 +8.2, dense +0.9, mixed with LLM keywords | B |
| `coverage` facts and no confidence score | Reranker scores are a poor not-found signal (`02`). Official-looking panels raise false commitment ([study](https://arxiv.org/abs/2608.27167)) | C |

### `read_source`

```json
{"ref": "slack:C12/1718.22#3", "offset": 1, "lines": 100}
```

It returns numbered lines, the total line count, `next_offset`, and the source URL and version.

| Choice | Why | Grade |
|---|---|---|
| A separate read tool | BC+ +8.2 for gpt-4.1. Meng +4.2 on truncated BM25 documents | A when text was cut |
| About 100 lines per call | SWE-agent: 30 lines 14.3, 100 lines 18.0, whole file 12.7 | B, coding only |
| Exact refs that never change | Titles instead of URLs: open errors 18.6 to 20.8% | C |

### `check_quote` (experimental)

It takes a ref and a quote, and returns whether the exact text is there, with its line numbers. It would make citation checks cheap and deterministic. No study tests it. The need is graded B, the tool is untested.

### Rules for all tools

| Choice | Why | Grade |
|---|---|---|
| Few, non-overlapping tools | No search-specific test of tool count was found. A fixed five beat an adaptive list end to end | C |
| Descriptions give purpose, when to use, limits and parameters. No examples | Dropping examples did no significant harm | B |
| Plain JSON envelope with only needed fields, prose in `text` | TOON is risky on small models. Removing unneeded fields gave 8 to 38 points in an oracle test | B / C |
| Errors say what failed and give a valid next call | Keeping errors visible reduced repeat mistakes | C |
| Handles are explicit strings that expire with a clear error | MCP has no protocol session (`03`) | Spec, not evidence |
| The first response must be enough for a model that never reads further | Qwen3-32B reads 0.27 times per question | B |

## 8. Agent loop for our evaluation harness

```text
messages = [system, question]
for step in 1..max_steps:
    view = mask(messages, keep_last=5) if masking else messages
    out  = model(view + budget_line(step, tokens, seconds))
    if out is final: break
    if elapsed > 0.7 * time_limit:
        block tools; ask for a final answer or "not found"; continue
    results = run(out.tool_calls)          # at most 3 in parallel
    log(call, reason, refs_returned, refs_read, tokens, latency)
    messages += [out, results]
answer = {explanation with [ref] citations, exact answer or "not found", confidence}
```

**Starting settings.** One agent, `max_steps` 40, 10 results, plan-first prompt for small models only. The limits are my choices and should be set from pilot runs.

**System prompt, adapted from Pi-Serini and the abstention result:**

> Answer using only the tools. Start with short searches. Read a source when its text is cut off or you need to quote it. Search again only when you can name the missing fact. Before answering, check the candidate against every condition in the question. Cite a ref for each claim. The question may have no answer in these sources, or may rest on a false premise. If so, say what you checked and answer "not found".

**Model tiers**
1. A frontier Claude model through Claude Code.
2. A smaller Claude model through Claude Code.
3. Qwen3.5-4B running locally in the loop above.

Claude Code manages its own context, so test masking only in our own loop. Compare tools within a tier, never across harnesses.

**Arms, changing one thing at a time**
1. No tools.
2. BM25 only.
3. Full ranking.
4. Full ranking plus one contract feature.
5. Gold evidence supplied. The gap between arms 5 and 3 is what better search could still win.

**Metrics**
- Correct, wrong and "not found", scored separately. Include questions that have no answer.
- Gold-evidence recall at four stages: retrieved, shown, read, cited. This separates ranking failures from agent failures.
- Share of cited claims the source supports.
- Tool calls, tokens and seconds per correct answer.

**Sample size.** Run paired questions. If two versions disagree on 20% of questions, detecting a 5-point difference takes about 620 questions (80% power, 5% significance), and a 10-point difference about 150. This is my calculation and the 20% is an assumption. Most published ablations used 100.

**Data.** BC+ [questions](https://huggingface.co/datasets/Tevatron/browsecomp-plus) and [corpus](https://huggingface.co/datasets/Tevatron/browsecomp-plus-corpus) are MIT. Use a subset for the harness, then our own company-style data for decisions. OverSearchQA suits abstention tests, but its licence is CC BY-NC-ND, so don't redistribute or modify it.

## 9. Open questions to test

Ordered by how much they could change the design.

1. Does any of this transfer from web pages to Slack threads, tickets and pull requests?
2. Is one fused search tool as good as separate keyword and semantic tools, especially for small models?
3. Do exact counts and `within` still help at 600 or more questions, and for a 4B model?
4. Does a one-sentence `reason` argument recover the gain from the full reasoning trace? Does requiring it cost anything?
5. Does a `coverage` or "no match" field raise correct abstention without lowering accuracy?
6. With hybrid search, should results be complete passages, or longer documents cut off with a read tool? Does the answer differ by model size?
7. Can a 4B model finish a 30-call search on this laptop in acceptable time?
8. Does `get_history` beat plain search on questions about what changed?
9. Does `check_quote` raise the share of supported citations?
10. Does masking hurt current frontier models?

## 10. Limits of this review

- BC+ rewards finding rare facts across web pages. Several gains rest on that benchmark alone, including both BM25 tuning results, which were tuned on its own questions.
- Many 2026 papers here are preprints. AgentIR and BC+ share authors, so I don't count them as independent of each other.
- I found no published critique that overturns BC+ and no BC+ study of parallel subagents at equal budget. That was two targeted searches, not a systematic one.
- The multi-agent study's BC+ scores are far above other papers' scores for similar models. I could not tell how documents were supplied, so I use only its within-paper comparison.
- These repos had no licence file when checked: text-ranking-in-deep-research, IndexAct, observation-masking, DR-Venus, PL-Search, DeepVerifier, Sage and Agentic-Rag. A-RAG states MIT in its README and package file only. AgentIR's code is MIT, but its model card states no licence. **Reimplement from the papers, or ask the authors, before shipping any of it.**
