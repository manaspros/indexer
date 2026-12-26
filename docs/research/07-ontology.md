# Track 7: does a typed, governed ontology change the answer?

> Corrected 2026-12-26 after an independent source check. Remaining caveats: [papers/claim-audit.md](papers/claim-audit.md).

Research date: 2026-12-26. Builds on [05-knowledge-memory.md](05-knowledge-memory.md) and does not repeat it.

**Evidence labels**

- **[I]** Independent: the authors do not sell or author the approach being credited.
- **[A]** Authors evaluating their own method.
- **[V]** Vendor claim, including papers written by vendor staff.
- **[U]** Unverified, or seen only in a search excerpt.
- **[E]** My estimate or inference.

Most 2026 papers here are arXiv preprints. I read the abstracts, relevant tables and surrounding passages, not every paper in full.

## 1. Conclusions

1. **Partly.** Track 5's advice against a general LLM-extracted graph still holds. A closed, validated ontology did not rescue one: a graph limited to nine node types, with invalid output rejected, scored 0.417 token F1 against 0.468 for plain vector search on 500 LongMemEval questions. This was one graph built with GPT-4o-mini ([2608.28978](https://arxiv.org/abs/2608.28978)) [A, a negative result about their own system].
2. **What changes is the value of a small, human-verified semantic contract.** On 311 enterprise data questions, verified ontologies added 8.2 to 13.2 points for all five agents tested. The benchmark kept only questions its gold ontology can reproduce, which favours this result. Ontologies the agents built themselves gave no significant gain ([OntologyBench](https://arxiv.org/abs/2612.10226)) [I]. That test used tables and data files, not Slack or tickets.
3. **The knowledge matters more than the ontology machinery.** One context layer led its baseline by 20 to 41 points. Adding six sentences to the baseline's manual closed 90% of the gap on one model and all of it on two others. One note was written after seeing failures, and the two full closures are exploratory ([2609.22259](https://arxiv.org/abs/2609.22259)) [I]. **Every ontology arm therefore needs a control that holds the same facts as plain text.**
4. **Start with a fixed core: 10 types filled from source systems, a human-approved `Term` type, and 3 LLM-derived claim types.** Add a short company pack of aliases, definitions and ownership rules that a person has approved.
5. **Use Postgres.** I found no need for a graph database, RDF or OWL at the one to three hops this domain needs.
6. **Give agents typed lookups and search first.** Generated queries can come later, as a read-only fallback. Generated SPARQL has the weakest record.
7. **No published test covers our case.** I found no measurement of a typed ontology on combined Slack, Linear, GitHub and document questions. The experiment in section 9 has to settle it.

## 2. What "ontology" means in practice

| Tradition | What it provides | What an agent can use |
|---|---|---|
| **RDF, OWL, SHACL** | Global identifiers, logical inference, constraint checking. [SHACL 1.2 Core](https://www.w3.org/TR/shacl12-core/) is still a W3C Working Draft (17 December 2026) | Stable IDs and constraint checks. I found no evidence that OWL inference helps on questions like ours |
| **Property graph with a schema** | Typed nodes and edges, with properties on edges | Typed edges with dates and evidence |
| **[Palantir Ontology](https://palantir.com/docs/foundry/ontology/core-concepts/)** | Object, link and action types, functions, interfaces, and roles for permissions | Objects, links, permissions and controlled writes. Its [Ontology MCP](https://www.palantir.com/docs/foundry/ontology-mcp/overview/) lets external agents read objects, run actions and query data [V] |
| **Glossary or semantic layer** | Agreed definitions, metrics and join rules | The best-measured part: business meaning that the raw data omits |
| **Context graph** | "Decision traces stitched across entities and time" ([Foundation Capital](https://ashugarg.substack.com/p/ais-trillion-dollar-opportunity-context)) | The idea of storing reasons. The essay gives no measurements |

**Glean** says its graph covers projects, people, customers, products, teams and processes. Its [product page](https://www.glean.com/product/enterprise-graph) gives no accuracy figure [V].

**The parts that matter to an agent, in my order of priority [E]:**

1. Resolving names and aliases to one ID.
2. Definitions that remove ambiguity, such as the different meanings of "owner".
3. Typed links that come from source systems.
4. Valid time and recorded time.
5. Provenance and permissions.
6. Status of a claim: proposed, decided, superseded or disputed.
7. Actions. Defer these until the read path is trusted.

Deep class hierarchies and logical inference are not on the list. In OntologyBench, elaborate concept layers without accurate grounding in the source data were associated with *worse* answers.

## 3. Measured evidence

### 3.1 Does an ontology improve answers?

| Study | Result | Baseline strength and limits |
|---|---|---|
| [OntologyBench](https://arxiv.org/abs/2612.10226), HKUST and HKBU [I] | Verified: +8.2 to +13.2. Self-built: -2.4 to +3.0, none significant. The best automatic ontology recovered 3% to 43% of the verified gain | Strong: coding agents with raw files. But the gold ontology began as a Claude draft, and questions were kept only if they reproduced under it, which may favour it |
| [AutoOntologyBench](https://arxiv.org/abs/2611.27734), Durham and Alibaba DAMO [I] | Direct 36.0, RAG 38.7, ontology only 41.9, **RAG plus agent-built ontology 44.8**, expert reference 57.8 | Good: shared index and an empty-ontology control. 19,947 tasks, mostly scientific and technical |
| [Knowledge-equal study](https://arxiv.org/abs/2609.22259), independent researcher [I] | With equal facts, no accuracy lead for tool lookup over pasted text was detected | The strongest control I found. Data analytics only |
| [The Ontology Bound](https://arxiv.org/abs/2612.40776), OPIT and Pavia [I] | Preregistered result: no relevant benefit from giving agents the ontology. A later re-score suggests +11 to +16 for three of five models | Synthetic company, one seed. The positive result is exploratory |
| [Executable Schema Contracts](https://arxiv.org/abs/2606.05415), Intuit [A] | Exact match 29.3 on BlendQA. Without schema guidance 20.0; without the graph 21.3 | Reranked RAG scored 20.2. On HybridQA, removing the graph cost only 0.5 points |
| [OIDA](https://arxiv.org/abs/2604.11759), Kakashi Ventures and MIT [A] | A typed graph of decisions, evidence and supersession scored 0.56 against **0.83 for full context** | Three queries on this corpus. The graph used 42x fewer tokens and surfaced knowledge gaps in 10 of 10 runs, against 5 of 10 |

**Where it helped.** In AutoOntologyBench the gain was +11.6 points on tasks that join separate sources. It was slightly negative on policy and web-API tasks (-0.5 and -0.9), where the source already states the rule in executable form. "Why was this delayed and who owns it?" is a cross-source join, so this is the best argument for testing an ontology here [E].

**Where it hurt.** Over a third of the gap between self-built and verified ontologies came from agents being misled into errors they would not otherwise have made. Accuracy improved only when join precision reached at least 0.80. In AutoOntologyBench, corrupting one element cost 23.7 points on the tasks that depended on it.

### 3.2 The enterprise SQL benchmark

| Source | Result |
|---|---|
| [Sequeda et al. 2023](https://arxiv.org/abs/2311.07509), data.world [V] | GPT-4 with zero-shot SQL 16.7%; over a knowledge graph 54.2%. 43 questions, using 13 of 199 tables |
| [Follow-up 2024](https://arxiv.org/abs/2405.11706), data.world [V] | 72.55% after checking queries against the ontology and repairing them, plus 8% "unknown" |
| [dbt Labs 2026](https://docs.getdbt.com/blog/semantic-layer-vs-text-to-sql-2026) [V] | Text-to-SQL rose from 32.7% to 64.5% with newer models. After modelling, it reached 84.1% to 90.0%, against 98.2% to 100% for the semantic layer. **Only 11 questions**, each run 20 times |
| [Cube 2026](https://arxiv.org/abs/2604.25149) [V] | A 4 KB document added 17 to 23 points for three models on 99 retail questions |

- **The original baseline was weak.** One 2023 model wrote SQL from a zero-shot prompt.
- **The gap shrank as models improved.** Better modelling also helped the plain SQL baseline.
- **The Cube result needed only a text document**, which supports conclusion 3.
- I found no independent replication of the 54% or 72% figures. The dbt test reuses the dataset but is also from a vendor.

### 3.3 Ontology-guided retrieval

- **[OG-RAG](https://aclanthology.org/2025.emnlp-main.1674/)** (Microsoft) [A] reports 55% better fact recall and 40% better correctness. Its plain RAG baseline had context recall of only 0.01 on news, so that baseline looks broken or badly under-tuned [E]. Against RAPTOR, a stronger baseline, answer correctness was 0.62 to 0.59 on wheat and 0.66 to 0.58 on news.
- **[OMD-GraphRAG](https://arxiv.org/abs/2603.25152)** (China Unicom) [A] added ontology-guided extraction to hybrid RAG with a reranker. F1 rose from 75.60 to 78.77. Temporal questions gained most, from 58.39 to 66.21.
- **[BMQExpander](https://link.springer.com/article/10.1007/s10618-026-01220-z)** [A] lifted BM25 from 0.656 to 0.701 NDCG@10 using ontology terms alone. It relies on a mature medical ontology that we do not have. Search excerpt only [U].

### 3.4 Does a schema improve extraction?

| Study | Result |
|---|---|
| [Wikidata-schema pipeline](https://arxiv.org/abs/2412.20942) [A] | Partial F1, constrained against unconstrained: 0.66/0.60, 0.73/0.58 and 0.74/0.68. The metric penalises valid facts outside the schema |
| [OAK+MEND](https://arxiv.org/abs/2605.29168), Edinburgh and Samsung [A] | Post-extraction correction raised valid triples from 63.4% to 96.8%. **QA F1 did not improve** (58.6 to 56.4). With the stronger model on HotpotQA, vector RAG scored 72.9 against 56.8 |
| [Policy documents](https://arxiv.org/abs/2604.27713), University of Maine [I] | An open, LLM-discovered schema matched or beat a formal one on judge scores for three of five models. 42 questions |

**Conforming to a schema is not the same as being right.** A record can satisfy every constraint and still name the wrong decision.

**The closest chat evidence is old and discouraging.** Researchers labelled 8,702 messages from three student development teams. About 9% contained rationale, and 10% of those contained a decision, so roughly 0.9% of all messages. The best F1 for detecting a decision was 0.27 with 2017 classifiers, which often confused decisions with alternatives ([Alkadhi et al.](https://arxiv.org/abs/1704.08500)) [A]. Modern LLMs should do better, but I found no measurement on Slack.

A 2025 study reports 97% precision and 98% recall for decision sentences in Linux kernel commit messages ([2506.11005](https://arxiv.org/abs/2506.11005)) [A]. Those are formal texts from a culture that encourages stating reasons, so the result should not be assumed to transfer.

## 4. How to obtain the ontology

| Approach | Evidence | Burden and risk | Verdict |
|---|---|---|---|
| **Fixed core** | No direct test. [Backstage](https://github.com/backstage/backstage/blob/master/docs/features/software-catalog/system-model.md) shows a small shared model for software and teams is practical | Low, but misses company vocabulary | **Use** |
| **Written by hand per company** | Best measured gains (OntologyBench) | Needs an owner and goes stale | **Use, but keep it to a short pack** |
| **LLM-induced** | At most 0.59 objective quality and no significant downstream gain in OntologyBench; +6.1 in AutoOntologyBench | Confident errors; types multiply | Draft only |
| **Core plus learned extensions** | No test found that measures drift over time | Each accepted type may require re-extraction | Test as an experiment arm |

**Read induction scores carefully.**

- [AutoSchemaKG](https://arxiv.org/abs/2505.23628) claims 95% alignment with human schemas [A]. That figure is based on text similarity between type names, not on whether the schema works.
- In the [LLMs4OL 2025 challenge](https://www.tib-op.org/ojs/index.php/ocp/article/download/2913/2922/52931), the top team's mean F1 across tasks was 0.374, though typing known terms exceeded 0.9 on some datasets. Search excerpt only [U].
- **Automatic repair did not generalise.** OntologyBench agents fixed the questions they had failed but showed no significant gain on held-out ones.

### Why earlier enterprise projects failed

**I found no rigorous study of failure rates.** Most material comes from vendors and consultants, so treat this list as plausible rather than proven.

- **Identity is hard.** An article by authors at five large technology companies names disambiguation and managing change among the main open problems ([Noy et al.](https://queue.acm.org/detail.cfm?id=3332266)). The page was blocked to me, so this rests on excerpts [U].
- **Cost is hard to predict.** After calibration on 148 projects, the ONTOCOM model came within 30% of actual cost only 46% of the time ([2012 paper](https://www.sciencedirect.com/science/article/abs/pii/S1570826812000753)) [U, abstract excerpt].
- **Completeness is a trap.** Cyc reportedly consumed about 2,000 person-years and $200M ([an opinionated obituary, via this summary](https://mjtsai.com/blog/2025/04/14/obituary-for-cyc)) [U].
- **Hand-maintained catalogues go stale.** This is a common practitioner complaint about Backstage ownership files. I found no survey that measures it.
- **A widely repeated figure is unverified.** "Fewer than 15% of projects pass the pilot stage" reached me only through a [vendor article](https://atlan.com/know/ai-agent/knowledge-graph/enterprise-knowledge-graph-pitfalls/) citing another synthesis [U].

### Governance rules [E]

1. Keep the core and company pack in version control, reviewed like code.
2. Give every definition and alias an owner, a source and a review date.
3. Let LLMs propose changes. Only a person can approve them.
4. Admit a new type only if at least five real questions need it and it cannot be a property of an existing type.
5. Stamp every derived record with the ontology and extractor versions.
6. Remove types that no query uses for a quarter.

## 5. Vocabularies, tools and storage

**Borrow names, not whole vocabularies.** A mapping file can support export later without putting RDF in the core.

| Vocabulary | Useful part | Licence |
|---|---|---|
| [PROV-O](https://www.w3.org/TR/prov-o/) | `wasDerivedFrom`, `wasRevisionOf`, `wasAttributedTo`, `invalidatedAtTime` | W3C document rules; check terms before copying text |
| [W3C ORG](https://www.w3.org/TR/vocab-org/) | `Membership`, a dated link between person, team and role | Same |
| [SKOS](https://www.w3.org/TR/skos-reference/) | Preferred and alternative labels, broader and narrower | Same |
| [schema.org](https://schema.org/docs/terms.html) | General names for people, projects and documents | **CC BY-SA 3.0**; copying definitions may carry share-alike duties |
| [FOAF](http://xmlns.com/foaf/spec/) | Little beyond ORG and schema.org | CC BY 1.0 |
| [Backstage model](https://github.com/backstage/backstage/blob/master/docs/features/software-catalog/well-known-relations.md) | Component, System, Group, `ownedBy`, `dependsOn` | Apache-2.0 |
| [MADR](https://github.com/adr/madr) | Fields for a recorded decision | MIT or CC0 |

**Tool licences**, read from each repository's licence file:

| Tool | Licence | Note |
|---|---|---|
| [Apache AGE](https://github.com/apache/age) | Apache-2.0 | Adds Cypher to Postgres |
| [LadybugDB](https://github.com/LadybugDB/ladybug) | MIT | Carries on the code of [Kuzu](https://github.com/kuzudb/kuzu), which is archived |
| [Neo4j](https://github.com/neo4j/neo4j) | GPL-3.0 | A burden for an embedded default |
| [TypeDB](https://github.com/typedb/typedb) | MPL-2.0 | Schema-first |
| [Memgraph](https://github.com/memgraph/memgraph) | BSL 1.1 or commercial | Not open source |
| [FalkorDB](https://github.com/FalkorDB/FalkorDB) | SSPL, or a GNU Affero option | Poor fit for a permissive project |
| [LinkML](https://github.com/linkml/linkml), [pySHACL](https://github.com/RDFLib/pySHACL) | Apache-2.0 | Schema definition and validation |

**Postgres is enough for this workload.** In one engineer's test on 134,741 facts, Postgres beat Neo4j on neighbourhood lookups: 0.5 against 2.3 ms at two hops, and 43.7 against 171.5 ms at three. Neo4j was 81 to 135 times faster at shortest paths of four to six hops ([benchmark](https://www.pedroalonso.net/blog/graphrag-vs-vector-postgres/)). It is a single blog test with no hardware stated. Our questions need neighbourhoods, not long paths.

**Do not plan around native graph queries in Postgres 19.** They were [reverted in Beta 4](https://www.postgresql.org/about/news/postgresql-19-beta-4-3386/), and the [final release notes](https://www.postgresql.org/docs/19/release-19.html) do not mention them. Older articles still list the feature.

## 6. Query interface for agents

| Interface | Measured reliability | Use here |
|---|---|---|
| **Typed lookups** | 39 of 40, against 34 of 40 for generated Cypher ([2603.15080](https://arxiv.org/abs/2603.15080)) [V]. The authors built the graph, tools and questions | **Default** |
| **Bounded traversal** | No isolated test found. In the Maine study, agent-led traversal hurt smaller models | One tool with a hop limit and allowed edge types |
| **Generated SQL** | Best of four languages in [SM3](https://arxiv.org/abs/2411.05521): 47.1% zero-shot, 2024 models | Later, read-only, for counts and lists |
| **Generated Cypher** | 34.5% in SM3; best zero-shot 61.6% on [CypherBench](https://arxiv.org/abs/2412.18702); 88.5% with correction ([CypherGuard](https://arxiv.org/abs/2610.41755)) [A]; 64.7% on multi-turn sessions ([CypherTurn](https://arxiv.org/abs/2609.36987)) | Not needed |
| **Generated SPARQL** | 3.3% zero-shot in SM3, up to about 30% with five examples | No |
| **Ontology for expansion and routing only** | Removing schema guidance cost 9.3 points on BlendQA and 2.1 to 7.3 on the other sets [A] | **Default alongside lookups** |

**Too many specialised tools can also hurt.** Vercel replaced most of an agent's tools with shell access to well-written semantic files and went from 4 of 5 to 5 of 5 correct ([post](https://vercel.com/blog/we-removed-80-percent-of-our-agents-tools)) [V]. Five queries prove little, but this is a reason to expose about five tools and make the company pack readable as files.

Proposed MCP tools: `search`, `resolve(name)`, `get(entity, as_of)`, `neighbors(entity, edge_types, max_hops=2)` and `history(entity, field)`. Every result carries its source link, dates and the basis for the claim.

## 7. Proposed core ontology

### Entity types

| Type | Filled by | Source |
|---|---|---|
| `Person` | Rules | Slack, Linear and GitHub accounts, joined by email or explicit ID |
| `Team` | Rules | Linear and GitHub teams |
| `Project` | Rules | Linear projects and initiatives |
| `WorkItem` | Rules | Linear and GitHub issues |
| `CodeChange` | Rules | Pull requests and commits |
| `Component` | Rules, then human review | Repositories, CODEOWNERS paths, Backstage files |
| `Document` | Rules | Docs, with versions |
| `Conversation` | Rules | Slack threads, ticket and PR comment threads |
| `Milestone` | Rules | Linear milestones and releases |
| `Customer` | Rules, optional | Linear customers |
| `Term` | LLM drafts, human approves | Aliases, acronyms and definitions |
| `Decision` | **LLM** | A choice, its status and its reasons |
| `OwnershipClaim` | **LLM** | "Lee is picking this up" |
| `OpenQuestion` | **LLM** | An unresolved question or known gap |

`Decision`, `OwnershipClaim` and `OpenQuestion` are *claims*, not facts. They point to raw text and never replace it.

### Relations

| Relation | From, to | Filled by |
|---|---|---|
| `member_of` | Person, Team | Rules |
| `assigned_to` | WorkItem, Person | Rules, dated |
| `led_by` | Project, Person | Rules, dated |
| `code_owned_by` | Component, Person or Team | Rules, from CODEOWNERS |
| `claimed_by` | Project, WorkItem or Component; Person | **LLM**, through OwnershipClaim |
| `part_of` | WorkItem or Milestone, Project | Rules |
| `implements` | CodeChange, WorkItem | Rules |
| `changes` | CodeChange, Component | Rules, from file paths |
| `blocks`, `duplicates` | WorkItem, WorkItem | Rules |
| `discusses` | Conversation or Document; any entity | Rules for links, IDs and linked channels; **LLM** for unlinked mentions |
| `decides_on` | Decision, any entity | **LLM** chooses from resolved candidates |
| `because_of` | Decision, quoted reason | **LLM** |
| `supersedes` | Decision, Decision | **LLM** proposes. Automatic only if explicit in the text |

There is deliberately **no single `owned_by` relation**. Lead, assignee, code owner and claimed owner are different facts and may disagree.

### Fields on every relation and claim

```sql
CREATE TABLE edge (
  id            uuid PRIMARY KEY,
  src_id        uuid NOT NULL,
  rel           text NOT NULL REFERENCES relation_type(name),
  dst_id        uuid NOT NULL,
  valid_from    timestamptz,           -- when it became true in the world
  valid_to      timestamptz,           -- null = no known end
  time_basis    text NOT NULL,         -- source_event | stated | inferred_from_post_time
  recorded_at   timestamptz NOT NULL,  -- when we learned it
  retracted_at  timestamptz,           -- when we stopped believing it
  basis         text NOT NULL,         -- source_field | rule | llm | human
  evidence_ids  uuid[] NOT NULL,       -- source records or message spans
  evidence_quote text,                 -- required when basis = 'llm'
  rule_or_model text NOT NULL,         -- rule name, or model and prompt version
  ontology_ver  text NOT NULL,
  confidence    real                   -- llm only; uncalibrated until tested
);
```

`Decision` also has `statement`, `status` (proposed, decided, superseded, disputed), `decided_by` and `decided_at`.

**Write-time rules**

- Check each relation's allowed source and target types.
- Reject an LLM record if its quote is not in the source verbatim.
- Show a derived record only to users who can read *all* of its evidence.
- Deleting a source retracts everything that depended on it.

**Two findings from Linear's schema** ([source](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql)):

- `Project.slackChannelId` links a project to its Slack channel with no LLM.
- **`ProjectHistory.entries` is an untyped `JSONObject`**, unlike the typed fields on `IssueHistory`. Track 5 treats lead history as free. It is, but only after we inspect that JSON, or record changes ourselves from the day of connection. Verify this in a test workspace.

## 8. Worked example

**Question:** "Why did we delay the billing migration and who owns it now?" All names and data are invented.

| ID | Source | Record |
|---|---|---|
| E1 | Slack, 20 Aug | "We might have to push billing if the tax vendor slips" |
| E2 | Slack, 12 Sep | Dana: "Decision: cutover moves to mid-November. Finance needs October invoices to close on the old system" |
| E3 | Linear, 14 Sep | Target date changed from 30 Sep to 15 Nov |
| E4 | Linear, 20 Oct | Project lead changed from Priya to Sam |
| E5 | Slack, 2 Nov | "Lee is picking up the backfill from Sam" |
| E6 | GitHub | CODEOWNERS for `/services/billing`: `@payments-platform` |

**How it is answered**

1. `resolve("billing migration")` returns the project "Stripe cutover" through an approved alias in the company pack. *Search alone could miss this if the project never uses the word "billing".*
2. `history(project, target_date)` returns E3. This proves a delay happened and when. It says nothing about why.
3. `neighbors(project, [decides_on, discusses])` returns the decision from E2, reached through the linked Slack channel. Its reason is quoted.
4. E1 is stored as `proposed`, so it is not offered as the reason.
5. `get(project)` returns the lead (E4), the code owner (E6) and one ownership claim (E5) as separate facts.

**Answer the agent can give**

> The cutover moved from 30 September to 15 November because Finance needed October invoices to close on the old system (Dana, 12 Sep; date changed in Linear 14 Sep). Sam has been project lead since 20 October. In Slack on 2 November, Lee was said to be taking over the backfill, which covers only part of the project. The payments-platform team owns the billing code.

**What each part contributes**

| Part of the answer | Needs |
|---|---|
| When it moved, who leads, who owns the code | Rules only |
| Finding the project by another name | Company pack |
| Why it moved | Good search over E2 may be enough. The LLM layer helps only if search returns E1 or misses E2 |
| Lee's partial ownership | Search or an LLM claim. A careless extractor would wrongly make Lee the project owner |

**Only the "why" and the informal claim need an LLM**, and strong search might find both. That is what the experiment must measure.

## 9. Experiment arms

These extend track 5's arm B: hybrid search, reranker, dates, and rule-based state, history and link lookups. Use the same model, questions and context budget throughout.

| Arm | Adds | Hypothesis | Falsified if |
|---|---|---|---|
| **B+** (control) | The company pack's facts as plain searchable text, plus a one-page copy in the prompt | Not applicable | Not applicable |
| **O1: core plus verified pack** | Typed core, approved aliases and definitions, five MCP tools, query expansion and routing. No claim extraction | Beats B+ by at least 5 points on cross-source and ownership questions | It does not beat B+. **Keep the facts and drop the machinery** |
| **O2: O1 plus closed claims** | LLM extraction of the three claim types from every document, a verification pass and supersession checks | Beats O1 by at least 10 points on "why" and changed-decision questions, with no more stale answers | Gain below 5 points, stale answers rise, or audited decision precision is below 90% |
| **O3: O2 plus learned extensions** | Open extraction proposes new types; a person approves some; the corpus is re-extracted | Beats O2 by at least 5 points on company-specific questions held out from induction | No held-out gain, or fewer than half of approved types are used by any correct answer |

The thresholds are my judgement. Track 5's sample of 150 decision questions can detect gaps of about 10 points, so the **5-point hypotheses need roughly four times as many questions** or will be inconclusive [E].

**Two diagnostics**

- **Empty ontology:** keep O1's tools but blank the definitions. This separates knowledge from machinery.
- **Hand-corrected claims:** run O2 on a small slice with human-fixed records. If even perfect claims do not help, stop work on extraction.

**Run order:** B against B+, then O1, then hand-corrected O2, then automatic O2, then O3.

### Token cost per 1,000 documents

**Assumptions [E]:** 2,000 tokens per document, as in track 5. Prices are Anthropic [batch rates](https://platform.claude.com/docs/en/about-claude/pricing) per million tokens, input/output: Haiku 5.5 $0.05/$0.25, Sonnet 5.6 $1/$5, Opus 5.6 $2/$10. Embeddings and query-time tokens are excluded.

**O1: draft the company pack**

- Input: 1,000 x (2,000 text + 500 prompt) = 2.5M
- Output: 1,000 x 50 = 0.05M
- This is a one-off over a sample, not a cost on every document. Ingestion itself uses no LLM.

**O2: three passes, no filtering**

| Pass | Input | Output |
|---|---|---|
| Extract | 1,000 x (2,000 text + 1,500 schema and prompt + 500 candidates) = 4.0M | 1,000 x 400 = 0.40M |
| Verify | 1,000 x (2,000 + 1,500 + 400) = 3.9M | 1,000 x 150 = 0.15M |
| Supersession | 500 claims x 3,000 = 1.5M | 500 x 150 = 0.075M |
| **Total** | **9.4M** | **0.625M** |

**O3: O2 plus induction**

| Addition | Input | Output |
|---|---|---|
| Open extraction | 1,000 x 3,000 = 3.0M | 1,000 x 500 = 0.50M |
| Define 60 candidate types | 60 x 5,000 = 0.3M | 60 x 400 = 0.024M |
| Larger schema in two passes | 2 x 1,000 x 1,000 = 2.0M | 0.20M |
| **Total with O2** | **14.7M** | **1.349M** |

| Arm | Haiku 5.5 | Sonnet 5.6 | Opus 5.6 |
|---|---|---|---|
| O1, one-off | $0.14 | $2.75 | $5.50 |
| O2 | $0.63 | $12.53 | $25.05 |
| O3 | $1.07 | $21.45 | $42.89 |
| O3, each later schema change (11.4M in, 0.825M out) | $0.78 | $15.53 | $31.05 |

**Slack threads are shorter.** At 800 tokens per thread and 0.2 claims each, O2 needs 6.1M input and 0.33M output per 1,000 threads: $0.39, $7.75 or $15.50.

**O2 on track 5's full corpus** (200k threads plus 50k documents) needs 1,690M input and 97M output: **about $109, $2,176 or $4,353**. For the quality-first run, use the strongest model without a filter. Then test cheaper models and filters against it.

**Human time will probably cost more than tokens.** Reviewing a 200-entry pack at three minutes each takes about 10 hours, plus upkeep [E].

## 10. The strongest case against an ontology here

1. **The facts do the work, not the ontology.** A glossary page and an alias list may capture most of the gain. The one study that equalised knowledge found no accuracy lead for the layer's tools.
2. **Our sources are already typed.** Linear and GitHub supply assignees, states, dates and links. An ontology mostly renames them, and capable agents can explore source structure themselves.
3. **The valuable part is the unreliable part.** "Why" lives in chat. The only chat-specific decision result I found is an F1 of 0.27, on old models.
4. **Bad structure is worse than none.** Agents trust typed answers. A wrong `supersedes` link hides the right message, whereas a poor search result can still be followed by a good one.
5. **Finding evidence is the larger problem.** Track 5 cites a reader scoring 96.2 when given the right evidence, against 37.3 for a reranked search pipeline and 45.9 for the best system. Better retrieval may pay more than better structure.
6. **Someone must maintain it.** A self-hosting team may have no ontology owner. An unmaintained pack becomes a confident source of stale definitions.
7. **Better models shrink the advantage.** On dbt's benchmark, plain text-to-SQL doubled from 32.7% to 64.5% in under three years with no ontology.

**My view:** points 1 and 4 are the most serious. They justify the B+ control, the ban on automatic overwriting, and shipping O1 before any claim extraction. They do not justify skipping the test, because the largest measured gains came on cross-source joins, which is the kind of question our users ask.

## 11. Open items

- **No in-domain evidence.** Every positive result comes from analytics, science, policy or encyclopaedic data.
- **Decision extraction with current models** needs its own audit. Track 5's 200-thread audit fits, but at 0.9% prevalence a random sample will hold few decisions. Oversample likely threads and report the sampling.
- **Linear project history:** inspect the JSON before relying on past leads and target dates.
- **Vocabulary licences:** confirm W3C terms and schema.org share-alike duties before copying any definitions.
- **Blocked pages:** Noy et al. returned 403 and the 2006 ONTOCOM paper returned 503.
