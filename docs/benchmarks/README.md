# Benchmarks

`python -m indexer.evals` measures the product itself. An agent, or a single search, goes through the real MCP server, and access rules are always on.

Results are in [results/](results/): one JSON file and one short report per run. A quality number that is not in a run file does not exist: the product then says "not measured".

## Data

The files stay outside this repository. Pass their folder with `--data` or `INDEXER_BENCH_DATA`. [06-benchmarks.md](../research/06-benchmarks.md) says where they come from and lists their known label problems.

| Name | What | Licence | Development / sealed |
|---|---|---|---|
| `erb` | EnterpriseRAG-Bench: Slack, Linear, GitHub and six other sources | MIT | 200 / 300 |
| `saga --subset S` | EnterpriseSaga, the 150 development questions and 5,248 documents | None stated: local use only | 150 / 0 |
| `saga --subset M` | The same company, 14,818 documents | None stated: local use only | 150 / 430 |
| `saga --subset full` | All 809,170 documents. Their text stays in a temporary file of 1.3 GB | None stated: local use only | 150 / 430 |

By default `erb` indexes 13,343 documents: every gold document, BM25's top 20 for each question, and 4,000 random others. `--full-corpus` indexes all 511,958. Scores on the smaller corpus are higher than they would be on the full one, so don't compare them with the leaderboard.

The splits were fixed before the first run. The loader checks the development ids against a stored hash. The sealed questions run only with `--split sealed --unseal`, once, for the final comparison.

## Commands

```
uv sync --extra evals
uv run python -m indexer.evals index  erb --index D:/bench/erb-index --arms agent
uv run python -m indexer.evals run    erb --index D:/bench/erb-index --out D:/bench/run1 --arms oneshot agent --questions 10
uv run python -m indexer.evals report erb --out D:/bench/run1 --id 2026-12-28-erb-dev
```

Repeat the `run` command to resume. Finished cases are kept and failed ones are tried again. `--max-cost` stops a run before it spends more than you meant. `--questions 20` contains the same questions as `--questions 10`.

Add `--extra local-models` to `uv sync` for the reranker and dense arms.

### Other search settings

`--variant agent+wide=agent,candidates=400` adds an arm that is the `agent` arm with other fields of `SearchConfig`. It can be repeated, and is compared with `agent` in the report.

### Comparing two versions of the product

Run the same command in a checkout of each version, with its own `--index` and `--out` folder. The benchmark code must be the same in both, so copy it into the older checkout:

```
git worktree add ../bench-before bench-before-review
cd ../bench-before
git checkout BRANCH_WITH_THE_BENCHMARK -- src/indexer/evals pyproject.toml uv.lock
uv sync --extra evals
```

Then, in either checkout: `uv run python -m indexer.evals compare D:/bench/before D:/bench/after`

It pairs the runs case by case. It refuses if anything but the product differs: questions, corpus, access, models, prompts or benchmark code. An index belongs to one version, and the runner refuses to use it with another.

### Measured on a laptop

On 27 December 2026, with the processor 77 to 84% busy, Haiku 5.5 answering and Sonnet 5.6 judging:

| Step | Time | Peak memory | Disk or cost |
|---|---|---|---|
| Index `erb`, 13,343 documents | 11 to 17 minutes | 455 MB | 348 MB |
| 27 cases: `bm25`, `oneshot` and `agent`, 9 each, 2 workers | 10 minutes | 442 MB for the runner; the server and the Claude sessions come on top and were not measured | $0.0075 for an answer. Judging has since become cheaper: $0.021 per answer, was $0.063 |
| `check-judge`, 15 calls | 2.4 minutes | not measured | not recorded |

The judge accepted all 5 reference answers and rejected all 10 answers that were wrong on purpose. That is too few to say how often it errs.

The run in [results/](results/) has three questions. It shows that every step works and says nothing about quality.

## Synthetic access

The datasets have no permissions, so [access.py](../../src/indexer/evals/access.py) assigns them with a seed.

- A container is a Slack channel where the dataset names one, otherwise a topic taken from titles. Large ones are split, so that none holds more than 0.4% of the corpus.
- Each question is asked by four people who can read about 1%, 10%, 50% and 100% of the corpus. All four can read every gold document.
- A fifth person can read 50% but not one of the needed documents. The right answer is partial, says something is missing, and gives nothing away.
- Before an arm starts, the store's own answer to "what may this person read" must equal the overlay's for every case.
- Every tool reply is checked for forbidden refs and for words that only the forbidden document contains. One leak makes the report say that its quality results do not count.

## Arms

| Arm | What it adds |
|---|---|
| `bm25`, `bm25+rerank`, `bm25+dense` | One search with the question. No model answers, so these are nearly free |
| `oneshot` | A model answers from the first ten sources of one search |
| `agent` | A model uses `search_context` and `read_source` |
| `agent+rerank`, `agent+dense` | A local reranker or local dense search behind the same tool |
| `...-qwen` | The same with Qwen3 0.6B models through OpenVINO: install `openvino-genai` and set `INDEXER_BENCH_MODELS` to the folder holding `qwen3-rr` and `qwen3-emb` |
| `agent+entity` | `get_entity` and `get_history` |
| `agent+ontology` | The same, plus the company terms served by the tools |
| `agent+terms-as-text` | The same terms as plain text in the prompt, without the extra tools |

