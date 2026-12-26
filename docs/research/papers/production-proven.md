# What has worked in real company deployments

Track: `production-proven`. Written 2026-12-26. One record per claim is in [production-proven.jsonl](production-proven.jsonl). Earlier findings in [../01-landscape.md](../01-landscape.md) are linked, not repeated.

Nothing here was run on our laptop. "Runs on our laptop" is a judgement from model size and published settings.

## Conclusions

1. **The best-supported ranking step is a second-stage reranker over a cheap first stage.** Comcast tested one in a randomised three-week production experiment: 11.9% fewer unanswered questions and 8.9% more positive feedback. Slack's learned reranker gave 9% more searches with a click. Handling time and escalations did not change at Comcast, so better retrieval did not show up in the business metric.
2. **No controlled test here shows that a knowledge graph beats good hybrid search in production.** LinkedIn's widely quoted 28.6% faster resolution compared its graph system with *manual work*. Its offline gain was over plain text embeddings, with no hybrid search or reranker. Dropbox tried a graph database and dropped it.
3. **Hybrid keyword plus vector search is the common design, but its evidence is mostly offline or descriptive.** Seven deployments with readable sources use it. Pure vector search caused most of Meta's group-search failures.
4. **Check citations in code, not with a prompt.** Bloomberg's word-overlap check cut answers with hallucinated citations from 18–31% to 0 (at most 0.6%) for about two extra seconds. Telling an 8B model to ground every sentence made it worse (31% to 54%).
5. **Do not rewrite or multiply every query by default.** Dell, rednote and Leboncoin each found cases with no gain or a loss. Rewriting helped only when aimed at a known fault, such as French queries over English documents.
6. **Missing content limits answers as much as ranking does.** At IBM, 40% of valid questions had no document that could answer them. Writers cut that to 25%, but search then missed the right topic 47% of the time.
7. **Permissions are the thinnest evidence in this track.** Several teams describe filtering at query time and checking again before display. None published a leak rate or the time a revoked permission takes to apply. If we measure both, we would be publishing something no source here has.
8. **Assistants help weaker performers most and can hurt the strongest.** This appears in Alibaba's randomised trial and in a separate staggered rollout at a software firm.

## Recipes to adopt

### 1. Hybrid search, then a small reranker (grade A for reranking, B for hybrid)

**Copy this shape**
- Run BM25 and vector search, join the lists, rerank the top 20, and pass the top 3 to the model. The 20 and 3 are Comcast's settings; its first stage was vector-only.
- Chunks: about 300 words, 50-word overlap, keep sentences whole, embed the title too. Comcast's 100-word chunks lowered answer quality by 5.7% (Table 1).
- Prefix each chunk with its document title and chunk number. Ericsson reports "major accuracy improvements" from this, without a figure.
- Keep a chat thread as one unit (Ericsson) and keep ticket sections separate (LinkedIn).

**Models**

