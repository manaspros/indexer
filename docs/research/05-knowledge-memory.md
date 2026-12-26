# Track 5: should we build a derived knowledge layer?

> Corrected 2026-12-26 after an independent source check. Remaining caveats: [papers/claim-audit.md](papers/claim-audit.md).

Research date: 2026-12-26.

**Evidence labels**

- **[I]** Independent: the authors do not sell or author the system being credited.
- **[A]** Authors evaluating their own method.
- **[V]** Vendor claim.
- **[U]** Unverified, or seen only in a secondary source or search excerpt.
- **[E]** My estimate or inference.

Most 2026 papers cited here are arXiv preprints on synthetic data. I read the relevant tables and passages, not every paper in full.

## 1. Conclusions

1. **Build a small derived layer, mostly without an LLM.** Ticket assignees, status history, PR links, thread structure and timestamps already arrive as typed, dated events. Store them as an event log and derive current state from it.
2. **Do not replace raw text with extracted facts.** This is the best-supported finding here. Holding the rest of the pipeline constant, raw chunks beat extracted artifacts by 15.9 points on LoCoMo and 22.0 on LongMemEval-S. Storing both was no better than raw text alone (42.5 against 43.9, LoCoMo) ([2601.00821](https://arxiv.org/abs/2601.00821)) [A].
3. **Do not adopt Graphiti, Mem0, Cognee or similar as the core.** On the test closest to our use case, plain RAG scored 66.1 on supersession, against 40.8 for Mem0 and 31.4 for Zep ([Mem++, Table 1](https://arxiv.org/abs/2610.02002)). That is only 15 supersession questions about one synthetic company, from the authors of a competing system. Treat it as a hint.
4. **Showing dates to the model is the cheap fix to try first.** For explicit value changes, putting the date beside each retrieved statement raised one reader from 0.558 to 0.959 with no write-time work ([StaleBench](https://arxiv.org/abs/2611.19752)). This works only when the old and new versions are both retrieved; otherwise an explicit `superseded_by` is needed.
5. **One LLM-derived object is worth testing: a decision index.** Each entry points to its source messages and links to the decision it replaces. I found no published precision or recall for this on Slack, so it must earn its place in the experiment in section 8.
6. **LLM price is not the main constraint; accuracy is.** The recommended extraction costs about 155M tokens for our corpus, roughly $10 to $210 in batch mode. A Graphiti-style pipeline needs around 19B tokens.

## 2. The systems

Licences, star counts and push dates come from the GitHub API on 2026-12-26. Stars measure attention, not production maturity.

| System | Licence | Stars, last push | Data model | Time handling |
|---|---|---|---|---|
| [Graphiti](https://github.com/getzep/graphiti) (Zep) | Apache-2.0 | 33.9k, Dec 2026 | Episodes, entities, fact edges | True bitemporal: `valid_at`, `invalid_at`, `created_at`, `expired_at` ([source](https://github.com/getzep/graphiti/blob/main/graphiti_core/edges.py)) |
| [Mem0](https://github.com/mem0ai/mem0) | Apache-2.0 | 71.0k, Dec 2026 | Extracted memories plus entity links | Since April 2026, add-only; nothing is overwritten. Time is handled in ranking |
| [Hindsight](https://github.com/hindsightai/hindsight) | MIT | 76.6k, Dec 2026 | World facts, experiences, observations, mental models; Postgres | Temporal links and consolidated observations with quoted evidence |
| [Cognee](https://github.com/topoteretes/cognee) | Apache-2.0 | 34.2k, Dec 2026 | Chunks plus entity graph; can extract locally with GLiNER | Bitemporal support not established [U] |
| [Supermemory](https://github.com/supermemoryai/supermemory) | Repo MIT, **server closed** | 32.3k, Dec 2026 | Extracted memories, profiles, RAG | Updates, contradictions, expiry [V] |
| [Letta](https://github.com/letta-ai/letta) | Apache-2.0 | 25.8k, Oct 2026 | Agent-managed memory | No fact-validity model found. The V1 server is retired; work moved to [letta-code](https://github.com/letta-ai/letta-code) |
| [LangMem](https://github.com/langchain-ai/langmem) | MIT | 1.8k, Dec 2026 | Memories in a LangGraph store | Updates in place |

Points that matter for an open-source project:

- **Supermemory is not self-hostable open source.** Its docs say the server binary comes from a non-public codebase, with a free limit of 10,000 documents and no connectors ([docs](https://supermemory.ai/docs/self-hosting/overview)).
- **Mem0's headline scores are for its managed platform.** The README says the platform includes optimisations missing from the open-source SDK ([README](https://github.com/mem0ai/mem0)).
- **Graphiti's default search can ignore its own validity data.** Its write path caught 157 of 179 supersessions, yet default search ranked the current fact first only 34.7% of the time. Respecting the flags raised that to 83.3% ([StaleBench, Table 5](https://arxiv.org/abs/2611.19752)) [I].
- **Honcho is AGPL-3.0** ([repo](https://github.com/plastic-labs/honcho)), which matters if we embed code.

### Measured write cost

| Source | Workload | Result |
|---|---|---|
| [GroupMemBench](https://arxiv.org/abs/2605.14498) [I] | 30,000 messages per domain, gpt-4o-mini prices | Hindsight $32.10, Mem0 $18.41, GraphRAG $12.51, BM25 about $0 |
| [DMAS study](https://arxiv.org/abs/2601.07978) [I] | 10 LoCoMo conversations | Graphiti $5.49 and 9.69 h; Mem0 $4.82 and 4.44 h; RAG $0.01 and 0.93 h |
| [MemDelta](https://arxiv.org/abs/2606.29914) [I] | One 50-session history | Mem0 1,000+ calls, 120 min, $0.50+; RAG 0 calls, 60 s, $0.01 |

Scaled linearly to 1M messages, GroupMemBench implies about $614 for Mem0 and $1,070 for Hindsight [E].

## 3. Benchmark claims and disputes

### Vendor claims

| Claim | Problem |
|---|---|
| Mem0: 92.5 LoCoMo, 94.4 LongMemEval ([README](https://github.com/mem0ai/mem0)) | Managed platform. On Mem0's own [BEAM 1M results](https://github.com/mem0ai/memory-benchmarks), contradiction resolution averages only 0.357 |
| Zep: 84% LoCoMo, later 75.14% | See the dispute below |
| Hindsight: 91.4% LongMemEval, 89.61% LoCoMo ([paper](https://arxiv.org/abs/2512.12818)) | The README says Virginia Tech and The Washington Post reproduced its results, but both are co-author affiliations on the paper |
| Supermemory: "#1" on three benchmarks ([README](https://github.com/supermemoryai/supermemory)) | It also published a ~99% result in March 2026, later described as a parody ([critic's account](https://buttondown.com/nicoloboschi/archive/thats-not-how-you-do-business/), by a Hindsight builder) [U] |

### The Zep and Mem0 dispute

- Mem0's CTO showed that Zep had counted correct answers from an excluded category in the numerator only. Mem0's re-run gave Zep 58.44% ([issue](https://github.com/getzep/zep-papers/issues/5)).
- Zep admitted the error and published 75.14%. It said Mem0 had misconfigured Zep, and that Mem0's own data showed full context (about 73%) beating Mem0's best result (about 68%) ([Zep](https://www.getzep.com/blog/lies-damn-lies-statistics-is-mem0-really-sota-in-agent-memory/)).
- An independent testbed later agreed with neither vendor: Mem0 81.1%, Graphiti 56.0% ([DMAS](https://arxiv.org/abs/2601.07978)).

### LoCoMo is a weak instrument

One audit found errors in 6.4% of the answer key. The LLM judge accepted 62.8% of vague, deliberately wrong answers ([Penfield Labs](https://penfieldlabs.substack.com/p/we-audited-locomo-64-of-the-answer)); its authors are unnamed. LoCoMo also barely tests changing facts, and its data is [CC BY-NC](https://github.com/snap-research/locomo/blob/main/LICENSE.txt).

### How plain baselines compare

| Test | Result |
|---|---|
| [DMAS](https://arxiv.org/abs/2601.07978), LoCoMo [I] | Mem0 81.1, **RAG 78.3**, full context 77.2, Graphiti 56.0, Cognee 55.3. RAG cost 8.4x less than Mem0 |
| [GroupMemBench](https://arxiv.org/abs/2605.14498), group chat [I] | Hindsight 46.0, **BM25 43.2**, HippoRAG 39.7, Mem0 25.7, GraphRAG 20.6. On knowledge updates BM25 scored 25.2, Hindsight 17.8, Mem0 4.7 |
| [MemDelta](https://arxiv.org/abs/2606.29914), LongMemEval [I] | RAG 73.9, Mem0 72.7 on 88 matched questions. With a weaker embedder RAG fell to 61.4, so the embedder decided the winner. Knowledge updates were not tested |
| [MemDerive](https://arxiv.org/abs/2610.25373), derived state [I] | **BM25 58.3**, ahead of all four memory systems tested |
| [Scientific memory](https://arxiv.org/abs/2607.16848) [A] | Graphiti's lead vanished once context size was equalised |
| Letta: files plus grep, LoCoMo [V] | 74.0%, above Mem0's then 68.5% ([post](https://www.letta.com/blog/benchmarking-ai-agent-memory)). The page returned 403, so I saw excerpts only [U] |

The closest public corpora to our data are both synthetic:

- **[EnterpriseRAG-Bench](https://arxiv.org/abs/2605.05253)** has about 512k documents, including Slack, Linear and GitHub, and is MIT licensed. BM25 scored 68.8% correctness, a shell agent 60.6% and vector search 51.4%. BM25 already reached 90% on conflicting-information questions, though there were only 20.
- **[EnterpriseSaga](https://arxiv.org/abs/2612.25235)** has 809k files. Hybrid search scored 25.5, hybrid plus reranker 37.3 and a shell agent 45.9. **Given the right evidence, the reader scored 96.2.** The shell agent used 1.3M tokens per question, against 30k for the reranked pipeline.

The EnterpriseSaga gap suggests that finding the evidence is a bigger problem than reasoning over it. Retrieval work should come before a knowledge layer.

### Evidence in favour of a derived layer

- **Implicit conflicts are hard.** On [STALE](https://arxiv.org/abs/2605.06527), the best model scored 55.2% even with the full history in context. The authors' write-time prototype reached 68.0% [A], while Zep and Mem0 stayed below 10%.
- **Deterministic supersession works on clean facts.** [MemStrata](https://arxiv.org/abs/2606.26511) reports 0.95 to 1.00 accuracy against 0.20 to 0.47 for RAG [V]. Its extractor handled only 44% of messier natural-language cases.
- **Removing stale versions helps when dates are absent.** In StaleBench, two policies returned the same top result, but the one that also removed stale versions scored 29.5 and 65.6 points higher on two readers. With dates shown, the gap was about 1.5 points on one reader and zero on the other.
- **As-of questions benefit from time structure.** On OrgMemBench audit replay, Zep scored 76.8 against 40.9 for RAG. Mem++, which filters whole documents by date and uses no LLM at write time, scored 83.0 [A].

## 4. Extraction accuracy

| Task | Measured result |
|---|---|
| Memory extraction from chat ([HaluMem](https://arxiv.org/abs/2511.03506); authors include a MemOS vendor) | All but one system had recall below 60%. Accuracy was below 62% for all. Most missed over half of the updates |
| Design rationale in Jira issues ([DRMiner](https://arxiv.org/abs/2405.19623)) [A] | F1 65%, seven points above GPT-4 |
| Linking related decisions across meetings ([dataset](https://github.com/jineshagandhi/meeting-decision-tracking-data)) | Two human annotators reached a kappa of only 0.55. Only 2 of 57 pairs were true revisions |
| Decision extraction from Slack | **No published measurement found** |

**Errors compound.** HaluMem attributes update failures mainly to facts that were never extracted. As an illustration, if extraction and supersession linking were each 80% correct and independent, only 64% of chains would be right [E].

**Similarity cannot detect supersession.** In MemStrata's calibration set, contradictions looked slightly *more* similar to the original than duplicates did (0.812 against 0.800).

**An LLM is a poor default for matching facts.** In StaleBench, one LLM matcher scored 0.846, against 0.972 for exact name lookup. When names varied, a linker with an alias table scored 0.776 and the LLM 0.459. Matching needs an alias table, applied to both the stored text and the query.

### Identity across Slack, GitHub and Linear

Deterministic signals should cover most employees. I found no published match rate for this combination of tools, so measure it.

1. **Linear to GitHub:** Linear's `User` type has a nullable `gitHubUserId` as well as `email` ([schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql)).
2. **Slack to Linear:** match on work email. Slack needs the `users:read.email` scope ([docs](https://docs.slack.dev/reference/methods/users.info)).
3. **Git commits:** newer GitHub no-reply addresses contain the numeric account ID, which survives username changes ([docs](https://docs.github.com/en/account-and-profile/reference/email-addresses-reference)).
4. **SSO or HR directory**, where available, then a short manual mapping file.

Name-and-email rules alone reached F1 0.985 on one open-source project ([gambit](https://arxiv.org/abs/2103.05666)) [A]. At very large scale the main failure is wrongly merging people through bots and shared addresses ([Mockus 2026](https://arxiv.org/abs/2607.06920)). **Never auto-merge on display name alone, and exclude bots first.**

For work items, use ticket IDs, PR URLs, Slack permalinks, commit SHAs and document URLs. No LLM is needed.

## 5. LLM-compiled wikis and summaries

The pattern is [Karpathy's](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f): an LLM maintains linked pages over read-only sources. He claims it works at about 100 sources.

| Aspect | Evidence |
|---|---|
| Quality | On EnterpriseRAG-Bench subsets, no systematic recall advantage over raw documents ([2612.35420](https://arxiv.org/abs/2612.35420)) [I]. A small classroom study favoured the wiki for cross-topic questions and RAG for single-topic ones ([2612.02851](https://arxiv.org/abs/2612.02851)) |
| Query cost | Mixed: about half of raw retrieval in the first study, but 21x single-round RAG in [2605.18490](https://arxiv.org/abs/2605.18490) |
| Build cost | **200.9M billed input tokens and 17.1 hours for 600 documents**, growing as n^1.67 |
| Provenance | No citation-support advantage established ([2605.18490](https://arxiv.org/abs/2605.18490)) |
| Staleness | I found no measured staleness rate. Any page is stale until rebuilt [E] |

Do not compile the whole corpus. On-demand, cached briefs for a project or entity are reasonable later, if each sentence cites a source and the cache expires when any cited source changes.

GraphRAG-style summaries have a similar profile. They help some multi-hop and summarisation questions, but add construction cost and do not win consistently ([RAG vs GraphRAG](https://arxiv.org/abs/2502.11371), [GraphRAG-Bench](https://arxiv.org/abs/2506.05690)).

## 6. What is free and what needs an LLM

| Question | Deterministic source | LLM needed? |
|---|---|---|
| Who is assigned, and who was before? | Linear `IssueHistory` (`fromAssignee`, `toAssignee`, `createdAt`); GitHub `assigned` [events](https://docs.github.com/en/rest/using-the-rest-api/issue-event-types) | No |
| What is the status, and when did it change? | Linear `fromState`, `toState`; GitHub closed, merged, reopened | No |
| Who leads the project? | Linear `Project.lead` and project history | No |
| Who owns this code? | [CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners), plus reviewers and recent authors | No, but these can disagree |
| Which PR implements which ticket? | Linear attachments, GitHub connected and cross-referenced events, IDs in text | No |
| Which messages belong together? | Slack `thread_ts`, Linear comment parents and `resolvingComment` | No |
| Which document version is current? | Edit time, version history, explicit "superseded by" links | Usually no |
| What was decided in a thread, and why? | None | **Yes** |
| Does this decision replace an earlier one? | Only if someone linked them. Linear's relation types are blocks, duplicate, related and similar, with no "supersedes" | **Yes** |
| Who informally took this on in chat? | None | **Yes**, low confidence |

**"Owner" is several different facts.** Assignee, project lead, code owner and recent contributor should be returned separately with dates. Commit-based and line-based ownership identify largely different developers ([2408.12807](https://arxiv.org/abs/2408.12807)), so one merged "owner" field would hide real disagreement.

**Recorded state can also be wrong.** A ticket assignee may be out of date. Return "assigned in Linear since 3 March, last activity 40 days ago", not "X owns this".

## 7. Recommendation

### Derive at write time

**No LLM:**

- An append-only event log: source ID, actor, event type, old value, new value, `occurred_at`, `ingested_at`.
- Current-state views for assignee, status, lead and code owner, rebuildable from the log.
- An identity table and a link table, each row recording the rule that produced it.
- An alias table for projects, services and teams, seeded from Linear, GitHub and Slack channel names.
- Timestamp, author and source on every search chunk.

**LLM, behind a flag until the experiment passes:** decision records.

```text
decision(id, statement, topic_entity_ids, decided_by, decided_at,
         status: proposed | decided | superseded,
         supersedes_id, evidence_message_ids[], evidence_quote,
         extractor_version, confidence, recorded_at)
```

Rules for decision records:

- A record is a **pointer into raw text**, never the answer on its own.
- Reject any record whose quote does not appear verbatim in the source.
- Supersession sets a link and an end date. It never deletes.
- Apply a supersession link automatically only if it is explicit in the text or a deterministic link connects the items. Otherwise show both as "possible conflict".
- A user sees a record only if they can read **all** of its evidence. Deleting a source deletes its records.

Start with Postgres tables. Nothing here requires a graph database.

### Compute at query time

- Hybrid search plus reranking, with dates and authors shown to the model.
- Typed lookups: `current_state(entity)`, `history(entity, field)`, `linked_items(id)`, `as_of(date)`.
- Alias resolution on the query as well as the index.
- Conflict explanation, project summaries and "why" answers, all with citations.

### Do not build

- A general entity and relation graph extracted by LLM from every message.
- A store that replaces raw text with facts.
- A corpus-wide compiled wiki or community summaries.
- Similarity-based automatic overwriting or merging.
- Inferred expertise or ownership scores presented as fact.

### Token cost for 1M messages plus 50k documents

**Assumptions [E]:** 100 tokens per message (GroupMemBench implies about 90) and 2,000 per document (the EnterpriseSaga mean is 1,499). Raw corpus = 1M x 100 + 50k x 2,000 = **200M tokens**. Prices are Anthropic batch rates per million: Haiku 5.5 $0.05 in and $0.25 out, Sonnet 5.6 $1 in and $5 out ([pricing](https://platform.claude.com/docs/en/about-claude/pricing)). Anthropic says its newer tokenizer yields about 30% more tokens, so allow for that.

**A. Recommended: gated decision extraction**

| Step | Input | Output |
|---|---|---|
| Threads: 1M messages / 5 = 200k; rules keep 20% = 40k; each 800 text + 1,000 prompt | 72M | 40k x 200 = 8M |
| Documents: 20% of 50k = 10k; each 2,000 + 1,000 prompt | 30M | 10k x 300 = 3M |
| Supersession check: 20k candidates x 2,000 | 40M | 20k x 100 = 2M |
| **Total** | **142M** | **13M** |

- Haiku: 142 x $0.05 + 13 x $0.25 = **about $10**
- Sonnet: 142 x $1 + 13 x $5 = **about $207**

**B. One extraction pass over everything**

- Input: 100k message batches x 2,000 = 200M, plus 50k documents x 3,000 = 150M, giving 350M.
- Output: 1M x 30 = 30M, plus 50k x 300 = 15M, giving 45M.
- Cost: **about $29 (Haiku) or $575 (Sonnet)**.

**C. Graphiti-style, several calls per item**

- Items: 1M messages + 50k documents x 4 chunks = 1.2M. At 6 calls each, that is 7.2M calls. The 6 is the low end of a third-party 6-10 estimate seen only in a search excerpt; [the page](https://mintlify.com/getzep/graphiti/advanced/performance-tuning) returned 410 when checked [U].
- Tokens: 7.2M x 2,500 = 18B input, and 7.2M x 200 = 1.44B output.
- Cost at list price, assuming ordered writes rule out batching: **about $2,520 (Haiku) or $50,400 (Sonnet)**.
- Cross-check: DMAS paid $5.49 for about 0.26M raw tokens, or about $21 per million. For 200M that is **about $4,200** at gpt-4o-mini prices, the same order of magnitude.

**D. Whole-corpus wiki**

- Linear floor: 200.9M / 600 = 335k tokens per document. For 50k documents that is **16.7B input, about $33,500** at Sonnet's $2 list price.
- Using the measured exponent: 200.9M x (50,000 / 600)^1.67 = **about 324B input**. This is far outside the measured range, so read it as "does not scale unmodified".

These are one-off backfill figures. Any prompt or model change that needs re-extraction costs the same again. Option A's 155M tokens equal about 5,200 questions at EnterpriseSaga's 30k tokens per question.

## 8. The smallest deciding experiment

**Question:** does derived state improve answers beyond good hybrid search with source metadata?

**Data:** one real workspace slice of about 20k messages, with its linked tickets, PRs and documents, over at least three months. Synthetic benchmarks state decisions more cleanly than people do. Use [OrgMemBench](https://github.com/JackCGardner/OrgMemBench) (MIT code, CC BY data) as a smoke test only, because it has just 73 questions.

**Questions:** 240, written from the sources by people who have not seen any system's output.

- 150 on decisions, at least half with a later revision.
- 60 on current ownership and status.
- 30 with no answer in the corpus.

**Arms** (same model, prompt and context budget):

| Arm | Contents |
|---|---|
| A | Hybrid search, reranker, dates and authors shown, metadata filters |
| B | A plus deterministic state, history, link and identity lookups |
| C | B plus the LLM decision index |

Let arm A search repeatedly up to arm C's token budget, so C cannot win simply by reading more.

**Measures:** correct answers, **stale answers given as current** (the most harmful error), correct abstention, and tokens. People grade every disagreement between arms. Separately audit 200 threads for decision precision and recall.

**Power:** with 150 paired questions and arms disagreeing on about 20% of them, the test can detect a gap of about 10 points at 80% power [E]. Smaller gaps will be inconclusive.

**Decision rules** (thresholds are my judgement; fix them before running):

| Result | Action |
|---|---|
| C beats B by 10+ points on decision questions, the 95% interval excludes zero, and stale answers do not rise | Build the decision index |
| C beats B by less than 5 points, or stale answers rise | **Drop the LLM layer** |
| Between 5 and 10 points, or the interval includes zero | Do not ship. Add questions once, then decide |
| Decision precision below 90% | Do not ship, whatever the answer score |
| B does not beat A on ownership and status questions | Drop the typed lookups. Keep only metadata on chunks |

**Run A against B first.** It needs no extraction. If most of A's failures are missing evidence rather than stale evidence, stop and fix retrieval.

## 9. Open questions

- **Slack terms.** The [API terms](https://slack.com/terms-of-service/api) restrict bulk export, and restrict persistent copies and indexes of other organisations' data under some APIs. There appears to be an exception for apps used by a single organisation. A derived store probably counts as a persistent copy, so this needs legal review.
- **Informal decisions.** How often our users make decisions in chat without recording them elsewhere is unknown. If it is rare, the decision index has little to add.
- **Link coverage.** Measure the share of PRs carrying a ticket ID, and the share of users matched by email, before relying on either.
- **Current vendor versions.** I found no independent test of Mem0's April 2026 platform on organisational data. The low scores above may not reflect it.
- **Model choice.** Whether a Haiku-class model extracts decisions accurately enough is untested. The audit in section 8 should compare two model tiers.
