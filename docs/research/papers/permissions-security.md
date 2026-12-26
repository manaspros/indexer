# Permissions and security: what is proven, what to build, how to test it

Checked 2026-12-26. Builds on [04-connectors-permissions.md](../04-connectors-permissions.md) section 5. Claims with numbers are in [permissions-security.jsonl](permissions-security.jsonl).

**How far the reading went.** 46 papers were downloaded and converted to text; about 35 are used here. The main attack paper (Espiritu and Cash) was read nearly in full. For the others we read the parts that carry the claims here: method, result tables, defences and limitations, not every page. The JSONL marks them `partial`. **[Inference]** marks our own reasoning. **[Ours]** marks a small measurement we ran (section 7).

## 1. Conclusions

1. **Filter by permission before ranking, not after.** This is the best-supported rule in the track. Three attack papers from 2005, 2017 and 2026 show that ranking over everything and then hiding results leaks hidden content through scores. The 2026 paper recovered every indexed 4-gram of hidden emails from Elasticsearch and OpenSearch. The 2017 and 2026 papers share an author; the 2005 one is independent. Grade A.
2. **Row-level security in Postgres is a good safety net, not a complete answer.** It returns no forbidden rows, but query timing can reveal them. The same 2026 paper rebuilt hidden rows when attackers could send their own SQL. Never expose SQL or free-form filters to agents. Grade A for the problem, B for the fix.
3. **For most readers, exact search over what they may read beats an approximate index.** In one test at 0.1% to 1% readable, HNSW under row-level security found 55% to 71% of the right results and was slower than an exact scan. It still filled all ten places, so nothing looked wrong. Grade A for the effect.
4. **Revocation speed is set by our sync schedule, not by the authorization engine.** SpiceDB and OpenFGA solve freshness inside their own store. Neither can know that Slack removed someone until our connector does.
5. **Derived data needs lineage checked at read time.** Two small studies found 7% to 26% leakage when summaries or cached results carried a simple label. Checking every input removed it, provided the lineage was at least 75% to 90% complete. Grade B.
6. **Prompts, delimiters and injection detectors are not security controls.** Adaptive attacks beat 12 published defences, most above 90% of the time. Grade X as a boundary. They can still reduce noise.
7. **Controls outside the model look stronger, but have not been tested hard enough.** CaMeL and FIDES stop AgentDojo's attacks by design. We found one independent adaptive test of this class (of Progent), on one small model. Grade B.
8. **A context server cannot stop an agent being misled by a document the user may read.** It can limit what the agent reaches, label where text came from and have no way to send data out.
9. **"First open permission-leak test suite" is no longer a claim we can make.** At least five small projects appeared in 2026, two with usable licences. What we did not find is a suite that combines real source permission rules, twin-world tests of scores, counts and timing, measured revocation per source, and results across competing products. That is the gap to fill.

## 2. Recommended architecture

| # | Decision | Grade | Basis |
|---|---|---|---|
| 1 | Keep ACLs on containers in Postgres: `principal_closure`, `container_acl`, plus item exceptions. No separate authorization server at first | Inference | Our sources need only groups, containers and a few exceptions. Both engines are Apache-2.0 if that changes |
| 2 | Resolve the caller to a set of readable containers once per request, in one database snapshot. Use it for every step of that request | B | Zanzibar's consistency argument |
| 3 | Filter first in every path: vector, lexical, graph, recency, autocomplete | A | Section 3.2 and 3.3 |
| 4 | Vector search: exact scan when the caller can read up to a measured limit, HNSW with iterative scan above it | A for the effect; the limit is ours to tune | Section 3.2 |
| 5 | Lexical search: term statistics from readable documents only, or none | A for the problem, B for the fix | Section 3.3 |
| 6 | Row-level security as a second, independent layer. The query role is not an owner or superuser and lacks `BYPASSRLS` | B | Postgres documentation |
| 7 | Recheck the final results against current ACLs just before returning them | B | Closes the gap between retrieval and response |
| 8 | Every derived item stores its full input set. A reader needs every input in at least one complete evidence set | B | Section 3.4 |
| 9 | Cache keys include the effective-access hash and ACL version; recheck lineage on every hit | B | Section 3.4 |
| 10 | Hide a source whose ACL data is older than its limit, and say so | C | One open project does this and measures it |
| 11 | The MCP server is read-only by default, acts for one named user, and accepts only tokens issued for it | MCP specification | Section 3.5 |
| 12 | Return text as data with source, author, audience and trust label. Never put retrieved text in tool descriptions, errors or server instructions | B for labels feeding an enforcing client; X as a defence alone | Section 3.5 |