| Part | Model | Size | Licence tag | Used by |
|---|---|---|---|---|
| Reranker | [ms-marco-MiniLM-L-6-v2](https://huggingface.co/cross-encoder/ms-marco-MiniLM-L-6-v2) | 22.7M parameters | Apache-2.0 | Stack Overflow, Atlassian |
| Embedding | [EmbeddingGemma-300m](https://huggingface.co/google/embeddinggemma-300m) | 303M parameters | Gemma terms, gated download | Atlassian's current default |
| Embedding, simpler licence | [bge-base-en](https://huggingface.co/BAAI/bge-base-en) | 109M parameters | MIT | Ericsson |

The licence column comes from Hugging Face metadata; I did not read those licence files.

**Limits of the grade.** Comcast distilled its own reranker from GPT-4 synthetic questions, on over 10M pairs and 10 T4 GPUs. Its data and code are not public. The off-the-shelf MiniLM has only Stack Overflow's offline result: about 6% better MRR than its first improved search. Test MiniLM on our own questions before relying on it.

### 2. Verify quotes before answering (grade B)

Source: Bloomberg's [EvidenT](https://arxiv.org/abs/2609.22537), section 3.3, prompts in Appendix D. No code link found.

1. Ask the model for passages copied exactly from the retrieved documents, as JSON: `passage_id`, `url`, `content`. Temperature 0.
2. Compute the share of the passage's 5-word sequences that also appear in the cited document.
3. Above 0.7: keep it. Above 0 and up to 0.7: cut it to the matching part.
4. At 0: look for another retrieved document that scores above 0.7 and correct the link. Otherwise drop the passage.
5. A second call writes the answer from surviving passages only and cites every sentence. Link each citation to the exact span.

At these settings 91% of passages survive and 0.6% of content remains unsupported (Table 7). For our MCP server, steps 2 to 4 need no model, so we can return verified spans and let the calling agent write.

Also copy Comcast's simple rule: if an answer has no citation, do not show it.

### 3. Filter by permission in the query, then check again (grade C)

Atlassian and Dropbox (its Nautilus engine) both describe this pattern:
1. Work out what the user can read now.
2. Put that limit inside the search query, not after it.
3. Before returning results, check each one again. Atlassian asks the source product; Dropbox checks in its orchestration layer.

The grade is C because these are descriptions without measurements. The design is still the safest one published. Google's [Zanzibar](https://www.usenix.org/system/files/atc19-pang.pdf) covers revocation order: tie each check to a version at least as new as the content. [OpenFGA](https://github.com/openfga/openfga) and [SpiceDB](https://github.com/authzed/spicedb) are open permission engines (Apache-2.0, licence files checked).

Better search also exposes documents that were badly secured all along. NVIDIA classified and excluded sensitive content before launch.

### 4. Two hashes per span for freshness (grade C, but cheap)

From [Notion](https://www.notion.com/blog/two-years-of-vector-search-at-notion). Store one hash of the text and one of the metadata for each span.
- Text changed: re-embed that span only.
- Only permissions or metadata changed: update the metadata without re-embedding.

Notion reports 70% less data volume and updates in under a minute. It uses xxHash64. The result is self-reported, but the logic is easy to test.

### 5. Few tools, with search, find and open (grade B)

From Microsoft's [AgenticRAG](https://arxiv.org/abs/2605.05538), tested before production only:
- `search`: up to 5 phrasings per call, up to 10 results each.
- `find`: exact text inside one document.
- `open`: a window of up to 1,800 lines.
- Stop after 15 rounds. Return title, filename, type and line numbers.

It scored 0.96 for factuality on WixQA, against 0.85 for E5 and 0.83 for BM25 (200 questions). It used 2.6 times the tokens on BRIGHT and 7.8 times on FinanceBench. Send simple questions to a single search. The paper reports weak results on questions that need many documents.

Dropbox, OpenAI and Vercel all cut overlapping tools after agents misused them.

### 6. A small human-labelled set that calibrates a model judge (grade B)

- Label 50 to 300 real questions by hand. This range is my suggestion. Comcast's retriever pilot used 50 pairs, Uber 100+ and Nubank a few hundred labels.
- Tune the judge prompt with [DSPy](https://github.com/stanfordnlp/dspy) or [GEPA](https://github.com/gepa-ai/gepa) (both MIT, licence files checked).
- Nubank's settings: 40/30/30 split, `auto=light`, minibatch 3. Accuracy rose on all four judges, for example 58.07% to 73.01% (Table 2).
- Dropbox cut its judge's error by 45% (8.83 to 4.86). Its optimiser also overfitted by copying keywords and changing the rating scale.
- Compare against "always pick the majority label". One Nubank manual prompt scored below that.

### 7. Record why each question failed (grade C)

Use IBM's five checks in order: valid question, correct class, article exists, search found it, good answer. This separates a content gap from a search fault. Airbnb found that "missing knowledge" labels should be collected at once, while others can wait.

## Evidence

### Controlled production tests

| Deployment | Design | Baseline | Result | No gain or harm |
|---|---|---|---|---|
| [Comcast](https://arxiv.org/abs/2405.00801) support search, 2024 | Randomised by agent-day, 3 weeks | Same system without reranker | No-answer rate −11.9%; positive feedback +8.9% (Table 6) | Handling time and escalation: no significant change |
| [Slack](https://slack.engineering/search-at-slack/) message search, 2017 | Shipped to 50% of users | Earlier relevance sort | Searches with clicks +9%; clicks at position 1 +27% | Earlier version was slightly worse than sorting by recency |
| [Meta](https://arxiv.org/abs/2304.09287) group search, 2023 | A/B, 4% of traffic | Existing vector retrieval | Score thresholds: click rate +0.86%, group joins +0.92% | Irrelevant matches remained |
| [Alibaba](https://arxiv.org/abs/2603.29888) support assistant, 2024 | 5,940 newer agents randomised, 4 weeks | No assistant | Issue identification time −7.9%; chat time −1.1%; dissatisfaction −3.4% | 3-day repeat contacts unchanged; top fifth of agents got worse |
| [LinkedIn](https://arxiv.org/abs/2404.17723) ticket graph, 2024 | Team split at random, about 6 months | **Manual work** | Median 7h to 5h; mean 40h to 15h (Table 3) | No sample size or significance test |
| [Nubank](https://arxiv.org/abs/2606.08867) customer agents, 2026 | Five A/B tests | Knowledge-base answers plus human transfer | Satisfaction score +12.3 to +40 points | Self-service −1.5 points in one test. The change was routines and action tools, not retrieval |
| [Microsoft 365 Copilot](https://arxiv.org/abs/2504.11436), 2025 | 7,137 workers in 66 firms, 6 months | No licence | Email time −1.4 hours a week | Meetings, documents and task counts unchanged; weekly use settled just under 40% |

Atlassian also claims an A/B test with 60% more successful results than "the next leading tool". It names no tool, sample or significance, so I grade it C.

**Related evidence that was not a randomised production test**
- [Brynjolfsson et al.](https://arxiv.org/abs/2304.11771): staggered rollout to 5,172 agents. Issues resolved per hour rose 15%, about 30% for less skilled agents, with a small quality drop for the best.
- UK [Department for Business and Trade](https://assets.publishing.service.gov.uk/media/68adbe409e1cebdd2c96a19d/dbt-microsoft-365-copilot-evaluation.pdf): 1,000 Copilot licences, 72% satisfied, but no evidence that time savings improved productivity.
- UK [Home Office](https://www.gov.uk/government/publications/m365-copilot-evaluation-report/m365-copilot-evaluation-report): 19 small timed workshop tests, 28% time saved on tasks of 5 to 20 minutes.

### Pilots and offline studies on company data

| Study | Result | Main weakness |
|---|---|---|
| [Bloomberg EvidenT](https://arxiv.org/abs/2609.22537) | Correct source cited: 73% to 93% (70B), 52% to 77% (8B), about 500 questions | One group. Its 5-month usage gains are not causal, by its own account |
| [Ericsson](https://arxiv.org/abs/2408.09277) CI/CD chatbot | Recall@3: BM25 91.60, vector 92.75, combined 95.10. Answers 61% correct | 72 answer questions; no user study |
| [Dell](https://arxiv.org/abs/2603.02153) query fusion | Hit@10 fell from 51.30% to 47.83%; retrieval time 54.60 to 65.98 s | 115 synthetic questions |
| [rednote SEARA](https://arxiv.org/abs/2507.06554) | 24 retrievers on 266 real questions; hybrid best, and the best setup differed by application | Labels made by a model |
| [LinkedIn SQL assistant](https://arxiv.org/abs/2507.14372) | Schema only 9%, full context 48%. Removing the jargon glossary: 49% | Single run |
| [Airbnb](https://aclanthology.org/2025.emnlp-industry.135/) agent feedback loop | Recall@75 .634 to .708; update cycle 3 months to weeks | Not clearly randomised |
| [IBM](https://arxiv.org/abs/2410.12812) documentation search | Helpful answers 32% to 27% after content was added, because search got worse | Percentages read from a figure; sample sizes not stated |
| [Microsoft RCACopilot](https://arxiv.org/abs/2305.15778) | Embeddings trained on own incidents: Micro-F1 .766, GPT embeddings .257 | Narrow incident task |
| [Meta incident search](https://engineering.fb.com/2024/06/24/data-infrastructure/leveraging-ai-for-efficient-incident-response/) | Root cause in the top 5 for 42% | Backtest; needs a fine-tuned model |

### Self-reported engineering accounts

- **Dropbox Dash.** Found BM25 "very effective on its own with some relevant signals". It precomputes relationships into text "bundles" and indexes them like documents. An index beats live search for quality, it says, but is "a ton of work". A simple MCP query could take 45 seconds. Its advice to starters is to begin with live tools. [Source](https://dropbox.tech/machine-learning/vp-josh-clemm-knowledge-graphs-mcp-and-dspy-dash)
- **Atlassian Rovo.** Mixes full indexing, linked-content-only and live search by source. [Source](https://www.atlassian.com/blog/atlassian-engineering/unraveling-rovo-search)
- **Slack enterprise search.** Fully live: stores no outside data and uses each user's own access. No quality or speed figures. [Source](https://slack.engineering/how-we-built-enterprise-search-to-be-secure-and-private/)
- **Uber Genie.** 70,000+ questions in 154 channels, 48.9% rated helpful. It indexed only widely readable sources, because answers appear in shared channels. [Source](https://www.uber.com/blog/genie-ubers-gen-ai-on-call-copilot/)
- **OpenAI data agent.** Uses pass-through permissions, and code that builds a table explained it better than its schema. No accuracy figures. [Source](https://openai.com/index/inside-our-in-house-data-agent/)
- **Notion.** Vector storage cost "millions" a year before its rebuild. [Source](https://www.notion.com/blog/two-years-of-vector-search-at-notion)

## What failed or was dropped

| Approach | Who | What happened |
|---|---|---|
| Graph database at query time | Dropbox; Writer (secondary source) | Dropbox cites latency, query patterns and difficult hybrid retrieval. Writer cites scale and cost, then stored the graph as JSON in a search engine |
| Separate vector index beside keyword search | [Facebook](https://arxiv.org/abs/2006.11632) | High performance cost, double maintenance and overlapping results. Moved vectors into the main index |
| Vector search for names | Meta, NVIDIA | Meta turned it off for exact-name searches: NDCG@5 +5.631% |
| Multi-query fusion as default | Dell | No significant gain, and slower |
| Query rewriting everywhere | rednote, Leboncoin | rednote: tended to lower relevance without a filter and reranker. Leboncoin: hurt its Confluence assistant |
| Many specialised tools | Dropbox, OpenAI, Vercel | Models chose badly. Vercel went from 80% to 100% after removing tools, on **five** questions |
| Sorting by relevance only | Slack | Slightly worse than recency until author, age and channel signals were added |
| Running your own assistant | Leboncoin | Retired in 2025 for ChatGPT Enterprise. A self-hosted Onyx pilot suffered from the load of running Vespa. Read in a [secondary summary](https://www.zenml.io/llmops-database/building-and-sunsetting-ada-an-internal-llm-powered-chatbot-assistant) only |
| Swapping the answer model freely | Ericsson | Expected query rewriting to need a major re-evaluation |

**A trust failure worth remembering.** In early 2026 a Microsoft bug let Copilot Chat summarise emails labelled confidential for weeks, despite data-loss rules ([TechCrunch](https://techcrunch.com/2026/02/18/microsoft-says-office-bug-exposed-customers-confidential-emails-to-copilot-ai/)). Labels need their own automated test, separate from read permissions.

## Patterns in at least three independent deployments

| Pattern | Deployments | Strength |
|---|---|---|
| Keyword plus vector search | Dropbox, Atlassian, Uber, NVIDIA, Ericsson, rednote, Facebook | Offline tests at Ericsson and rednote |
| Second-stage reranking | Comcast, Slack, Atlassian, Dropbox, Stack Overflow | Controlled tests at Comcast and Slack |
| Permissions enforced at retrieval | Atlassian, Dropbox, Slack, OpenAI, Comcast, NVIDIA | Descriptions only |
| Visible citations, and withholding weak answers | Comcast, Bloomberg, Meta (withholds low-confidence answers) | Offline test at Bloomberg |
| Model judge checked against human labels | Dropbox, Nubank, Airbnb | Offline tests |
| Fewer, broader agent tools | Dropbox, OpenAI, Vercel | Descriptions and one tiny test |
| Recency, author and activity signals | Slack, Dropbox, Atlassian | One controlled test, at Slack |
| Document quality or coverage limits answers | IBM, Uber, Vercel | Measured at IBM |

## Academic favourites that production did not support

- **Graph databases for retrieval.** Dropped by Dropbox and, second-hand, Writer. LinkedIn is the counterexample, with a weak baseline.
- **Multi-query fusion.** Dell found no significant gain. Microsoft does use several phrasings per call, to save rounds.
- **Vector-only retrieval.** Meta traced about 70% of failures to it. At Comcast, an older academic retriever (DPR) scored 42.8% below BM25 on recall. Newer embeddings beat BM25 by 33–38%, on 50 questions.
- **Offline gains as a proxy for business results.** Comcast improved answer quality without changing handling time.
- **Multi-pass answer verification.** Bloomberg rejected it because it takes two to three times as long. That is its argument, not a head-to-head test.

## What we should copy first

1. BM25 plus vectors in one store, with title prefixes and native units (threads, ticket sections).
2. A permission filter inside the query and a second check before returning anything. Test revocation and labels from the first release.
3. Two hashes per span, so permission changes apply without re-embedding.
4. MiniLM reranking of the top 20, switched on only if it wins on our own questions.
5. Three MCP tools: search, find and open. Return exact spans, dates, authors and links.
6. The 5-word overlap check on any quoted passage.
7. A labelled question set and a failure log that separates missing content from missed search.

**Leave for later:** a graph database, trained embeddings, default query rewriting and specialised agents. Store explicit links between tickets, pull requests and people as ordinary fields; that keeps the graph option open.

**Index or live search?** No controlled comparison turned up. Start with an index for sources whose terms allow it and live search for the rest, then measure.

## Gaps and reading limits

- **No replication found** for LinkedIn's graph result (one search). I did not search for replications of EvidenT, which is three months old.
- **Read in part only:** Alibaba, Brynjolfsson, Microsoft 365 Copilot, Facebook, Zanzibar, RCACopilot, IBM, both UK reports and the OpenAI post. Uber and Slack pages came through a page-extraction tool, so check their figures before quoting them.
- **Not reached:** DoorDash's and Pinterest's own posts, and the industry knowledge-graph article in CACM. No claim here rests on them.
- **Left out as weak:** a Cisco author's [ticket paper](https://arxiv.org/abs/2510.08667) reports resolution time down 45% across three teams, but the part I read gives no control group.
- Most companies published relative gains without absolute scores, and almost none released code or data.
