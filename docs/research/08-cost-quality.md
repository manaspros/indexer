# Track 8: what will it cost, and how good will it be?

> Corrected 2026-12-26 after an independent source check. Remaining caveats: [papers/claim-audit.md](papers/claim-audit.md).

Research date: 2026-12-26. Every price below was read that day unless another date is given. The prices and formulas are in [cost_model.py](cost_model.py); run it to reproduce every figure marked **[C]**.

**Labels**

- **[P]** Published, at the linked page. **[P-vendor]** means the author sells or built the thing being scored.
- **[T]** Third-party or reseller figure, or one I saw only in a search result.
- **[C]** Computed by `cost_model.py` or by simple arithmetic from sourced inputs.
- **[A]** My assumption. Replace it with a measurement.

No figure here is a measurement of our product. None exists yet.

## 1. Conclusions

1. **Questions cost far more than indexing.** For 200 people, a mid-range hosted setup costs about $196 to backfill and $6,600 a month to answer 42,000 agentic questions [C]. Optimise the search loop first.
2. **The question bill mostly belongs to whichever agent runs the loop.** If the customer's own agent does the searching, the same setup costs us about $518 a month and the customer's model bill is about $6,222 [C]. Every estimate must show both lines.
3. **The cheapest hosted models have removed the price argument for local extraction.** Gated extraction for 200 people costs about $31 in batch mode on Claude Haiku 5.5 [C]. GPT-6 luna has the same list price. Local still makes sense for privacy, control and sustained load.
4. **Local is not free.** An owned RTX 5090 workstation is about $9,800, or $291 a month with power for a 50-person team [C]. On extraction it beats Haiku batch only when busy more than about 24% of the time [C].
5. **A CPU laptop can serve lexical search but not LLM extraction.** At measured laptop speed, the 200-person extraction would take about 399 days [C].
6. **We cannot yet promise a quality number for any profile.** I found no published result for a local LLM searching a realistic Slack, Linear and GitHub corpus, and none for decision extraction from Slack. The product should print "not measured" until we have run the tests.
7. **Do not sum component gains.** Published work shows that components substitute for each other. Short LLM enrichment added 8.7 points under BM25, but nothing meaningful once a strong embedder and reranker were present ([2603.23533](https://arxiv.org/abs/2603.23533)) [P].
8. **Build our own small experiment runner and borrow ideas from syftr.** A 39-configuration plan costs about $14,300 at ceiling prices, against about $2.4M for the full grid [C].

## 2. Swappable components

Each table keeps to its own benchmark. **Scores in different tables, or in different columns, cannot be compared.**

### Parsing

Slack, Linear, GitHub and most wiki pages arrive as text and need no parser. This applies to PDFs, slides and scans only.

| Tier | Choice | Price | Licence, hardware | ParseBench-2 overall |
|---|---|---|---|---|
| Top | LlamaParse Agentic Plus | [$31.25 per 1,000 pages](https://www.llamaindex.ai/pricing) [P] | Hosted | 90.1 |
| Mid | LlamaParse Cost Effective | [$3.75 per 1,000 pages](https://www.llamaindex.ai/pricing) [P] | Hosted | 84.6 |
| Local, GPU | [Infinity-Parser2 Pro](https://huggingface.co/infly/Infinity-Parser2-Pro) | Hardware | Apache-2.0; 35B parameters | 77.1 |
| Local, CPU | [Docling](https://github.com/docling-project/docling) | Hardware | MIT code; 0.60 pages/s on 4 Xeon threads ([report](https://arxiv.org/abs/2408.09869)) | Not tested there |

- [ParseBench-2](https://arxiv.org/abs/2611.17400) is **written by LlamaIndex, which sells the winner** [P-vendor]. Seven of 18 adjacent pairs of commercial parsers were not clearly separated.
- Docling's own docs give 7.9 pages/s on an RTX 5090 and 1.5 on CPU with 16 threads, without OCR ([docs](https://docling-project.github.io/docling/usage/gpu)) [P-vendor].
- [MinerU](https://github.com/opendatalab/MinerU) adds terms on top of Apache-2.0. Check them before bundling it.

### Chunking and context

| Tier | Choice | Cost for 50k documents | Evidence |
|---|---|---|---|
| Top | LLM-written context per chunk, Sonnet 5.6 batch | $780 [C] | About +3.7 recall points under BM25 on Qasper. Short LLM enrichment (summary, keywords, questions) gained more, +8.7, for about $507. Within the equivalence margin once a strong embedder and reranker are used ([2603.23533](https://arxiv.org/abs/2603.23533)) |
| Mid, local | Split at headings; add title, section path, author and date | About $0 | Heading chunks won on one dataset and lost on the other |

Start with the free prefix. The paid version is worth testing only for a lexical-only profile.

### Embeddings

| Tier | Choice | Price per 1M tokens | Licence, hardware | Quality |
|---|---|---|---|---|
| Top | voyage-4-large | [$0.12](https://docs.voyageai.com/docs/pricing), 33% off in batch [P] | Hosted | nDCG@10 0.851 [0.817, 0.884] ([AIMultiple](https://aimultiple.com/embedding-models), 200 questions) |
| Mid | voyage-4 | [$0.06](https://docs.voyageai.com/docs/pricing) [P] | Hosted | 0.829 [0.794, 0.864], same test |
| Local, GPU | [Qwen3-Embedding-8B](https://huggingface.co/Qwen/Qwen3-Embedding-8B) | $0.024 on a rented H100 [P] | Apache-2.0 | MTEB(LLM) 77.0 |
| Local, small | [Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) | $0.004 on a rented H100 [P] | Apache-2.0 | MTEB(LLM) 72.5 |

- The Voyage intervals overlap, so that test does not separate the two models.
- H100 costs and MTEB(LLM) scores come from [The Embedder's Dilemma](https://arxiv.org/abs/2608.12875), Table 18, at $2.49 an hour.
- In one agentic-search test, Recall@10 was 55.96 for Qwen3-8B, 51.14 for BM25 and 49.38 for Qwen3-0.6B ([T-Search](https://arxiv.org/abs/2610.06782), Table 2) [P]. A small embedder may add little over BM25.
- Other list prices: [text-embedding-3-large](https://developers.openai.com/api/docs/pricing) $0.13, [gemini-embedding-2](https://aistudio.google.com/docs/pricing) $0.20.

### Lexical and vector store

| Tier | Choice | Price | Licence |
|---|---|---|---|
| Hosted | turbopuffer | [Minimum $16, $256 or $4,096 a month by plan](https://turbopuffer.com/pricing) [P] | Proprietary |
| Self-hosted, larger | [Qdrant](https://github.com/qdrant/qdrant) or [Vespa](https://github.com/vespa-engine/vespa) | Server | Apache-2.0 |
| Default | Postgres with [pgvector](https://github.com/pgvector/pgvector) and [pg_textsearch](https://github.com/timescale/pg_textsearch) | Server | PostgreSQL-style |

- [ParadeDB](https://github.com/paradedb/paradedb) is AGPL-3.0, which matters if we bundle it.
- The store mainly affects cost and speed. On EnterpriseRAG-Bench, binary vectors with rescoring matched exact search (67.5 against 67.6) in 197 MB of memory ([repo](https://github.com/abhilashHQ/enterprise-search-rag)) [P-vendor].

### Reranker

| Tier | Choice | Price | nDCG@10, one independent test |
|---|---|---|---|
| Top, hosted | Voyage rerank-3 | [$0.05 per 1M tokens](https://docs.voyageai.com/docs/pricing) [P] | 0.7971 |
| Alternative | Cohere Rerank 4 Pro | $2.50 per 1,000 searches [T]; [Cohere's page](https://cohere.com/pricing) shows no price | 0.7929 |
| Local, GPU | [Qwen3-Reranker-8B](https://huggingface.co/Qwen/Qwen3-Reranker-8B), Apache-2.0 | Hardware | 0.8061 |
| Local, small | [Qwen3-Reranker-0.6B](https://huggingface.co/Qwen/Qwen3-Reranker-0.6B), Apache-2.0 | Hardware | Not tested |

- Scores are from a [public course project](https://github.com/vkehfdl1/jev-reranker) on multilingual data [P]. Voyage claims the opposite order, with rerank-3 ahead of Qwen3-8B by 3.02% ([post](https://www.mongodb.com/company/blog/product-release-announcements/introducing-rerank-3-and-native-rerank)) [P-vendor].
- **Reranking is the best-supported upgrade.** On [EnterpriseSaga](https://arxiv.org/abs/2612.25235), adding Qwen3-Reranker-4B to hybrid search raised the score from 25.49 to 37.28 with the reader fixed [P].

### LLM extraction

| Tier | Choice | Batch price per 1M, in / out | Value accuracy on text |
|---|---|---|---|
| Top | Claude Opus 5.6 | [$2 / $10](https://platform.claude.com/docs/en/about-claude/pricing) [P] | Not tested |
| Mid | Claude Haiku 5.5, or GPT-6 luna | [$0.05 / $0.25](https://platform.claude.com/docs/en/about-claude/pricing), [same](https://developers.openai.com/api/docs/pricing) [P] | Not tested |
| Local | Muse Glimmer 1.5 or Qwen4-35B-A3B | Hardware | Not tested |

The nearest benchmark is the [Structured Output Benchmark](https://arxiv.org/abs/2604.25359) (April 2026, older models, from a vendor that also enters its own model) [P-vendor]. Value accuracy on text was 0.801 for Qwen3.5-35B, 0.798 for GPT-5.4, 0.779 for Claude Sonnet 4.6, 0.778 for Gemma 4 31B and **0.667 for gpt-oss-20b**. Mid-size open models can match hosted ones at filling fields. That does not show they can recognise a decision in a Slack thread.

### Query planning and agentic search

Same corpus, 966 questions, one system per row ([EnterpriseSaga](https://arxiv.org/abs/2612.25235), Tables 1 and A20) [P]:

| System | Score | Input tokens per question | Median seconds |
|---|---|---|---|
| Hybrid + reranker, one shot | 37.28 | 29,323 | 13.6 |
| GPT-6.1-sol agent | 43.60 | 92,777 | 331.5 |
| Claude Sonnet 5 agent | 33.58 | 292,140 | 200.5 |
| Shell agent | 45.85 | 1,322,055 | 499.7 |
| Reader given the correct evidence | 96.17 | n/a | n/a |

**An agent loop is not automatically better.** One agent lost to the one-shot pipeline at ten times the tokens. The rows differ in model and budget, so they compare whole systems.

| Tier | Choice | Price per 1M, in / cached / out |
|---|---|---|
| Top | Claude Fable 5.2, or GPT-6.3-astra | [$8 / $0.20 / $40](https://platform.claude.com/docs/en/about-claude/pricing), [$8 / $0.40 / $40](https://developers.openai.com/api/docs/pricing) [P] |
| Mid | Claude Sonnet 5.6, or GPT-6.2-sol | $2 / $0.10 / $10 for both, same pages [P] |
| Economy | Claude Haiku 5.5, or GPT-6 luna | $0.10 / $0.01 / $0.50 for both, same pages [P] |
| Local | [T-Search](https://huggingface.co/t-tech/T-Search) (35B, Apache-2.0) or Muse Glimmer 1.5 | Hardware |

T-Search is an open model trained only to find evidence. It averaged 56.0 Recall@10, 14.4 points above its base model ([paper](https://arxiv.org/abs/2610.06782)) [P-vendor]. It is the most interesting local candidate for this step, though its test sets are not workplace data.

### Answering model, sync and storage

- **Answering:** use the planner's tiers. It should be swappable on its own, because many customers will bring their own agent.
- **Sync:** write our own connectors. [Nango](https://github.com/nangohq/nango) and [Airbyte](https://github.com/airbytehq/airbyte) are under Elastic License 2.0, which is not open source; [dlt](https://github.com/dlt-hub/dlt) is Apache-2.0. Hosted Nango starts at [$50 a month](https://www.nango.dev/pricing) [P].
- **Sync time matters more than sync price.** One `conversations.replies` call per thread at Slack's [50 a minute](https://docs.slack.dev/changelog/2025/05/29/rate-limit-changes-for-non-marketplace-apps/) for internal apps takes about 5.6 days for 2M messages, and 56 days for 20M [C], assuming five messages per thread [A]. Track 4 covers the limits.
- **Storage:** [Cloudflare R2](https://developers.cloudflare.com/r2/pricing/) moves to $0.0185 per GB-month for new subscriptions from 1 January 2027 [P]. It is negligible here.

## 3. Local LLMs

### Which models are realistic

| Model | Licence | Fits | Published quality |
|---|---|---|---|
| [Muse Glimmer 1.5 30B](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B) (Dec 2026) | Apache-2.0 | 24 GB card; 17.4 GB of 4-bit weights | AutomationBench 65.0, DeepSearchQA 90.7 [P-vendor] |
| [Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B) (Dec 2026) | Apache-2.0 | 96 GB card at FP8 (60.2 GB). Reports for 24 GB cards conflict | AutomationBench 57.9, DeepSearchQA 88.6, from Meta's card |
| Qwen3.6-27B / 35B-A3B | Apache-2.0 | 24 GB card at 4-bit | tau2 airline 77.9% / 75.6% [T] |
| [gpt-oss-20b](https://huggingface.co/openai/gpt-oss-20b) | Apache-2.0 | 16 GB card | tau2 airline 53.1% [T]; weakest on field accuracy above |
| [Gemma 4 E4B](https://huggingface.co/google/gemma-4-E4B-it) | Apache-2.0 | CPU laptop, about 6 GB RAM | 20 of 20 on one author's sanity check |

The tau2 figures are OpenRouter runs [reported by Wafer](https://www.wafer.ai/compare/best-open-weight-models-for-tool-calling), which sells inference. In [one person's test](https://iamag.it/en/news/muse-glimmer-1-5-vs-qwen4-35b-local-test-llama-cpp), Muse returned clean JSON in 5 of 5 tries and Qwen4 in 1 of 5. Five tries is a hint, not a result.

**Recommendation:** test Muse Glimmer 1.5 first for extraction and search, with T-Search as a second search candidate. Do not offer LLM features on CPU.

### Measured speed

[FastGPU dataset](https://huggingface.co/datasets/fastgpu/llm-serving-gpu-benchmarks), vLLM, 1,024 tokens in and 512 out, timed 2026-12-26 [P]. The publisher earns commission on GPU rentals.

| Card, model | Output tok/s, 1 user | 16 users | 64 users | Watts at 64 |
|---|---|---|---|---|
| RTX 4090, Muse 1.5 | 50.4 | 410.7 | 640.8 | 412 |
| RTX 5090, Muse 1.5 | 82.5 | 821.0 | 1,467.8 | 575 |
| RTX PRO 6000, Muse 1.5 | 76.7 | 912.7 | 1,883.0 | 537 |
| RTX PRO 6000, Qwen4-35B | 163.9 | 905.3 | 1,808.0 | 413 |
| Laptop i5-7200U, Gemma 4 E4B ([source](https://aitoollabs.dev/posts/best-small-llm-for-cpu/)) | 3.9 (reads 11.2) | n/a | n/a | n/a |

**Main caveat:** these GPU runs capped context at 4,096 tokens. Our search loop reaches about 26,000, which leaves room for fewer users at once. Treat the GPU counts below as minimums.

### True cost

- **Card:** the cheapest new RTX 5090 was [$7,288.90 on 15 December](https://originalpricing.com/gpu-prices/) [T], against a $1,999 launch price. The rest of the PC is $2,500 [A], and I spread both over 36 months [A].
- **Power:** [14.06 cents per kWh](https://www.eia.gov/electricity/monthly/epm_table_grapher.php?t=epmt_5_3), US commercial, October 2026 [P].
- **Rented server:** Hetzner's 96 GB RTX PRO 6000 machine is [€999 a month plus €999 setup](https://www.hetzner.com/dedicated-rootserver/matrix-gpu/) [P], or $1,068 at the [ECB rate](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/eurofxref-graph-usd.en.html) for 24 December.
- **Backfill only:** renting an RTX 5090 at [$1.39 an hour](https://www.runpod.io/pricing) [P] would finish the 200-person extraction in about 18.9 hours for $26 [C]. That is close to Haiku's $31.

| Owned RTX 5090, extraction mix [C] | Cost per 1M tokens |
|---|---|
| Busy 100% of the time | $0.030 |
| Busy 25% | $0.100 |
| Busy 5% | $0.476 |
| Haiku 5.5 batch, for comparison | $0.105 |
| Muse 1.5 hosted, at [OpenRouter's price](https://openrouter.ai/api/v1/models) | $0.438 |

This compares price, not quality.

## 4. The cost model

### Formulas

```text
corpus tokens = messages x 100 + documents x 2,000 + tickets x 400 + PRs x 800
backfill      = pages x page price
              + chunk-context tokens x batch price        (optional)
              + corpus x 1.1 overlap x embedding price
              + extraction tokens x batch price
monthly new   = backfill / 24 months of history x 1.3 for edits
search loop   = new tokens x cache-write price + repeated tokens x cache-read price
              + output x output price
per question  = searches x rerank tokens x rerank price + search loop + final answer
infrastructure = server + storage with 2 backups + GPUs
GPUs          = busy-hour GPU-seconds / 3,600 / 70%, rounded up
```

### Main assumptions

| Assumption | Value | Basis |
|---|---|---|
| Corpus per person | 10,000 messages, 250 documents, 100 tickets, 150 PRs | Your 200-person case; tickets and PRs are [A] |
| Questions | 10 per person per working day | [A] **The least certain input** |
| Search loop | 6 tool calls, 103,600 input tokens, 77% of them cached | Shaped to match 5.79 calls and 101K tokens in [track 2](02-retrieval-evidence.md); the cache share is [C] |
| Billed against visible output | 2x, for hidden reasoning | [A] |
| Claude tokens | 1.3x | [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing) says about 30% more [P] |
| Documents needing a parser | 20%, 4 pages each | [A] |
| Extraction | 20% of threads and documents; ceiling uses 100% | Track 5's design |
| Busiest hour | 20% of the day's questions | [A] |
| Server | One [Hetzner](https://www.hetzner.com/cloud/general-purpose) machine, €73 to €453 a month | Price [P], sizing [A]. No failover |

### Profiles

| Profile | Parse | Embed, rerank | Extract | Search and answer |
|---|---|---|---|---|
| Ceiling | LlamaParse Plus, Sonnet chunk context | voyage-4-large, rerank-3 | Opus 5.6, everything | Fable 5.2 |
| Balanced | LlamaParse Cost Effective | voyage-4, rerank-3 | Haiku 5.5, gated | Sonnet 5.6 |
| Economy | Docling | voyage-4-lite, rerank-3-lite | Haiku 5.5, gated | Haiku 5.5 |
| Local GPU | Docling | Qwen3 0.6B pair | Muse 1.5, gated | Muse 1.5 on owned RTX 5090s |
| Local server | Docling | Qwen3-8B, 0.6B reranker | Muse 1.5, gated | Muse 1.5 on rented RTX PRO 6000s |
| Lexical only | Docling | None | None | The caller's agent, not included |

"Ceiling" means the most expensive credible choice per slot. Whether it is actually the best has to be tested.

### Results [C]

| Company | Profile | Backfill | New data / month | Per question | Questions / month | Servers and GPUs / month | Total / month |
|---|---|---|---|---|---|---|---|
| **50 people**, 10,500 questions | Ceiling | $1,776 | $96 | $0.58 | $6,098 | $79 | $6,274 |
| | Balanced | $49 | $3 | $0.16 | $1,650 | $79 | $1,732 |
| | Economy | $9 | $0.49 | $0.012 | $121 | $79 | $201 |
| | Local GPU (1 card) | $0 | $0 | in servers | $0 | $370 | $370 |
| | Local server (1) | $1,068 setup | $0 | in servers | $0 | $1,148 | $1,148 |
| | Lexical only | $0 | $0 | caller pays | $0 | $79 | $79 |
| **200 people**, 42,000 questions | Ceiling | $7,105 | $385 | $0.58 | $24,392 | $129 | $24,906 |
| | Balanced | $196 | $11 | $0.16 | $6,600 | $129 | $6,740 |
| | Economy | $36 | $2 | $0.012 | $484 | $129 | $615 |
| | Local GPU (3 cards) | $0 | $0 | in servers | $0 | $1,006 | $1,006 |
| | Local server (3) | $3,205 setup | $0 | in servers | $0 | $3,335 | $3,335 |
| | Lexical only | $0 | $0 | caller pays | $0 | $129 | $129 |
| **2,000 people**, 420,000 questions | Ceiling | $71,046 | $3,848 | $0.58 | $243,922 | $516 | $248,286 |
| | Balanced | $1,961 | $106 | $0.16 | $66,002 | $516 | $66,624 |
| | Economy | $364 | $20 | $0.012 | $4,842 | $516 | $5,377 |
| | Local GPU (26 cards) | $0 | $0 | in servers | $0 | $8,135 | $8,135 |
| | Local server (23) | $24,574 setup | $0 | in servers | $0 | $25,090 | $25,090 |
| | Lexical only | $0 | $0 | caller pays | $0 | $516 | $516 |

- **Staff time is excluded.** I assume 4 hours a month for hosted profiles and 12 for local, at $100 an hour [A]. For local at 200 people that adds $1,200, more than the hardware.
- **Buying cards needs cash up front.** Three workstations are about $29,000 [C].
- **Twenty-six desktop cards is not a sensible design.** At 2,000 people, use datacentre GPUs or a hosted model.
- **Local backfill time on one RTX 5090:** about 5, 20 and 199 hours for the three companies [C].

### Who pays [C]

If the customer's agent runs the loop, with 200 people:

| Profile | Context layer / month | Customer's model bill / month |
|---|---|---|
| Ceiling | $892 | $24,014 |
| Balanced | $518 | $6,222 |
| Economy | $282 | $333 |

### Sensitivity [C]

Balanced, 200 people. The first-year base is $86,074, including staff time and one full re-index.

| Driver, low / high | Low | High |
|---|---|---|
| Questions per person per day, 2 / 40 | $22,712 | $323,682 |
| Search and answer model, Haiku / Fable | $15,403 | $299,577 |
| Tool calls per question, 3 / 12 | $55,069 | $154,983 |
| Prompt cache, works / never hits | $86,074 | $178,090 |
| Tokens per tool result, 1,200 / 8,000 | $60,128 | $133,641 |
| Share of questions needing the loop, 20% / 100% | $37,049 | $86,074 |
| Billed against visible output, 1x / 4x | $82,778 | $92,665 |
| Documents needing a parser, 5% / 60% | $85,776 | $86,869 |
| Extraction coverage, 5% / 100% | $86,027 | $86,325 |
| Messages per person, 3,000 / 30,000 | $86,005 | $86,271 |

The order of work follows from this: cap tool-result size, keep prompts cacheable, send easy questions to one-shot search, then try cheaper models. Shrinking the index saves almost nothing.

### Check against track 5

- The script reproduces track 5's option A at $10.35 (Haiku) and $207 (Sonnet). Its arithmetic is right.
- Those totals leave out the 30% tokenizer increase, which track 5 mentions but does not apply, and hidden reasoning tokens. With both, the figures become **$17.68 and $354**.
- That figure covers 1M messages. The case here has 2M, which gives $31.46 on Haiku.
- Track 5's conclusion stands: accuracy limits extraction, not price.

## 5. How to build honest curves

### Experiment design

1. **Fix the test first.** Use real questions with evidence labels, split into development and held-out sets. Follow track 5's rule that question writers never see system output.
2. **Measure the ceiling, plus two controls:** the reader given correct evidence, and plain BM25. These bound what any component can add.
3. **Swap one component at a time** from the ceiling: 8 components with 2 alternatives each is 16 runs. This finds cheap substitutes that do no harm.
4. **Test interactions with a fractional factorial.** Take the 8 components at two levels in 16 runs. In a resolution IV design, main effects stay clear of two-way interactions, but [some two-way interactions are confounded with each other](https://www.itl.nist.gov/div898/handbook/pri/section3/pri3344.htm). Add targeted runs for any that look large.
5. **Confirm about 6 finalists** on the held-out set. Report only those numbers.

That makes 39 configurations. At 600 questions each, it costs about $14,320 at ceiling prices or $4,407 at balanced prices, including an Opus judge at $0.03 per answer [C].

**Save money by stage.** Score parsing, embedding and reranking on evidence recall, which needs no answering model. Reuse cached stage outputs. Run the full pipeline only for survivors.

### Interactions to test

| Pair | Why |
|---|---|
| Chunk context x retriever strength | Shown to substitute for each other ([2603.23533](https://arxiv.org/abs/2603.23533)) |
| Embedder x reranker | A reranker can hide a weak embedder. Voyage reports +20.56% over BM25 but +5.08% over its own best embedder ([post](https://www.mongodb.com/company/blog/product-release-announcements/introducing-rerank-3-and-native-rerank)) [P-vendor] |
| Reranker x agent loop | Both recover missed evidence [A] |
| Chunk size x retrieval depth | Small chunks need deeper retrieval ([2610.08452](https://arxiv.org/abs/2610.08452)) |
| Planner x tool-result size | Small models may fail sooner on long contexts [A] |

### Statistics

- **Compare systems on the same questions** and report a paired interval, as [Miller 2024](https://arxiv.org/abs/2411.00640) recommends. Resample by thread or project, because questions from one source are not independent.
- **Size the test for the smallest gap that matters** [C]:

| Gap to detect | Systems disagree on | Questions, one test | Questions, 10 tests |
|---|---|---|---|
| 3 points | 20% | 1,737 | 2,946 |
| 5 points | 10% | 307 | 520 |
| 5 points | 20% | 621 | 1,052 |
| 10 points | 20% | 150 | 253 |

- **Correct for picking winners.** The best of 39 looks better than it is, so quote held-out scores only.
- **Draw the frontier as a band.** Bootstrap the questions, rebuild the frontier each time, and show how often each configuration stays on it. Call two configurations tied when the interval includes zero.
- **Check the judge against people**, then correct for its bias with [prediction-powered inference](https://arxiv.org/abs/2301.09633).
- **Run important configurations at least three times.** Agents vary between runs.

### Cost accounting rules

- Record raw token counts by type: new input, cache write, cache read, visible output and reasoning. Reprice later from a dated table.
- Report cost with a cold cache and at the hit rate observed in real use.
- Use batch prices only for work that can wait.
- Count failed calls, retries and refusals.
- Show cost **per correct answer** beside cost per question.
- Report median and 95th-percentile latency as a third axis.
- For local, record GPU-seconds and utilisation, never "$0".
- Keep one-off and recurring costs apart. They combine only at a stated question volume.

**Prices change quickly.** Google lists Gemini 3.8 Flash at $0.75 input until 31 December 2026 and [$1.50 from 1 January](https://aistudio.google.com/docs/pricing) [P]. A curve without a price date is misleading.

### Prior work and whether to reuse it

| Project | What it does | Licence, last commit | Use it? |
|---|---|---|---|
| [syftr](https://github.com/datarobot/syftr) ([paper](https://arxiv.org/abs/2505.20266)) | Searches about 10^23 flows for accuracy against cost, and stops weak runs early using confidence intervals | MIT, Oct 2025 | **Borrow the early stopping and frontier logic.** The repo looks dormant. Main studies cost $125 to $2,300 each |
| [AutoRAG](https://github.com/Marker-Inc-Korea/AutoRAG) | Originally a greedy search, one stage at a time | Apache-2.0, Dec 2026 | No. The project is now a local search product and the optimiser sits under `legacy` |
| [RAGO](https://github.com/google/rago) ([paper](https://arxiv.org/abs/2503.14649)) | Models serving speed and hardware; does not measure answer quality | Apache-2.0, **archived Aug 2026** | Ideas only |
| [RAG-Stack](https://github.com/haiqiang-zhang/rag-stack) ([paper](https://arxiv.org/abs/2608.03487)) | Searches quality and serving speed together, and moves a frontier to new hardware | Apache-2.0, Nov 2026 | Later, if we need to predict speed on new hardware |
| [ai4rag](https://github.com/IBM/ai4rag) | Tunes RAG templates over any OpenAI-compatible endpoint | Apache-2.0, Dec 2026 | Possible starting point; it fits template RAG better than agent loops |
| [Agentic AutoRAG](https://github.com/Agentic-Systems-Lab/Agentic-AutoRAG) ([paper](https://arxiv.org/abs/2610.08452)) | An LLM proposes the next configuration after sorting failures into retrieval or generation | MIT, Oct 2026 | **Borrow the failure sorting.** Its paper reports 77% against 71.5% for the best baseline [P-vendor] |

Two findings shape our plan:

- IBM found that about 10 trials matched a full grid of 162 configurations, and that **choosing the model first** worked better than following pipeline order ([2505.03452](https://arxiv.org/abs/2505.03452)) [P]. Its more complex optimiser was no better than random search.
- syftr found that frontiers flatten: large cost increases bought little extra accuracy ([2505.20266](https://arxiv.org/abs/2505.20266)) [P]. Its search used public question sets, so rerun it on ours before relying on that.

**Recommendation:** write a small runner over our own component interfaces, storing one row per question per configuration. Add [Optuna](https://github.com/optuna/optuna) (MIT) later if the space grows. Existing tools do not model permissions, sync, supersession or an external agent paying for the loop.

## 6. How to show this to a team

### Profile format

```yaml
profile: balanced
version: 3
components:
  parse:    {use: llamaparse, tier: cost_effective, only_for: [pdf, pptx, scan]}
  chunk:    {use: headings, prefix: [title, section, author, date]}
  embed:    {use: voyage-4, batch: true}
  store:    {use: postgres}
  rerank:   {use: voyage-rerank-3, depth: 50}
  extract:  {use: claude-haiku-5-5, gate: rules, batch: true}
  plan:     {use: claude-sonnet-5-6, max_tool_calls: 6, max_result_tokens: 3600}
  answer:   {use: caller}            # the customer's agent answers and pays
limits:
  monthly_usd: 1000
  on_limit: one_shot_search          # degrade, never stop silently
data_policy:
  may_leave_network: [parse, embed, rerank, extract, plan]
evidence:
  prices_as_of: 2026-12-26
  quality_run: null                  # no run id means no quality claim
```

Swapping any component clears `quality_run`, because the old result no longer describes the system. `data_policy` belongs in the file because privacy is the main reason to go local.

### Sample estimate

The cost figures come from `python cost_model.py estimate`. Here the product runs the loop and writes the answer. The "related published results" line is a placeholder.

```text
ESTIMATE  profile: balanced   200 people, 2M messages, 50k documents
Prices read 2026-12-26

COST                          likely      80% range          basis
  Backfill, once              $196        $124 to $341       estimated
  Per question                $0.16       $0.11 to $0.24     estimated
  Per month                   $6,740      $3,243 to $15,418  estimated
    questions (42,000)        $6,600
    new data                  $11
    servers                   $129
  Not included: staff time, tax, failover

TIME
  Slack history               about 5.6 days, set by Slack's rate limit

QUALITY
  On your data                NOT MEASURED
  On our benchmark            NOT MEASURED for this exact profile
  Related published results   3, on other systems (open to read)

BIGGEST UNKNOWN
  Questions per person per day: assumed 10.
  At 2, the first year costs about $22,700 instead of $86,100.

NEXT STEP
  Measure on a sample: 200 threads, 100 documents, 150 questions
```

The ranges reflect uncertain inputs only: message and document length, parser share, tool calls, result size, reasoning tokens and question volume. Their spreads are my assumptions, and the ranges **do not cover** price changes or outright modelling mistakes.

### Rules for the display

1. **Give every number one of three badges:** *measured on your data*, *measured on our benchmark*, or *estimated*. Never blend them into one score.
2. **Show no quality number without a run ID**, dataset, question count, interval and date. Until then print "not measured".
3. **Replace estimates with measurements as they arrive.** After a sample sync, use the customer's real token counts. After a week, use real question volume.
4. **Compare profiles as differences:** "costs $6,125 less a month; quality difference not measured". After testing, use "2 points lower, interval -6 to +2, not a clear difference".
5. **Keep a dated price file.** Warn when it is more than 30 days old.
6. **Report misses.** Show last month's estimate beside the actual bill.
7. **Split quality by question type,** including stale answers and correct refusals. One average would hide the failures that matter.

## 7. Gaps and next steps

- **Local quality on workplace search is unknown.** This blocks the central promise. Run Muse Glimmer 1.5, T-Search, Haiku 5.5 and Sonnet 5.6 through the same tools on [EnterpriseRAG-Bench](https://arxiv.org/abs/2605.05253) (MIT), then on real data.
- **Decision extraction needs its own test.** Label 200 threads and score all four models.
- **Local speed at 26,000 tokens of context is not published.** Measure it before quoting GPU counts.
- **Question volume is a guess.** A two-week pilot would replace the most influential number in the model.
- **Unconfirmed prices:** Cohere's rates come from resellers. NVIDIA's RTX PRO 6000 card has been reported from [about $10,000](https://wccftech.com/nvidias-fastest-pro-gpu-is-silently-breaching-the-10000-us-price-barrier-due-to-ai-demand/) to [$16,000](https://www.tweaktown.com/news/113098/nvidias-rtx-pro-6000-blackwell-gpu-price-almost-doubles-reaching-16-000/index.html) (search results only), so I used Hetzner's rental price instead. The RTX 5090 price comes from a tracking site.
- **Not modelled:** failover, networking, observability, support, volume discounts, free tiers, embedding of the question itself, and regional surcharges such as Anthropic's 1.1x for US-only processing.