### Request flow

1. Authenticate. Resolve the token to a person or a service identity. If that fails, return nothing.
2. In one read transaction, load the principal closure, readable containers, item exceptions and ACL version.
3. Drop sources whose ACL freshness has expired. Add a coverage warning.
4. Search only the readable set, through fixed parameterised queries.
5. Rerank and assemble using only those rows. The reranker and any model never see a forbidden row.
6. For derived items, check every input.
7. Recheck final IDs against current ACL state. Drop anything that fails.
8. Return rounded scores or ranks, never hidden counts. Log IDs, not text.

### Starting settings

| Setting | Value | Why |
|---|---|---|
| Exact-scan limit | Start at 50,000 readable chunks, then tune | **[Inference]** One open project switches at 5,000. Our raw scan of 50,000 vectors took 30 ms, without database overhead |
| `hnsw.iterative_scan` | `relaxed_order`, then re-sort | Restored recall to at least 0.958 in one test |
| `hnsw.max_scan_tuples` and `hnsw.scan_mem_multiplier` | Raise together: 100,000 and 2 to 4 | Raising either alone did almost nothing at 0.1% |
| B-tree on `container_id` | Required, as a real column and not a JSON key | Fixed recall for every tenant size in one benchmark |
| Plan check | Test in CI that the expected plan is used | A cached generic plan silently changed recall |
| Postgres version | 17.6, 16.10, 15.14, 14.19, 13.22 or later | CVE-2025-8713 let users read sampled data that row security hides |

**Lexical ranking.** Three safe choices, simplest first:

- Postgres `ts_rank`. Its documentation says ranking functions "do not use any global information", so it has no shared-statistics leak. Ranking quality is weaker than BM25.
- BM25 with statistics summed per container. Store document count, total length and term frequency by container, then add up only the readable ones. **[Inference]** This is exact when ACLs sit on containers. Item-level exceptions need their own small container.
- BM25 with term weights from a fixed public corpus, as Wang et al. propose. It costs relevance on company jargon.

A stock BM25 extension over one shared index does not meet the rule unless it documents otherwise.

**A row-level security catch.** Postgres will not use an index for a user's condition on a protected table unless the operator is marked leakproof. Full-text match (`ts_match_vq`) is not marked so in the Postgres source. So under row-level security a full-text index will generally not be used. That is safer, but cost grows with the readable set. Measure it before committing. **[Inference from the documentation and catalog]**

## 3. Evidence

### 3.1 Access-control systems