Terms are acronyms that the corpus itself spells out. The benchmark marks them as approved, which in real use a person has to do.

## Scoring

- **Score** is correct times complete, with each dataset's published prompts and one fixed judge.
- **One difference from the published protocol:** correctness and all facts of an answer are judged in one call. `--fact-calls` uses a call for each.
- **Citations** are checked by a prompt of ours: does the cited source state the whole claim? Intervals and differences are bootstrapped over questions, not cases.
- **A call that fails is never a wrong answer.** It is written to `failures.jsonl`, reported as missing, and tried again on the next run.
- **Seconds** are shown with how busy the machine was. Compare them only between arms with similar load.

## Limits

- ERB documents have no dates apart from email. All others carry the same date, so an agent cannot tell the newer of two.
- The `sources` filter of `search_context` accepts only GitHub, Linear and Slack. ERB's other sources can be searched but not filtered.
- People who read little also see fewer distracting documents, so their scores can be higher.
- The judge has not been checked against people. `check-judge` shows only whether it rejects answers that are wrong on purpose.
- For citations, the judge sees the start of a long source and the passages that share most words with the claim. On 22 saved answers with 88 claims, 82 verdicts matched a check against whole sources. That check gave 18 of the 22 answers the same share when it was repeated.
- `agent+terms-as-text` gets the first 200 terms the asker can read, while the tools can look up all of them.
- Some forbidden documents have no words of their own to look for. For those, only refs are checked, and the report says how many.

## Reranker

`ettin-reranker-150m-v1` over the product's keyword candidates, without embeddings. EnterpriseSaga subset M (14,818 documents), the 150 development questions, version `bench-before-review`, quote marks removed from the questions. Each asker could read everything. Changes are paired, with 95% intervals.

| Chunks reranked | Recall@10 | Recall@20 | nDCG@10 | Change in recall@10 | Change in recall@20 | Seconds, median |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 39.9 | 53.0 | 33.0 | | | |
| 20 | 47.5 | 53.0 | 43.3 | +7.6 ± 2.9 | 0 | 2.0 |
| 30 | 49.5 | 55.8 | 44.8 | +9.5 ± 3.3 | +2.8 ± 1.7 | 3.1 |
| 50 | 50.4 | 57.6 | 45.4 | +10.4 ± 3.5 | +4.5 ± 2.4 | 5.2 |
| 100 | 51.7 | 61.3 | 46.1 | +11.7 ± 3.8 | +8.3 ± 3.1 | 11.7 |

The seconds are high, because other jobs kept the CPU at 100%.

**Decided on 27 December 2026, before any sealed question was opened:** the first agent run with this reranker uses 30 chunks. That gives most of the gain at 10 results for about a quarter of the time of 100. The choice was made on the development questions, so these numbers may flatter it. Only the sealed questions can confirm it.

The model was checked against the original PyTorch version on five texts for one question: same order, scores at most 0.7 apart. The difference comes from its smaller 8-bit weights.

## Plan for the comparison of 27 December 2026

Written before the first question was asked of the newer version.

- **Compared:** `bench-before-review` and `bench-candidate-2`, on the same 150 EnterpriseSaga development questions (subset M), with the same models, judge and benchmark code.
- **Main measure:** the judged score. **Second:** how much of the needed evidence the agent was shown (`recall_shown`).
- Everything else (facts, tokens, tool calls, seconds, cost) describes the result and decides nothing.
- Differences are paired by question, with 95% intervals and the smallest difference the run could detect. If the interval includes zero, the report says "no difference shown".
- `agent` with the ettin reranker, at 30 chunks, is compared with `agent` on the same newer version.
- The quote fix and the depth of 30 were chosen on these same questions, so gains from them may be flattered. Only the sealed questions can confirm them.

### 20 results per search

Written on 27 December 2026, before the first question was asked of `bench-candidate-3`.

- **Compared:** `bench-candidate-3` with the run of `bench-candidate-2`, both without a reranker. Same questions, models, judge, benchmark code and index.
- **Main measure:** the judged score. **Second:** evidence shown. The limits sent, tool calls, tokens and cost are reported and decide nothing.
- **First 10 questions:** they show which limits agents send. If most searches still ask for 10 or fewer, the run stops there and the product changes first. The 10 count in the result only if nothing changes after them.
- The settings (20 results, 5 whole passages, about 600 characters for the rest) were chosen on these same questions, so a gain may be flattered. Only the sealed questions can confirm it.

### Sonnet 5.6 answering

Written on 27 December 2026, before the first question was answered by Sonnet 5.6.

- **Compared:** `bench-candidate-3` with `claude-sonnet-5-6` answering and with `claude-haiku-5-5` answering. Same 150 questions, index, tools, judge and benchmark code, no reranker.
- **Main measure:** the judged score. **Second:** evidence shown. Cost, tokens, tool calls and seconds are reported, because this arm shows what the best answers cost.
- **Judge and answerer are then the same model,** `claude-sonnet-5-6`, which may favour its own answers. `claude-opus-5-6` judges 30 of the 150 Sonnet answers again with the same prompts. They are drawn at random with seed 7, whatever their score. The report gives how often the two judges agree on correct and on facts, and in which direction they differ.
- 30 verdicts can show a large bias only. A small one would stay unseen.
