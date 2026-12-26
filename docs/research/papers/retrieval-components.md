# Retrieval components: best-proven choice and settings per stage

Research date 2026-12-26. Claims with table references are in `retrieval-components.jsonl`. Grades follow the brief. Scores are the papers' own unless marked as my estimate. "Points" means the metric times 100.

**How much was read.** Two studies were read in full: [2606.28367](https://arxiv.org/abs/2606.28367) and [2603.23533](https://arxiv.org/abs/2603.23533). For the others I read the abstract, main result tables and the relevant sections, and the JSONL marks them `partial`. No model was run.

## Conclusions

1. **A good reranker is the most reliable single addition (A).** It adds about 5 points on a strong sparse retriever and 12 points of Recall@5 over a finance hybrid. The gain shrinks as the first stage improves: 15.9 points on a weak first stage and 3.4 on a strong one with the same 120B reranker.
2. **A weak reranker damages a strong retriever (A).** `bge-reranker-v2-m3` cut a strong embedder from 61.2 to 50.5. Never add a reranker without checking it against no reranker on our own queries.
3. **Upgrade the embedder before paying an LLM per chunk (B).** Moving from nomic to Qwen3-Embedding-0.6B added 5.8 points on Qasper. LLM enrichment on top of Qwen3 added 1.5.
4. **Do not default to equal-weight RRF once the embedder is strong (A).** BM25 plus Qwen3-0.6B by RRF scored 8.4 points below Qwen3 alone on Qasper. On finance tables, where BM25 beat dense, RRF helped. The weight must be tuned on our data.
5. **Simple structural chunks match or beat costly chunking (A).** Late chunking was worse than plain chunking in two studies and mixed in a third.
6. **Reasoning rerankers do not earn their cost (X).** Two groups found the same models rank better, or about the same, without reasoning.
7. **Automatic query expansion helps weak retrievers and hurts strong ones (A).** Let the calling agent issue a second search instead.
8. **No paper here tests Slack, Linear, GitHub and docs together.** The nearest, CustomIR, covers 1,678 Slack messages with synthetic queries. Our own evaluation set decides between the B-graded options.

## Best choice per stage

| Stage | Choice | Typical gain when the rest is strong | Grade |
|---|---|---|---|
| BM25 variant | Lucene BM25, k1=0.9, b=0.4 | About 0 to 1 point | A for variant, B for k1/b |
| Tokenisation, prose | Lowercase, English stopwords, Snowball stemmer | About 1 point | B |
| Tokenisation, code | Whole identifier plus its sub-tokens | .309 to .563 nDCG@10 for BM25 alone; combined effect unmeasured | B |
| Fields | Title and body at equal weight, or one flat field | .429 against .424 | B |
| Learned sparse | Optional replacement for BM25 | Large over BM25, small once dense and a reranker exist | A against BM25 |
| Dense | Qwen3-Embedding-0.6B locally, larger if hardware allows | About 6 points over an older small embedder | B |
| Late interaction | Optional reranker over BM25 candidates | About 0 to 1 point over the best dense on English | B |
| Chunking | Header or paragraph chunks | 3 to 8 points over small fixed windows; mixed over 256-token windows | A |
| Metadata prefix | Title and heading path, no LLM | 0 to 2 points | B |
| LLM context per chunk | Skip at first | 5.5 points on untuned hybrid, about 0.4 with a reranker | B |
| Fusion | Tuned, normalised weighted sum | 1 to 3 points over RRF; can be negative | B |
| Reranking | Non-reasoning cross-encoder, top 50 | 3 to 12 points | A |
| Query expansion | Off by default | Negative to about 0 on strong stacks; one study shows a gain | A |
| Synthetic fine-tuning | Last | About 2 points of Recall@10 | C on chat data, B for GPL |

## Recipes to adopt

### 1. BM25
- Use Lucene through [Anserini](https://github.com/castorini/anserini) or [Pyserini](https://github.com/castorini/pyserini) (Apache-2.0), or [bm25s](https://github.com/xhluca/bm25s) (MIT) in pure Python.
- Start with k1=0.9, b=0.4. Also try 1.2/0.75, because per-dataset effects differ.
- Prose fields: lowercase, English stopwords, Snowball stemming.
- Code and identifier fields: for `getUserById`, index `getuserbyid`, `get`, `user`, `by`, `id`. Do not stem. Sub-tokens alone scored .469 against .563 for both.
- Do not use WordPiece tokens for BM25. They lowered BEIR from .424 to .404.
- Keep ticket IDs, PR numbers and error strings as whole tokens. This is my extension of the identifier result and was not tested.

### 2. Chunks and prefix
- Split on headers, never inside a code block, table or list. Maximum 1,500 characters, minimum 100. Code: [MDKeyChunker](https://github.com/bhavik-mangla/MDKeyChunker) (MIT).
- Prepend title and heading path, up to three levels. For chat, use channel, thread root and date as the equivalent. The chat form is untested.
- Search all chunks flat. Routing to a section first lost 1.5 to 3.3 points.

### 3. Dense embedder
- Model: `Qwen/Qwen3-Embedding-0.6B`, or `OpenVINO/Qwen3-Embedding-0.6B-int8-ov` on Intel.
- Query text: `Instruct: {one-sentence task}\nQuery:{query}`. Documents get no instruction. The vendor reports a 1 to 5% loss without it.
- Last-token pooling, left padding, L2 normalisation, maximum length 8,192.
- Store int8 vectors and rescore the top 100 with floats. The average loss was 0.09 points against 1.95 without rescoring.

### 4. Fusion
- Retrieve up to 1,000 from each side and min-max normalise each list. For BM25 the theoretical minimum is 0; for cosine it is -1.
- Score = `w * dense + (1 - w) * bm25`. Start at w=0.8 and sweep 0 to 1 on labelled queries. Include w=1, which is dense only.
- With no labels, use RRF k=60 only when the two retrievers perform similarly.

### 5. Reranker
- Model: `Qwen/Qwen3-Reranker-0.6B`, no thinking, top 50, documents truncated at 2,048 tokens. Sweep depths 20, 50 and 100.
- System text: `Judge whether the Document meets the requirements based on the Query and the Instruct provided. Note that the answer can only be "yes" or "no".`
- User text: `<Instruct>: {task}\n<Query>: {query}\n<Document>: {doc}`
- Assistant prefix: `<think>\n\n</think>\n\n`. The score is the softmax of the `yes` logit against `no` at the last position.
- Include the title in the document. Removing it cost a cross-encoder about 5 points on TREC-COVID.

### 6. Query side
- Send the query unchanged, and let the agent search again. On HotpotQA, two rounds gave 95% of the gain of five.
- Test HyDE as an option. It added .102 nDCG@10 on a mixed code, Markdown and PDF set, but the pipeline had no BM25. On finance questions it lost 4.3 points of Recall@5.

### 7. Domain fine-tuning
- Only after the stack is stable and real queries exist for testing.
- CustomIR Slack settings: InfoNCE, temperature 0.07, learning rate 1e-6, batch 16, 8 hard negatives, length 1,024. It used an LLM to verify BM25 negatives, because 19.7% of them were actually relevant.
- Match the synthetic queries to real query types. Query diversity correlated with GPL's gain.

## Where gains disappear in combination

| Combination | Result |
|---|---|
| Better sparse retriever, then a reranker | SPLADE variants 5.2 points apart ended 0.4 apart at depth 200 |
| Enrichment, then a reranker | +5.5 points became +0.4 (Qasper) |
| Enrichment, then a stronger embedder | +5.5 became +1.5 |
| BM25 fusion, then a stronger embedder | Turned negative on Qasper, FreshStack and BRIGHT |
| Hybrid, reranker and Qwen3-0.6B | Hybrid plus reranker 54.5 against Qwen3 alone 53.6; Qwen3 plus reranker was not tested |
| Multi-query after a reranker | No significant gain, 0.89 s extra |
| RAPTOR, graph expansion, corrective RAG with a reranker | Within 0.6 points on nDCG@10 |

Gains in the tables must not be added together. No study tested the full pipelines below.

## Model facts checked on Hugging Face

| Model | Licence | Parameters | Max length | ONNX or OpenVINO |
|---|---|---|---|---|
| Qwen3-Embedding-0.6B | Apache-2.0 | 596M | 32,768 | OpenVINO int8 616 MB, int4 378 MB; community ONNX |
| Qwen3-Embedding-4B / 8B | Apache-2.0 | 4.0B / 7.6B | 40,960 | None in the repo |
| Qwen3-Reranker-0.6B | Apache-2.0 | 596M | 40,960 | OpenVINO int8 597 MB |
| Qwen3-Reranker-4B / 8B | Apache-2.0 | 4.0B / 8.2B | 40,960 | None in the repo |
| harrier-oss-v1-0.6b | MIT | 596M | 32,768 | None in the repo |
| voyage-4-nano | Apache-2.0 | 346M | 40,960 (docs say 32,000) | None in the repo |
| Nemotron-3-Embed-1B-BF16 | OpenMDW-1.1 | 1.14B | 32,768 per paper | None in the repo |
| Nemotron-3.5-Rerank-1B-BF16 | OpenMDW-1.1 | 1.55B | 32,768 per paper | None in the repo |
| bge-m3 | MIT | not listed | 8,194 | ONNX 2.3 GB |
| bge-reranker-v2-m3 | Apache-2.0 | 568M | 8,194 | OpenVINO int8 570 MB |
| embeddinggemma-300m | Gemma terms, gated | 303M | not readable | None in the repo |
| granite-embedding-97m / 311m-multilingual-r2 | Apache-2.0 | 97M / 312M | 32,768 | ONNX and OpenVINO int8, 98 / 313 MB |
| ettin-reranker-150m / 400m | Apache-2.0 | 149M / 395M | 7,999 | ONNX and OpenVINO int8, 150 / 397 MB |
| gte-reranker-modernbert-base | Apache-2.0 | 150M | 8,192 | ONNX int8 151 MB |
| ms-marco-MiniLM-L6-v2 | Apache-2.0 | 23M | 512 | ONNX and OpenVINO int8, 23 MB |
| GTE-ModernColBERT-v1, LateOn, LateOn-Code | Apache-2.0 | 149M | 8,192 | ONNX int8, about 150 MB |
| opensearch-neural-sparse doc-v3-gte | Apache-2.0 | 137M | 8,192 | None in the repo |
| **Non-commercial:** SPLADE-v3 family, Naver DeBERTa reranker | CC BY-NC-SA 4.0 | | | Avoid |
| **Non-commercial:** jina-reranker-v3, jina-embeddings-v3 and v5-small | CC BY-NC 4.0 | | | Avoid |

Most licences come from the model card's licence field, because few repos ship a licence file. I read the Nemotron-3-Embed licence text itself (start only).

**Intel speed.** I found no published Arc, NPU or laptop CPU throughput for Qwen3 embeddings or any reranker. The only match is a [self-published card](https://huggingface.co/seminse/multilingual-e5-small-openvino-npu-static) for E5-small at 512 tokens on a Core Ultra 9: Arc 19.4 ms, NPU 29.1 ms, CPU 49.0 ms per text. The card says the NPU needs fixed input shapes. Qwen3-0.6B has about five times the parameters, so 50 reranked chunks may take several seconds or far more. That is my estimate; the benchmarking agent should settle it.

OpenVINO GenAI [lists](https://openvinotoolkit.github.io/openvino.genai/docs/supported-models/) Qwen3, BERT, XLM-RoBERTa and ModernBERT rerankers. Its text-embedding list does not include ModernBERT, so Granite R2 needs another loading route.

## Best-proven pipeline, open weights

1. Header chunks up to 1,500 characters, with title and heading path.
2. BM25 with separate prose and identifier analysis.
3. `Qwen3-Embedding-0.6B` int8 through OpenVINO, with query instruction. Use 4B where a GPU exists.
4. Weighted fusion, with w tuned and dense-only allowed.
5. `Qwen3-Reranker-0.6B` int8 on the top 50, returning 10.
6. The agent may search again.

If reranking is too slow, test `ettin-reranker-150m-v1` int8. Its larger 400M sibling led on short English text (70.2) but fell below the best dense model across all tasks (60.8), so check it on long threads and code.

Challengers: `harrier-oss-v1-0.6b` ranked first among 24 models on MMTEB and beat Qwen3-0.6B in HAKARI. Nemotron 1B leads Qwen3-8B on RTEB private tasks, but in NVIDIA's own paper.

## Best-proven pipeline, hosted models

1. Same chunks, prefix and BM25.
2. `voyage-4-large`, 1,024 dimensions, `input_type` set to query or document, $0.12 per million tokens. It scored 84.85 on RTEB private tasks against 78.38 for Qwen3-8B, quoted by a competitor from a public leaderboard (C).
3. Weighted fusion as above.
4. Cohere `rerank-v4.0-pro`, 50 to 10. It is the only hosted reranker here with an independent full-text result: Recall@5 .695 to .816.
5. The agent may search again.

Cohere v5.0 and Voyage rerank-3 ($0.05 per million tokens) are newer, but I found no independent study of either. Voyage documents `voyage-4-nano` as sharing an embedding space with the hosted 4 series, which could allow local queries against a hosted index. That is a vendor claim and untested here.

## Order in which to add stages

1. Evaluation set: at least 40 to 50 labelled real queries, more if possible.
2. BM25 with correct tokenisation, structural chunks and free prefixes.
3. Strong embedder, tested alone.
4. Reranker, tested against no reranker at depths 20, 50 and 100.
5. Tuned fusion, kept only if it beats dense alone after reranking.
6. Second search by the agent.
7. LLM enrichment, only for sources that still fail.
8. Learned sparse or ColBERT as replacements, not additions.
9. Synthetic fine-tuning.

Steps 3 and 4 could swap. The embedder comes first because it costs less per query, and its upgrade alone nearly matched the reranked weaker hybrid.

## Evidence notes

- **Agents narrow retriever gaps.** With a trained search agent, BM25 scored 51.1 Recall@10, Qwen3-0.6B 49.4 and Qwen3-8B 56.0. Adding LLM reranking gave 62.9 ([T-Search](https://arxiv.org/abs/2610.06782), Table 2).
- **TREC RAG 2025** (22 narratives, nDCG@30): BM25 .347, SPLADE-v3 .596, SPLADE plus dense .601, the organisers' Qwen3 reranker run .646.
- **Rerank depth is unsettled.** Naver saw a plateau after 50. Databricks found the deepest setting best in 14.8% of enterprise experiments and worse than no reranking in 44.4%. The finance study kept improving to 100, but its depth-20 score is implausibly low.
- **GPL** added 4.6 points on BEIR and 6.1 on LoTTE, starting from an old retriever with a 41.8 BEIR average. Do not expect this on Qwen3.

## What failed

- **Late chunking:** -11.4 points on Qasper, -8.7 Recall@100 on CoRE at 1M documents with Qwen, and -5% to -63% within documents. It gained up to 7.2% on fixed chunks in one study.
- **Semantic, summary-only and proposition chunking:** usually below plain windows or paragraphs.
- **Reasoning rerankers:** up to 9 points worse pointwise.
- **XTR and ConstBERT:** published quality not reproduced.
- **Document expansion with a strong reranker:** down as much as 23.6 points on TREC DL 2019.
- **InPars-style reranker training:** SciFact came close to the published score (.752 to .782 against .774 to .790), but some domains fell below BM25.

## Weak points in the sources

- HAKARI guarantees a relevant document among reranker candidates, so its reranker scores are optimistic. Its author warns against reading gaps under 1 point.
- Qasper retrieval in 2603.23533 stays within one paper, so document prefixes have less to do there.
- The ESG embedding benchmark (nDCG .95 to .98 for every English entry) and SciRet (15 queries, labels from its own hybrid) were too weak to use.
- CustomIR's gains have no significance test in the parts I read, and I found no code link.
- Bigdeli's BGE-base BEIR average does not match its own per-dataset scores, so I left that gain out.

## Code links checked

Repo pages loaded and licence files opened: Anserini, Pyserini, RankLLM, GPL, BEIR, QueryGym, sscc-rag-paper, Direct-Rank, llm-reranking-generalization-study and OpenVINO GenAI (all Apache-2.0); bm25s, PyLate, ColBERT, plaidrepro, chunking-eval, hakari-bench, MDKeyChunker, rarecode and LM-expansions (all MIT). `multi-vector-reproducibility`, SciRet and Rankify load but show no licence file at the usual names. The finance study's Zenodo record resolves; I did not check its licence. No code was run.