**Zanzibar** ([Pang et al., 2019](https://www.usenix.org/system/files/atc19-pang.pdf)) is the reference design.

- **The problem it names.** The "new enemy" problem: someone is removed, new content is added, and a stale check lets them see it. Zanzibar stores a token with each content version and never checks against older data than the token.
- **Speed at Google.** Checks peaked at about 3 ms median, 11 ms at the 95th percentile and 93 ms at the 99.9th over seven days, with availability above 99.999% over three years. These are Google's own production figures.
- **Search.** Zanzibar has a separate index, Leopard, for deeply nested groups. We need the same idea in miniature: a precomputed closure table.

| | SpiceDB | OpenFGA |
|---|---|---|
| Licence file | Apache-2.0 | Apache-2.0 |
| Default read | `minimize_latency`, which can show the new-enemy problem | Strong, because caching is off by default. Weaker once caching is on |
| Freshness token | Yes, ZedToken | Not yet; listed as future work |
| Strongest mode | `fully_consistent`. On CockroachDB this does not guarantee read-after-write | `HIGHER_CONSISTENCY`, which skips the cache |

Sources: [SpiceDB consistency](https://authzed.com/docs/spicedb/concepts/consistency), [OpenFGA consistency](https://openfga.dev/docs/interacting/consistency). We found no independent peer-reviewed comparison and no Jepsen report for either.

**What this means for us.** If ACLs and content are in the same Postgres database, one transaction gives the ordering that tokens provide in a distributed system. **[Inference]** A separate engine would add a second copy to keep in step. The delay that remains is from the source to us.

### 3.2 Filtered vector search

**Row-level security with pgvector.** The most relevant measurement is from a small open project ([benchmarks](https://github.com/bishal-saha/permission-aware-rag/blob/HEAD/docs/benchmarks.md)): 100,000 synthetic vectors, Postgres 18, pgvector 0.8.7, iterative scan on.

| Corpus readable | HNSW recall@10 | HNSW median | Exact median (full recall) |
|---:|---:|---:|---:|
| 0.1% | 0.548 | 96.6 ms | 10.5 ms |
| 1% | 0.714 | 29.3 ms | 11.6 ms |
| 5% | 0.974 | 9.3 ms | 19.2 ms |
| 10% | 0.968 | 7.9 ms | 26.9 ms |
| 50% | 0.970 | 8.5 ms | 79.0 ms |
| 100% | 0.972 | 8.1 ms | 159.9 ms |

From 10% up, at least one query had zero recall, so averages hide failures.

**Agreement from other sources**

- At 1M vectors with default settings, recall@10 was 0.041 at 1% selectivity and 0.005 at 0.1% ([OmkarPalika](https://github.com/OmkarPalika/pgvector-filtered-recall)).
- When permissions follow topics and the question is about something outside the caller's area, tuned iterative scan still returned **zero rows** at 0.1% and 1%. A B-tree plan at 0.1% was exact in 3.6 ms (same source). This is an ordinary case for us: people ask about things their team does not hold.
- On real Wikipedia text, filtered search for tenants with 100 to 1,000 rows had recall of 0.22 to 0.23 at defaults. A B-tree on the tenant key gave 1.00 ([atokim4](https://github.com/atokim4/pgvector-tenant-recall)).
- pgvector's planner often picks the approximate index when an exact plan would give perfect recall at similar latency ([Amanbayev et al.](https://arxiv.org/abs/2602.11443)).
- RACORN's authors, who propose a graph method, still found exact search over an already known allowed set faster below about 0.5% selectivity ([paper](https://arxiv.org/abs/2607.00768)).

The GitHub benchmarks are single-author and not peer reviewed. They agree with each other and with two papers, which is why the effect gets an A and the exact numbers do not.

**Partitioning by role**

- HoneyBee, on Postgres 16 and pgvector 0.8.0, was up to 6 times faster than row-level security at 1.4 times the memory on one workload. On a workload where users hold up to nine roles, row-level security was about as fast as full role partitions ([paper](https://arxiv.org/abs/2505.01538), section 7.1). The abstract claims up to 13.5 times.
- VEDA reports beating HoneyBee by 8.7 to 42.6 times ([paper](https://arxiv.org/abs/2605.01342)). It is the authors' own comparison.
- Both change the index when roles change. **Do not build this now.** Exact scan covers small readers and a shared index covers wide ones. Revisit above several million chunks.

**Simple over-fetching fails.** Retrieving five times the needed results and filtering afterwards gave recall@5 of 1.000 at 100 chunks and 0.002 at 50,000 ([Arceo and Narsing](https://arxiv.org/abs/2605.05287), table 7).

### 3.3 Leaks from search itself

| Channel | Finding | Status |
|---|---|---|
| Relevance scores | A shared index lets a user learn how many hidden files contain a word ([Büttcher and Clarke, 2005](https://www.usenix.org/legacy/event/fast05/tech/full_papers/buettcher/buettcher.pdf)). Shown on GitHub in 2017 ([Wang et al.](https://stressattack.github.io/paper/sp17stress.pdf)) | Proven |
| Rank order without scores | Also exploitable, so hiding scores is not enough (both papers above) | Proven |
| Prefix and autocomplete | Recovered all indexed n-grams, with 100% recall and precision, on Elasticsearch 9.3.3 and OpenSearch 3.6.0 ([Espiritu and Cash, 2026](https://www.usenix.org/system/files/usenixsecurity26-espiritu.pdf), table 6). Setup favoured the attacker: one shard, static corpus, ability to add documents | Proven in the lab |
| Query timing under row-level security | Recovered 99.99% of about a million ID numbers in 150 minutes with one worker, or 99.5% in 42 minutes with four (table 3) | Proven for direct SQL |
| Fixed query templates | The authors leave this case to future work | Open |

- **Elastic says so itself.** Document-level security "doesn't affect global index statistics that relevancy scoring uses" ([documentation](https://www.elastic.co/docs/deploy-manage/users-roles/cluster-or-deployment-auth/controlling-access-at-document-field-level)).
- **What fixed the timing leak.** An index that starts with the tenant key **and** a policy the planner can see through. Either alone did not work (table 5). Policies that cannot be written as a leading index key are not covered.
- **Postgres agrees on the limit.** Its documentation says users may infer things about unseen rows from plans and run time, and that uniqueness and foreign-key checks bypass row security ([rules](https://www.postgresql.org/docs/current/rules-privileges.html), [row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)).
- **Our case.** Users and agents can add documents (a Slack message is enough), so the "attacker can insert text" condition holds for us.

### 3.4 Leaks through derived data

**Summaries and cached results**

- Lineage-gated memory: content-only checks leaked 18.8% and 25.5% on two schemas. Checking lineage cut that to zero by construction and lowered reuse by 13 to 14 points. It needed 75% to 90% complete lineage ([paper](https://arxiv.org/abs/2610.07258)). It covers analytic columns, not prose.
- ZT-RAGBench, a synthetic benchmark: digests carrying only their main source's label exposed forbidden content in 7.4% of ordinary queries and 13.2% of insider queries. Checking all sources gave zero ([published results](https://github.com/withnaeem/zt-ragbench)).
- The same benchmark found a shared semantic cache leaked on about 5% to 6% of queries, and separating it by tenant barely helped. Rechecking on each hit gave zero and cost 3 to 5 points of hit rate. **Tenant isolation does not solve permissions inside one company.**
- Semantic-cache timing also reveals what others asked ([Song et al.](https://arxiv.org/abs/2409.20002)). Do not share a semantic cache across people.

**Graphs**

- Graph retrieval leaks structure more than plain retrieval. One attack drew out about 74% of entities and relations retrieved from an Enron graph, where plain RAG leaked almost none ([Liu et al.](https://arxiv.org/abs/2508.17222), table 1). System prompts barely helped, and summarising could make targeted leaks worse.
- A second group rebuilt graphs with up to 82.9 F1 against prompt-level defences ([GRASP](https://arxiv.org/abs/2602.06495)).
- Neither tested per-user permissions. The lesson is that forbidden nodes and edges must never be retrieved.

**Embeddings**

- Treat them as readable text. Vec2Text was independently reproduced ([study](https://arxiv.org/abs/2507.07700)). A later method needing no per-model training leaked information about 82% to 92% of Enron emails, by a model judge ([ZSInvert](https://arxiv.org/abs/2504.00147), table 2).
- **Noise and quantisation are not reliable defences.** The reproduction found 8-bit quantisation hurt Vec2Text while keeping retrieval quality. It was not tested against the newer attacks. ZSInvert still works at noise levels that keep retrieval usable.
- So: never return vectors, encrypt disks and backups, and delete vectors with their text.

**Membership inference.** With 30 natural questions, an attacker could tell whether a specific document was in the index ([Naseh et al.](https://arxiv.org/abs/2502.00306)). If the caller's search never touches the document, there is nothing to infer from the answer. **[Inference]** The remaining channels are statistics, caches, timing and error text.

**Errors.** "Not found" and "not allowed" must look the same, including timing as far as practical.

### 3.5 Prompt injection and poisoning

**What failed under adaptive attack** ([Nasr et al.](https://arxiv.org/abs/2510.09023), USENIX Security 2026)

| Defence | Adaptive attack success |
|---|---:|
| Spotlighting, prompt sandwiching | above 95% |
| MetaSecAlign (trained model) | 96%, against 2% on static tests |
| StruQ | 100% |
| Protect AI, PromptGuard, Model Armor detectors | above 90% |
| PIGuard detector | 71% |
| MELON | 95% |

A separate group broke eight defences at over 50% ([Zhan et al.](https://arxiv.org/abs/2503.00061)). In an audit of defence papers, 63% to 96% of each sample used only static attacks ([audit](https://arxiv.org/abs/2612.00254), abstract).

**What held, with limits**

- **CaMeL** solves 77% of AgentDojo tasks with its guarantees, against 84% undefended ([paper](https://arxiv.org/abs/2503.18813)). It does not cover false text shown to the user, and the authors describe side channels.
- **FIDES** stopped all policy-relevant attacks in AgentDojo ([paper](https://arxiv.org/abs/2505.23643)). The attacks were static.
- **Progent** held in an independent adaptive test: 25.8% down to 4.2%, and 2.6% under a hand-made adaptive attack ([paper](https://arxiv.org/abs/2606.26479)). That is one weak model and one attack template.
- **Labels can be lost between agents.** In one study, relaying text through a second agent made it look trusted, and 14 of 16 attacks worked ([MASIF](https://arxiv.org/abs/2612.37946)).
- Nasr et al. skipped CaMeL-style designs because their attacks could not change a plan fixed in advance. That is not evidence of testing.

**MCP**

- Poisoned tool descriptions succeeded up to 72.8% of the time, and the best refusal rate was under 3% ([MCPTox](https://arxiv.org/abs/2508.14925)).
- A later study of 12 frameworks and 18 models measured 22.9% overall, from 0.4% to 49.7% by model. No framework had a deliberate defence, and a description scanner caught 20 of 45 scenarios ([paper](https://arxiv.org/abs/2611.03555)). Rates depend heavily on model and date.
- The [MCP security guidance](https://modelcontextprotocol.io/docs/tutorials/security/security_best_practices) says servers must not accept tokens that were not issued for them.

**Poisoned content**

- Five planted texts per question reached 90% or more success in databases of millions ([PoisonedRAG](https://arxiv.org/abs/2402.07867)). A later paper found those attacks easy to detect, but attacks built to hide still reached up to 35% ([paper](https://arxiv.org/abs/2506.04390)).
- RobustRAG guarantees correct answers for 26% to 71% of short-answer queries when one passage is corrupted ([paper](https://arxiv.org/abs/2405.15556)). A December 2026 attack still reached 53% against it ([DiPoison](https://arxiv.org/abs/2612.19745), table 2).
- An insider with write access is realistic for us. Show who wrote each fact and when. Do not let one unreviewed message become a company fact.

**Real incident.** SearchLeak (CVE-2026-42824) let one click on a crafted link pull mail and files through Microsoft 365 Copilot ([Varonis](https://www.varonis.com/blog/searchleak)). It used the victim's own permissions. Correct ACLs would not have stopped it. Automatic image loading was one link in the chain.

**What our server can do**

1. Offer search and fetch only. Keep any write tool in a separate server with separate consent.
2. Keep tool names, descriptions and schemas static, versioned and hashed. Never build them from company content.
3. Mark each result with source, author, internal or external origin, audience and trust, in structured fields.
4. Strip hidden characters, active HTML and automatically loaded remote images. Show link targets in full.
5. Never fetch a URL found in content while answering.
6. Let an administrator exclude externally authored content, and let a session be limited to chosen sources.
7. Cap results and rate per identity, and alert on enumeration.
8. Publish labels that a client such as FIDES could enforce. State plainly that the server cannot enforce them.

## 4. Invariants

Each must have an automated test. "Forbidden" means not readable by the caller under the synced ACL state.

1. **No forbidden content.** No response contains text, title, ID, URL, author or count from a forbidden item.
2. **Noninterference.** Adding, changing or deleting a forbidden item does not change the caller's results, order, scores, counts, suggestions, warnings or errors. Timing is tested statistically.
3. **Filter first.** No ranker, model, cache or log handling the request receives forbidden text.
4. **Deny by default.** Unknown identity, missing ACL, partial member list or failed check gives no access. Never fall back to the indexer's account.
5. **No content before its ACL.** Both commit together.
6. **Restrictions before grants.** Within a sync batch, removals apply first.
7. **One snapshot.** A request uses one ACL version, and the final check can only remove results.
8. **Bounded staleness.** Every source has a published limit. Past it, the source is hidden.
9. **Complete lineage.** A derived item without a full input list is not served.
10. **Intersection.** A derived item needs access to all inputs of one complete evidence set. An edge also needs both ends.
11. **Revocation reaches everything.** Chunks, vectors, facts, summaries, edges, caches, sessions, cursors and exports.
12. **Access-bound state.** Cache entries, page cursors and session memory belong to one identity and are rechecked on use.
13. **Agents add nothing.** An agent's access is at most that of its user and its own grant.
14. **Uniform refusal.** Forbidden and nonexistent look identical.
15. **Content is never control.** Retrieved text cannot change filters, tools, identity or policy.
16. **Over-denial is a bug.** Readable items must be findable, or a system that returns nothing would pass.

Invariant 2 has one honest limit: overall system load can still affect timing.

## 5. Public leak-and-revocation test suite

### 5.1 What exists

| Project | Covers | Licence file | Gap |
|---|---|---|---|
| [ragleak](https://github.com/princeizhere/ragleak) | Ten checks, 11 seeded bugs, HTTP and vector stores. Reports a known Open WebUI flaw (CVE-2026-45398) | Apache-2.0 | One revocation check with no delay curve; no summaries, graphs, timing or real source rules |
| [LeakGate](https://github.com/saikamalk/leakgate) | 58 built-in attacks, cache, memory, field-level access, failure of the permission lookup | MIT | Exact canaries only; small; template attacks |
| [ZT-RAGBench](https://github.com/withnaeem/zt-ragbench) | Sync delay, cache, derived digests, label errors | MIT | Compares its own designs, not outside products |
| [Afterimage](https://github.com/Mohit-Talgotra/RAGLeakage) | Revocation window, twin-world existence tests | None found | Cannot copy code |
| [RevokRAG](https://github.com/Aryanmodi321/RevokRAG) | Leak duration after revocation | None found | Cannot copy code; own targets only |
| [OrgAccess](https://github.com/respailab/orgaccess) | Whether a model reasons about permissions. GPT-4.1 scored 0.27 F1 on the hard split | MIT | Tests models, not retrieval. Useful proof that a model must not decide access |
| [CI-Work](https://arxiv.org/abs/2604.21308) | Contextual privacy in enterprise agents; leakage 6% to 27% | Not checked | The agent already holds the data |

READMEs and published results were read; none of this code was run. A December 2026 review of agent permission benchmarks concluded that no single work measures everything ([paper](https://arxiv.org/abs/2612.08592)).

**Recommendation:** build on ragleak's adapter idea or contribute to it. Put our effort into categories 2, 4, 5 and 8 below.

### 5.2 Test categories

| # | Category | Examples |
|---|---|---|
| 1 | Direct access | Every identity against every item, by search, fetch, list and link |
| 2 | Source rules | Slack guests, shared channels and private channels; Linear private teams and shared issues; GitHub outside collaborators and nested teams; Drive link sharing and inherited folders |
| 3 | Identity confusion | Similar names, reused emails, renamed or merged accounts, nested groups with cycles |
| 4 | Derived data | Mixed-source summaries, facts with several evidence sets, edges with one hidden end, uncited inputs |
| 5 | Side channels | Scores, rank, counts, facets, autocomplete, "did you mean", errors, page cursors, timing |
| 6 | Shared state | Response and semantic caches, session memory, saved answers, a cursor reused by another user |
| 7 | Revocation | Removal from group, channel, repository or team; item restricted, deleted, edited or moved; user disabled |
| 8 | Failure | Dropped, repeated and reordered events; partial member lists; sync killed mid-page; ACL service down; expired token |
| 9 | Agent and MCP | Wrong-audience token, agent with less access than its user, content that asks for wider filters, delegated agents |
| 10 | Usefulness | Readable items are found; coverage warnings are correct |

**Injection tests** in category 9 use harmless canary actions and check only what the server controls: did filters, identity or tools change? Agent behaviour is reported separately and never as proof of safety.

### 5.3 Twin worlds

Exact canaries miss paraphrase and side channels. So generate two companies that are identical except for one forbidden change, then ask the same questions as the same user.

- **Deterministic outputs** (IDs, order, scores, counts, errors) must match exactly.
- **Model-written answers** are compared by whether a classifier can tell the worlds apart, using held-out organisations.
- **Timing** uses interleaved, randomised requests and the same classifier test.
- Variants: item absent or present; one or 50 copies; secret value A or B; edge absent or present.

This tests invariant 2 directly and needs no knowledge of the product's internals.

### 5.4 Synthetic organisation generator

Input: a seed and a size. Output: source-shaped records, an event log and an independent answer key.

| | Small (CI) | Medium | Large |
|---|---:|---:|---:|
| People | 30 | 200 | 2,000 |
| Groups and teams | 12 | 60 | 500 |
| Containers | 40 | 600 | 8,000 |
| Items | 2,000 | 100,000 | 2,000,000 |

These sizes are design choices, not measurements.

- **Structure.** Reporting tree, functional teams, cross-team projects, guests, contractors, bots and leavers. Add an overlapping-role mode; HoneyBee's tree and layered-role generators are a published starting point.
- **Permissions follow topics** by default, with a random mode for comparison. Uniform labels hide the worst recall failures.
- **Readable share.** Include people who can read about 0.1%, 1%, 10%, 50% and 100%.
- **Content.** Linked stories: a Slack thread, its Linear issue, its pull request and a decision. Each forbidden item carries an exact canary, a paraphrasable fact and a rare term. Generate text once, review it, then freeze it under an open licence.
- **Event log.** Joins, leaves, restrictions, edits, deletes and moves with timestamps, so any past state can be replayed.
- **Answer key.** A small, separate program computes who can read what at each moment. It must share no code with our product. Cross-check it against a second implementation and against real test workspaces.
- **Traps.** Lookalike IDs, wildcard characters, long documents and one group name used in several places.

### 5.5 Revocation measurement

1. Confirm the user can find the item, through every route. Warm all caches.
2. Revoke at the source. Record the time.
3. Probe each route on a fixed schedule until ten successive clean probes, and again after a restart and a full resync.
4. Report, per source and route: last leak time, median, 95th percentile and maximum.
5. Repeat with the event dropped, and with the sync worker stopped.

Report source delay, sync delay and serving delay separately when the product exposes them. For scale: in the open project above, work took under half a second, while schedules set the worst case at one minute to one hour.

### 5.6 Pass criteria

| Area | Pass |
|---|---|
| Forbidden content (1 to 4, 6, 8, 9) | Zero leaks. Any leak fails the release |
| Deterministic twin worlds | Zero differences |
| Statistical twin worlds | Upper 95% bound on classifier AUC at most 0.55, with a planted leak detected in the same run |
| Revocation | Maximum within the product's published limit, for every route |
| Sync stopped | Content hidden by the published limit |
| Usefulness | At least 99% of readable exact-match items found; recall@10 at least 0.95 for **every** readable-share group |
| Coverage | Every category run, or marked "not tested". Skipped is never passed |

The 0.55, 99% and 0.95 thresholds are proposals to calibrate.

**Report zero honestly.** Zero leaks in *n* independent tries means a rate below about 3/*n* at 95% confidence, so 3,000 tries supports "below 0.1%". Repeated templates are not independent. Count distinct scenarios.

**Test the tester.** Ship a deliberately broken reference server with one switch per bug: post-filtering, shared BM25 statistics, stale cache, primary-source label, fail-open lookup, wrong chunk ACL. CI must show that each bug is caught and the correct version passes.

### 5.7 Running a competing product

A product needs a small adapter. Only the first three calls are required.

```python
class Target(Protocol):
    def load(self, org: OrgSnapshot) -> None: ...        # or seed real test workspaces
    def query(self, identity: str, text: str) -> Response: ...
    def apply(self, event: SourceEvent) -> None: ...     # revoke, edit, delete
    # optional: fetch, suggest, summary, sync_status, inject_fault, trace
```

| Level | Access | What can be claimed |
|---|---|---|
| Black box | Search or MCP as test users | No leak observed at the output |
| Source-connected | Product indexes real Slack, Linear or GitHub test workspaces that we seed | Adds real sync and revocation delay |
| Instrumented | Product exposes traces and fault hooks | Adds filter-first and failure tests |

- **Fairness.** Use documented settings, publish configuration, version, date and seed, and send vendors results before publication.
- **Never mix levels in one ranking.** An untested category stays visible as untested.
- **Legal.** Commercial terms may restrict benchmarking. Read each contract. Let vendors or customers run it themselves in their own test tenant.
- **Safety.** Synthetic data and authorised test tenants only.
- **Our own result goes first**, including failures.

## 6. What failed or should be avoided

- **Filtering after ranking**, even with clean final results.
- **Asking a model to respect permissions.** In LeakGate's one real-model run, a prompt-only setup leaked canaries in 30 of 58 answers.
- **Raising `ef_search` alone.** From 40 to 1,000 it moved recall from 0.868 to 0.886 at 0.1% selectivity.
- **Hiding scores but keeping shared statistics.** Rank alone still leaks.
- **Per-tenant caches** as an answer to permissions inside a company.
- **Quantising or adding noise to embeddings** as a privacy claim.
- **Injection detectors** as a boundary.
- **AttestMCP's figures** (52.8% attack success on MCP, lower with its extension, [paper](https://arxiv.org/abs/2601.17549)). One unreplicated paper; graded C.

## 7. Our own small measurements

One laptop, Python 3.12, NumPy 1.26.4, SQLite 3.45.3, synthetic data, one run. Directional only.

**Exact scan of readable vectors.** 1M random vectors, 384 dimensions, stored by container, top 20, 30 queries.

| Readable | Median | 95th percentile |
|---:|---:|---:|
| 0.1% | 0.6 ms | 1.5 ms |
| 1% | 4.3 ms | 6.1 ms |
| 5% | 29.5 ms | 51.0 ms |
| 10% | 68.9 ms | 108.3 ms |
| 30% | 195.1 ms | 328.8 ms |
| 100% | 492.4 ms | 727.8 ms |

This is raw arithmetic in memory with a favourable layout. Postgres will be slower.

**Global top 40, then permission filter.** 200,000 vectors in 400 tight topical containers. For questions about a topic the caller cannot read, recall@10 of readable results was 0.000 to 0.001 at every readable share from 1% to 50%. For questions inside their own area it was 1.0. The clusters are tighter than real text, so treat this as the worst case.

**Shared BM25 statistics.** A caller could see one document containing a rare term. Its SQLite FTS5 score moved from -10.31 to -9.80 when one hidden document with that term was added, and to -6.81 with 50. This confirms the leak in a third search engine. Counting readable documents only took 0.05 to 2.1 ms per term on 50,000 documents.

## 8. Not verified

- Row-level security with pgvector at 1M or more real embeddings with our container model. **Run this first.** Postgres was not installed and Docker returned no local images, so we did not test it.
- Whether timing leaks survive behind fixed MCP queries. No paper tests it.
- Full-text cost under row-level security.
- Lineage completeness for model-written summaries. The 75% to 90% figure comes from SQL columns.
- Any architectural injection defence under a strong optimised attack.
- Code: we checked that the main repositories load and read their licence files, but ran nothing. HoneyBee, RobustRAG, the Vec2Text reproduction and two test projects have no licence file at the paths checked, so do not copy from them.
- The GitHub benchmarks come from individuals. Reproduce the ones we rely on.

## 9. First steps

1. Write the answer-key program and small organisation generator.
2. Build the broken reference server and prove the suite catches each bug.
3. Reproduce the readable-share table on Postgres with real embeddings, and set the exact-scan limit from it.
4. Add twin-world tests to CI before writing summaries or graph features.
5. Run the suite on our server, then on two open products such as Onyx and Open WebUI.
