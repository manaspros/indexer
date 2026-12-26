# Landscape: how existing products work, and where the open-source gap is

Checked 2026-12-26. Repo facts come from cloned source, licence files and the GitHub API on that date.

Evidence tags:

- **[code]**: read in the repo
- **[doc]**: official documentation or terms
- **[vendor]**: a claim by the company that benefits from it
- **[secondary]**: press or a third-party write-up
- **[unverified]**: could not be confirmed

## 1. Conclusions

1. **"Open-source, self-hosted Glean for agents" is already taken as a position.** Onyx's README calls it "the context layer powered by all your apps". PipesHub's says "an open-source context layer for AI agents". Both are very active and ship MCP servers. We need a narrower claim.

2. **The clearest gap is permission sync under a permissive licence, and it widened this month.**
   - Onyx keeps permission sync in its paid `ee/` code.
   - PipesHub added an Enterprise License on 2026-12-01 and began moving permission reading into `ee/` on 2026-12-06. Production use now needs a key.
   - Without a key, a PipesHub company-wide connector is readable only by the person who created it.

3. **The gap is not empty.** [Omni](https://github.com/getomnico/omni) (Apache-2.0, 843 stars) syncs permissions in open code on one Postgres. Its access control is coarse in places, one person wrote most of it, and I found no MCP server exposing its index. It is the closest thing to what we would build.

4. **PipesHub v1.3.0 (2026-11-22) is a legitimate fork point.** It is Apache-2.0, has no `ee` directory, and includes Slack, Linear and GitHub permission code. Evaluate that and Omni before writing connectors.

5. **Slack should be designed as live search first.** Glean's current Slack connector does not index message content; it queries Slack live. Slack's terms bar third-party apps from bulk export. A customer's own internal app is treated differently, but a paid tier on our side may change that.

6. **An index probably beats per-app MCP search for multi-source questions, but all the evidence is from vendors.** The benefit shrinks with stronger models: in PipesHub's test Opus gained 8 points, against about 25 for Haiku and Sonnet.

7. **Answer quality alone is a weak differentiator.** The top EnterpriseRAG-Bench score is 98.36. That benchmark has no question category for permissions, revocation or freshness, and I found no public benchmark that does.

8. **The best argument is against building a new platform at all** (section 6). The defensible version is small: an open permission and identity layer, a public leak test suite, and an agent interface, reusing everything else.

## 2. Glean

### Architecture

| Part | What is known | Evidence |
|---|---|---|
| Core stack | Connectors, crawlers, data normalisation, permission-aware indexes, knowledge graphs, and a ranking engine | [vendor] [Glean on federated vs indexed](https://www.glean.com/blog/federated-indexed-enterprise-ai) |
| Permissions | Enforced at query time. Connectors supply document ACLs plus users, groups and memberships. Docs say not to flatten groups into user lists, because flattened ACLs go stale | [doc] [Indexing SDK permissions](https://developers.glean.com/libraries/indexing-sdk/permissions) |
| Permission model | Supports group intersections (user must be in every listed group), not only unions | [doc] same page |
| Crawling | Drive has separate full and incremental identity crawls, and pulls the Drive activity report | [doc] [Drive connector](https://docs.glean.com/connectors/native/gdrive/about) |
| Knowledge graph | Entities and typed edges with timestamps, access control, confidence and provenance. "Thousands of edges" added with LLM help | [vendor] [Knowledge graph post](https://www.glean.com/blog/knowledge-graph-agentic-engine) |
| Enterprise Graph | Projects, people, customers, products; built by ML inside each single-tenant environment | [vendor] [Enterprise Graph](https://www.glean.com/enterprise-context/enterprise-graph) |
| Personal graph | Individual actions clustered into subtasks, tasks and themes using LLMs. Glean admits that inferring intent is hard | [vendor] [Knowledge graph post](https://www.glean.com/blog/knowledge-graph-agentic-engine), [Personal graph](https://www.glean.com/enterprise-context/personal-graph) |

Glean describes access control on graph edges, not just documents. If we derive facts from documents, each fact needs the permissions of its sources.

### Search and ranking

- Hybrid lexical and semantic search with per-app handling. Comments decay faster than documents, and title-less Slack messages need custom logic. [vendor] ([source](https://www.glean.com/blog/federated-indexed-enterprise-ai))
- Named ranking inputs include author authority, document links, popularity and collaboration signals. Glean mentions cold-start training on public and synthetic data, and self-tuning ranking models. [vendor] (same source, and the [Cowork benchmark](https://www.glean.com/blog/cowork-mcp-eval)). Weights are not published.
- **Per-customer embeddings.** A Glean engineer's 2025 talk describes continued pre-training of BERT-style models on the company corpus, then contrastive pairs from titles and bodies, co-access and synthetic questions, retrained monthly. He cited about 20% better search after six months. [secondary, reporting a vendor claim] ([talk notes 1](https://jxnl.co/writing/2025/03/06/fine-tuning-embedding-models-for-enterprise-rag-lessons-from-glean/), [talk notes 2](https://jxnl.co/writing/2025/09/11/why-glean-builds-custom-embedding-models-for-every-customer/))
- The same talk says basic signals such as recency and exact match handle an estimated 60-70% of enterprise queries. That supports starting without fine-tuning.
- Whether the 2025 embedding pipeline is still in production is [unverified].

### Agent interface

- MCP servers can expose Search, Chat, Read Document, Code Search, People, agents-as-tools, and proxied third-party MCP servers. [doc] ([MCP overview](https://docs.glean.com/administration/platform/mcp/about))
- Glean recommends discovering tools on demand rather than loading the whole catalogue into the client. It also warns that MCP tool definitions can change in any release, and points stable integrations to REST. [doc] (same page)
- Sign-in uses OAuth per person, so an agent acts with that person's access. [doc] ([Remote MCP guide](https://developers.glean.com/guides/mcp/))

### Slack is now live search, not an index

Glean's Slack Real Time Search connector "does not crawl or index Slack message content". It stores users, channels and memberships, and calls Slack's search on each query. The same page describes the older Discovery API as deprecated. [doc] ([Slack RTS connector](https://docs.glean.com/connectors/native/slack/setup/slack-rts-connector))

So the leading advocate of indexing uses federated search for Slack. A search summary of other Glean docs says all Slack customers must migrate; I could not open those pages, so the scope and dates are [unverified].

### Published evaluations: index vs MCP

| Test | Setup | Result | Caveat |
|---|---|---|---|
| [Glean, May 2026](https://www.glean.com/blog/cowork-mcp-eval) | About 175 queries, Claude Cowork with Sonnet 4.6, Glean MCP vs off-the-shelf MCP servers | Glean preferred about 2.5x as often; the others used about 30% more tokens. Win rate 66% on simple tasks, 73% on complex ones | Vendor-run. Some rival servers hit execution errors, so tool reliability is mixed in with index quality. I saw no released dataset |
| [PipesHub, Oct 2026](https://pipeshub.com/blog/do-ai-agents-need-a-company-index) | 100 questions, 2 runs, same agent, its own index vs official connectors | Facts found: Haiku 55 to 80%, Sonnet 65 to 89%, Opus 85 to 92%. 27-45% faster, 27-32% cheaper | Vendor-run on its own small company's data, not public. Opus tied on summaries, and was about even on "what changed" questions |

I found no independent replication of either.

### Patents

Glean holds patents on permission-aware search with user-suggested results, verification and activity tracking. [secondary] ([Justia listing](https://patents.justia.com/assignee/glean-technologies-inc)) I saw this only through search results and did not read any claims. **Get a freedom-to-operate check before copying its ranking or verification features.**

## 3. Open-source competitors

### Summary

"Commits" is the default-branch count since 2026-09-27, from the GitHub API.

| Project | Licence | Permission sync | Storage and retrieval | Agent interface | Activity |
|---|---|---|---|---|---|
| [Onyx](https://github.com/onyx-dot-app/onyx) | MIT outside `ee/`; paid licence inside | **Paid** | OpenSearch, Postgres, Redis, model servers | MCP with OAuth, API | 33.9k stars, 3,054 commits, v6.0.1 on 12-24 |
| [PipesHub](https://github.com/pipeshub-ai/pipeshub-ai) | Apache-2.0 outside `ee/`; paid licence inside | **Paid since Dec 2026** | Qdrant, Neo4j or ArangoDB, Kafka or Redis, others | MCP, three SDKs | 4.2k stars, 5,223 commits, v1.3.0 on 11-22 |
| [Omni](https://github.com/getomnico/omni) | Apache-2.0 | **Open**, coarse in places | ParadeDB (BM25 + pgvector) and Redis | REST search and API keys; no MCP server found | 843 stars, 146 commits, v0.2.1 on 12-17 |
| [RAGFlow](https://github.com/infiniflow/ragflow) | Apache-2.0; separate enterprise build | None seen for source ACLs | Elasticsearch or Infinity | MCP, API | 95.9k stars, 2,423 commits, v1.1.0 on 12-07 |
| [WeKnora](https://github.com/Tencent/WeKnora) | MIT plus third-party terms | Workspace roles; source ACL sync not seen | Not examined | Built-in MCP server | 40.1k stars, pushed 12-26 |
| [Airweave](https://github.com/airweave-ai/airweave) | MIT | SharePoint only | Vespa | MCP, API, SDKs | **Archived**, last push 2026-06-05 |
| [SurfSense](https://github.com/MODSetter/SurfSense) | Apache-2.0 | Not applicable | Local desktop index | MCP plugins | 17.6k stars; now a desktop document app |
| [Khoj](https://github.com/khoj-ai/khoj) | AGPL-3.0 | Not applicable | Not examined | Agents, MCP client | **Maintenance mode** |
| Dust | Previously MIT [secondary] | [unverified] | [unverified] | [unverified] | Repo now returns 404 |

### Onyx

- **Licence.** The [root licence](https://github.com/onyx-dot-app/onyx/blob/main/LICENSE) makes everything outside three `ee` directories MIT. The [`ee` licence](https://github.com/onyx-dot-app/onyx/blob/main/backend/ee/LICENSE) allows production use only with a paid licence for the right number of seats. [code]
- **What is paid.** All external permission code sits in [`backend/ee/onyx/external_permissions`](https://github.com/onyx-dot-app/onyx/tree/main/backend/ee/onyx/external_permissions): 22 sources including Slack, GitHub, Linear, Jira, Confluence, Google Drive, SharePoint and Teams. There is no Notion directory. [code] [Its docs](https://docs.onyx.app/admins/getting_started/enterprise_edition) also list user groups, SCIM, custom roles and query history as Enterprise. One SSO provider is free. [doc]
- **Fully MIT mirror.** [onyx-foss](https://github.com/onyx-dot-app/onyx-foss) is synced automatically and is safer to borrow from than the main repo. I did not audit its contents.
- **Connectors.** About 60 connector modules in the MIT tree. [code]
- **Agent interface.** MCP tools for indexed search, metadata queries, web search, opening URLs and running skills. [code] ([MCP server](https://github.com/onyx-dot-app/onyx/tree/main/backend/onyx/mcp_server))
- **Ownership.** [Onyx announced on 2026-10-21 that it is joining Zoom](https://onyx.app/blog/onyx-joins-zoom), and says it stays standalone and open source. That is a promise, not a guarantee, and gives vendor-neutral buyers a reason to look elsewhere.

### PipesHub

- **Licence change.** The enterprise licence was [added 2026-12-01](https://github.com/pipeshub-ai/pipeshub-ai/commits/main/backend/python/app/ee/LICENSE). Permission code for [SharePoint, Jira, Confluence, Dropbox and Drive moved](https://github.com/pipeshub-ai/pipeshub-ai/commits/main/backend/python/app/ee/permission_sync) from 2026-12-06. The folder now covers about 25 sources, including Slack, Linear, GitHub and Notion. [code]
- **Effect without a key.** Content still syncs, but the connector is limited to its creator. [code] ([connector design doc](https://github.com/pipeshub-ai/pipeshub-ai/blob/main/docs/connectors/02-low-level-design.md))
- **Pricing.** The README describes a self-serve Business key covering permission sync and SAML, and a separate Enterprise build with SCIM, OIDC, audit logs and group permissions. [doc]
- **Fork point.** [v1.3.0](https://github.com/pipeshub-ai/pipeshub-ai/tree/v1.3.0) has an Apache-2.0 root licence, no `ee` directories and no file mentioning the Enterprise License. Its Slack connector already handled channel members, user groups and workspace roles. [code] Fixes made since then to enterprise files cannot be copied.
- **Weight.** It can need a graph database, a vector database and a message broker. That is a lot for a small team to run.

### Omni

The closest existing project to our goal, and the main one to test.

- One Postgres (ParadeDB) holds full text, vectors and application data. Rust search and indexing, Python agent, one container per connector. [code] ([README](https://github.com/getomnico/omni))
- Permissions are applied inside the search query. Documents carry users, groups and a public flag, and group membership syncs separately. [code]
- Limits seen in connector code [code]:

| Source | Behaviour | Consequence |
|---|---|---|
| Slack | Access follows channel membership, including for public channels | Safe, but people miss public channels they have not joined |
| Linear | Access follows team membership | Safe, but hides non-private teams from non-members |
| GitHub | Private repos need each collaborator's public GitHub email | Safe, but anyone without a public email loses access |
| Notion | Every page is granted to the whole workspace | **Can expose restricted pages** if the integration can read them |

- MCP code exists for using other servers. I found none serving Omni's own index.
- One contributor has 1,074 commits; the next has 52.
- [AGENTS.md](https://github.com/getomnico/omni/blob/master/AGENTS.md) reserves SSO, SCIM, audit export, advanced roles and per-group source visibility for a commercial edition. Source permission sync is not on that list.

### Others

- **RAGFlow** has strong document parsing and many connectors (Slack, GitHub, Notion, Jira, Drive; I saw no Linear). Its Slack connector showed no ACL capture. It scored 50.24 on EnterpriseRAG-Bench. Use it for parsing ideas, not as a base.
- **Airweave** is a warning and a parts bin. It had the same agent-retrieval pitch, 6.5k stars and MIT code, and is now archived. [GitHub's banner reportedly dates this to 2026-08-29](https://github.com/airweave-ai/airweave); the reason is [unverified]. Only its SharePoint sources declare access-control support. [code]
- **Dust**: the repo and API both returned 404 on 2026-12-26. Whether it went private, moved or was deleted is [unverified].
- **[GBrain](https://github.com/garrytan/gbrain)** (MIT, 34.7k stars) is agent memory over Markdown rather than company search. Its handling of superseded decisions is worth studying. Its [own benchmark](https://github.com/garrytan/gbrain) reports 18 of 36 tasks correct with keyword search and 34 of 36 when outdated records are marked and followed. [vendor]

### EnterpriseRAG-Bench

[The benchmark](https://github.com/onyx-dot-app/EnterpriseRAG-Bench) has about 500,000 synthetic documents across nine sources and 500 questions. Onyx publishes it and leaves itself off the ranking. Submitters must give a reproduction guide or a test endpoint. [Leaderboard](https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard) on 2026-12-26:

| System | Overall |
|---|---|
| codos.ai (top) | 98.36 |
| PipesHub | 93.24 |
| Unblocked | 88.53 |
| Bash agent with GPT-5.4 | 52.63 |
| BM25 with GPT-5.4, one shot | 50.60 |
| RAGFlow | 50.24 |
| Vector only with GPT-5.4, one shot | 37.72 |

Two uses for us. BM25 beat plain vector search, so lexical search is not optional. It is also a free regression test, although a synthetic company says little about real data.

## 4. Commercial context layers

| Product | Approach | Relevance |
|---|---|---|
| [Unblocked](https://getunblocked.com/context-engine/) | Engineering context over code, PRs, chat, tickets and docs. One research tool returns a cited synthesis. Weighs conflicting sources and reconciles identities across tools | Closest to our Slack, Linear and GitHub starting point. Claims 62% lower cost [vendor] |
| [Hyperspell](https://www.hyperspell.com/) | 50+ connectors, a context graph shown to agents as a filesystem, "permissions inherited automatically" | Closest agent-first pitch. Permission claim [unverified] |
| [Supermemory](https://supermemory.ai/docs/connectors/overview) | Memory API. Connectors: Drive, Gmail, Notion, OneDrive, GitHub, Granola, web | No Slack or Linear in the connector docs |
| [Atlan](https://atlan.com/context-lakehouse/) | Context over data assets, definitions and lineage, plus knowledge agents that draft terms and rules from Confluence, GitHub and files | Mostly data context, so more adjacent than direct |
| [Notion AI connectors](https://www.notion.com/help/notion-ai-connectors) | Ingests connected apps, up to 36 hours for setup. Mostly Business and Enterprise plans | Enough for companies already on Notion |
| [Slack Real-time Search](https://docs.slack.dev/apis/web-api/real-time-search-api) | Live keyword and semantic search for Marketplace and internal apps | A source we call, and a platform that controls our access |
| [Microsoft 365 Copilot](https://learn.microsoft.com/en-us/microsoft-365/copilot/connectors/federated-connectors-overview) | Offers both synced (indexed) and federated (MCP) connectors | The largest vendor chose a hybrid |
| [OpenAI company knowledge](https://help.openai.com/en/articles/12628342-company-knowledge-in-chatgpt-business-enterprise-and-edu) | Now a plugin that searches connected apps, including custom MCP servers, with each user's access | A distribution channel for us, and "good enough" for many buyers |
| [Sarvam knowledge fabric](https://sarvam.ai/blogs/knowledge-fabric-enterprise-agents) | Compiles documents into a navigable tree plus a domain ontology, served over MCP. Can run air-gapped | See below |

Sarvam reports 84.2% of rubric criteria met against 55.1% for agentic RAG on Harvey's LAB benchmark, at lower cost. On a second benchmark, accuracy was about equal with 64% fewer tokens. [vendor] It says experts must review each domain ontology, which is a real adoption cost.

### Who is "Servan"?

I found no product with that exact name. Candidates:

| Candidate | Fit | Confidence |
|---|---|---|
| **Sarvam AI** | Very close in sound. Its [October 2026 post](https://sarvam.ai/blogs/knowledge-fabric-enterprise-agents) describes a knowledge layer for enterprise agents over MCP | Medium, about 55% |
| **[Savant](https://www.ycombinator.com/companies/savant)** | YC "company brain" serving employees and agents. Best product match, weaker sound match | Low to medium, about 20% |
| **[Serval](https://www.serval.com/)** | Very close in sound, but it automates IT service requests | Low to medium, about 15% |
| Something else | | About 10% |

These percentages are judgement, not measurement. Ask the user; a link would settle it.

## 5. Where to differentiate, and what to reuse

### Worth building

1. **Permission sync that stays open.** Put source ACLs, group sync, identity matching and revocation in the permissive core, and commit to that publicly. Onyx and PipesHub both charge for it, so it would cost them revenue to match. Omni could match it.
2. **A public permission test suite.** Test private channels, removed users, nested groups, guests, moved documents, and facts derived from several sources. Report leaks, missed results and time to revoke. I found no public benchmark for this, though my search was not exhaustive.
3. **A per-source choice between index and live search.** Slack live, GitHub and Linear indexed, one interface over both. Glean and Microsoft already mix the two, so this is needed for parity more than novelty.
4. **Current-versus-outdated answers.** Return what was decided, when, by whom, and what replaced it. Unblocked and GBrain do versions of this. I did not see it as a core feature in Onyx, PipesHub or Omni, but I did not check exhaustively.
5. **Easy to run.** One Postgres and a few services. Omni already does this, so it is not unique.

### Not differentiators

Connector count, chat UI, hybrid search, "has an MCP server", a generic knowledge graph, and benchmark rank.

### Reuse

| Need | Reuse | Watch for |
|---|---|---|
| Whole base | Omni, or PipesHub v1.3.0 | Omni: small team, Notion exposure. PipesHub: heavy stack, frozen fork |
| Connector logic | onyx-foss (MIT), Omni (Apache-2.0), Airweave (MIT, unmaintained) | Never copy from Onyx or PipesHub `ee` folders |
| Search | Postgres with BM25 and pgvector; [Vespa](https://github.com/vespa-engine/vespa) (Apache-2.0) if scale demands it | [ParadeDB is AGPL-3.0](https://github.com/paradedb/paradedb/blob/main/LICENSE), which some companies ban. Omni depends on it |
| Permission checks | [OpenFGA](https://github.com/openfga/openfga) (Apache-2.0) as an option | May be more than v1 needs |
| Auth and sync plumbing | [Nango](https://github.com/NangoHQ/nango) or [Airbyte](https://github.com/airbytehq/airbyte) | Both root licences are Elastic License 2.0: no offering them as a managed service. Not permissive |
| Time-aware facts | [Graphiti](https://github.com/getzep/graphiti) (Apache-2.0) | Permissions on derived facts would be ours to add |
| Quality regression | EnterpriseRAG-Bench (MIT) | No permission coverage |

### Slack constraint

From the [Slack API terms](https://slack.com/terms-of-service/api), effective 2025-10-10 [doc]:

- Apps offered to other organisations may not bulk export message and file data without a further agreement.
- Third-party apps using the Real-Time Search API may not build persistent copies, indexes or long-term stores.
- "Commercially Distribute" is defined broadly. It covers freemium products, free apps connected to paid ones, and giving customers an app template. It requires a separate agreement, usually via the Marketplace.

[Rate limits](https://docs.slack.dev/changelog/2025/05/29/rate-limit-changes-for-non-marketplace-apps) for commercially distributed non-Marketplace apps are 1 request a minute and 15 messages for channel history. Internal customer-built apps are exempt. [doc]

My reading, not legal advice: a company that self-hosts and creates its own internal Slack app has the most room to index. If we ship an app template and also sell a paid tier, we may fall under commercial distribution. **Get a lawyer's view before promising Slack indexing.**

## 6. The strongest argument against building this

1. **It exists twice, with far more people behind it.** Onyx and PipesHub made thousands of commits in the last quarter. A third general platform starts years behind on connectors, which break constantly.
2. **For many companies the free option is enough.** Claude and ChatGPT connect to Slack, Linear and GitHub with each user's own login. The source app enforces permissions, so there is no index to leak and nothing to host. [Linear](https://linear.app/docs/mcp) runs its own MCP server, for example.
3. **The accuracy gap is closing.** Opus gained only 8 points from an index in a test run by an index vendor. The remaining case is cost and speed, which better models and cheaper tokens also erode.
4. **Source platforms control the supply.** Slack has already pushed Glean to live search. Others could follow.
5. **The gap we found is a business-model gap.** Onyx and PipesHub charge for permission sync because it is costly to maintain and buyers pay for it. If we give it away, we carry that cost without the revenue. Airweave had good code and stars and is archived.
6. **A permission mistake is severe.** One leaked HR document can end a deployment, and a self-hosted project cannot see or patch that quickly.

**What survives this:** companies that must self-host, need many people sharing one index, and will not pay per seat for permission sync. That group is real, since Onyx and PipesHub sell to it, but I have no data on its size.

### Suggested test before committing

Run Omni and PipesHub v1.3.0 on real Slack, Linear and GitHub data for about 50 real questions, against Claude with the official MCP servers. Then:

- If official MCP servers are close on correctness and cost, do not build an index. Build the test suite or the decision layer on top.
- If Omni is close, contribute there or fork it.
- Build new only if both fail for reasons that cannot be fixed upstream.

## 7. What I could not verify

- Any independent test of index vs federated search. Every result found was from a vendor.
- Glean's current ranking weights, embedding pipeline, patent claims, and full Slack migration scope.
- Why Airweave was archived, and what happened to Dust's repo.
- How well any product's permission sync works in practice. I read code and docs; I ran nothing.
- Hyperspell's and Unblocked's permission handling beyond their own pages.
- Real minimum hardware for Onyx, PipesHub or Omni.
