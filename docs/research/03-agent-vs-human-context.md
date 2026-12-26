# Agent context and human context: is the difference real?

> Corrected 2026-12-26 after an independent source check. Remaining caveats: [papers/claim-audit.md](papers/claim-audit.md).

Research track 3, 2026-12-26.

Labels used throughout:

- **[E]** is evidence: a source reports it. The link is next to the claim.
- **[D]** is our design inference. It may follow from evidence, but nobody has tested it for this product.

## 1. Conclusions

**The thesis is partly supported. Agents and people need different interfaces over the same facts. We found no evidence that they need different facts, and several findings argue against splitting the store.**

1. **Interface differences are real. [E]** In SWE-agent's ablation, a search tool that stepped through results one at a time, as a person would, solved 12.0% of tasks. Having only shell commands solved 15.7%, and a summarised result list solved 18.0% ([SWE-agent](https://arxiv.org/html/2405.15793v3)). This is suggestive: it compares two agent interfaces, not agents with people, and covers coding with a 2024 model.
2. **"Agents act, humans understand" is the wrong dividing line. [D]** People also do quick lookups, and agents also need the reasons behind a decision. The task matters as well as the reader. The clearest human-specific need is to build and check their own understanding.
3. **The shared part is larger than the thesis suggests. [D]** Both readers need current facts, dates, sources, visible conflicts, and an honest "not found". These belong in the shared store.
4. **For an agent, resolving what is current matters more than retrieving more. [E]** On a benchmark of changing workplace records, the best overall model scored 56.1% on temporal conflicts even with 50 retrieved records ([MMEnterprise-Bench](https://arxiv.org/html/2610.27911)).
5. **For a person, a good answer can still produce poor understanding. [E]** Across seven experiments, people who learned from LLM summaries developed shallower knowledge than people who used web links, even when the facts were the same ([study summary](https://www.eurekalert.org/news-releases/1103235), [paper](https://academic.oup.com/pnasnexus/article-lookup/doi/10.1093/pnasnexus/pgaf316)).

**Recommendation. [D]** Build one store of dated, sourced claims with two projections. Ship the agent projection first as four read-only MCP tools: `search_context`, `get_entity`, `get_history` and `read_source`. Do not build a separate "agent knowledge base". Before investing in a second projection, run the crossover test in section 7, which could disprove the thesis.

## 2. What makes context good for agents

### Volume and relevance

- **[E]** All 18 models in Chroma's July 2025 study got worse as input grew. One distractor hurt, and four hurt more. On LongMemEval, every model did better with about 300 focused tokens than with about 113,000 ([Chroma](https://www.trychroma.com/research/context-rot)).
- **[E, against "less is always better"]** On MMEnterprise-Bench, moving from 10 to 50 records raised GPT-5.6 Sol from 52.6% to 68.0%. The smallest models barely changed. Going to 100 raised recall but did not consistently raise accuracy ([paper](https://arxiv.org/html/2610.27911)).
- **[D]** Make the budget a parameter with a small default. Do not hard-code a universal "best" size.

### Progressive disclosure and just-in-time retrieval

- **[E, vendor guidance]** Anthropic recommends holding light identifiers and loading content when needed, often combined with some context loaded up front ([context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)).
- **[E, against always-on context]** LLM-generated repository context files did not significantly change task success and raised cost by about 20%. When other documentation was removed, they helped by about 2.7% ([AGENTS.md study](https://arxiv.org/html/2602.11988)). One reading is that context helps when it adds something the agent cannot already find.
- **[E]** On a synthetic corpus of about 500,000 company documents, BM25 got 68.8% correct, a shell-using agent 60.6%, and vector search 51.4%. The agent was more complete (61.1% against 56.0% for BM25) and returned fewer irrelevant documents ([EnterpriseRAG-Bench](https://arxiv.org/html/2605.05253)).
- **[D]** Start with strong lexical search plus agent-driven follow-up. This one synthetic benchmark argues against vector-only retrieval as the default; confirm it on our own data.

### MCP tool design

| Topic | Evidence | Design consequence [D] |
|---|---|---|
| Number of tools | GitHub cut Copilot's default tools from 40 to 13 and, with new routing, gained 2–5 points on benchmarks ([GitHub](https://github.blog/ai-and-ml/github-copilot/how-were-making-github-copilot-smarter-with-fewer-tools/)). Anthropic says tool search becomes useful at about 10 tools or 10K tokens of definitions ([advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use)). | Ship four tools. |
| Limits of "fewer is better" | A fixed list of five tools beat an adaptive list end to end, 73.3% to 71.7% ([study](https://arxiv.org/abs/2605.24660), Table 1). The adaptive list led (93.1% to 87.1%) only when the right tool was shown, so hiding the right tool costs accuracy. | Count matters less than overlap and coverage. |
| Descriptions | Improved descriptions raised task success by a median 5.85 points, but added 67% more steps and made 16.67% of cases worse ([856-tool study](https://arxiv.org/html/2602.14878)). | Test descriptions as code. Keep them short, and state when not to use the tool. |
| IDs and names | Anthropic reports better retrieval precision when opaque UUIDs become meaningful names or simple indexes. It gives no figure ([writing tools](https://www.anthropic.com/engineering/writing-tools-for-agents)). | Return a readable name and a short stable `ref`. |
| Response size | In one Slack example, a concise response took 72 tokens and a detailed one 206. Claude Code caps tool responses at 25,000 tokens by default ([same post](https://www.anthropic.com/engineering/writing-tools-for-agents)). | Offer `detail: concise \| full`, pagination, and a token budget. |
| Errors | The MCP spec says tool execution errors should carry feedback a model can act on ([MCP 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)). | Say what failed and give a valid next call. |
| State | The current MCP spec has no protocol-level session. State must travel as explicit handles ([same page](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)). | Cursors and refs are explicit, and access is checked on every call. |

### Freshness, conflict and provenance

- **[E]** Outdated documents flipped 30–37% of answers that two models had right without retrieval. Told to follow the document, they flipped on 66–75%. When told when the old evidence stopped applying, larger models switched to the correct answer almost perfectly ([stale-document poisoning](https://arxiv.org/abs/2609.31342)).
- **[E]** Metadata helped more capable models resolve stale values. The two smallest models recovered only when the conflict was resolved before they saw it ([Memory Trust Gap, workshop paper](https://neurips.cc/virtual/2026/169586)).
- **[E]** Conflict detectors could tell that two memories disagreed, but not which was invalid (about 0.50–0.52, or chance). A version-aware control with explicit provenance scored 0.968–1.000 ([Detection Is Not Resolution](https://neurips.cc/virtual/2026/179428)).
- **[D]** A `last_modified` date is not enough. Store when a fact was true, when it was recorded, and what replaced it. Resolve it on the server when a clear rule applies, and expose the conflict when none does.

### Abstention

- **[E]** Models often answer wrongly instead of abstaining when context is insufficient. A signal for whether the context is sufficient improved accuracy among answered questions by 2–10% ([Sufficient Context](https://arxiv.org/abs/2411.06037v3)).
- **[E]** Agents may recognise that information is missing and still invent a value. They also collapse conflicts to one source. The best model recovered 70.4% of facts but fully passed only 24.7% of attempts ([EnterpriseFact, workshop paper](https://neurips.cc/virtual/2026/160036)).
- **[E, mixed]** All three systems scored 100% on EnterpriseRAG-Bench's "info not found" questions ([paper](https://arxiv.org/html/2605.05253)). Abstention difficulty depends heavily on the test.
- **[D]** Return what was searched, how fresh it was, and which parts of the question remain unanswered. Never return a bare empty list.

### Prompt injection

- **[E]** In a public competition with 272,000 attempts, all 13 frontier models were vulnerable to indirect injection. Success ranged from 0.5% to 8.5% by model ([study](https://arxiv.org/abs/2603.15714)). A context layer raises exposure because anyone who can post in a connected source can place text in front of an agent.
- **[D]** Keep the server read-only, enforce source permissions on every query, and mark authorship and external origin. Never copy retrieved text into fields that look like server instructions. Labelling text as untrusted is useful metadata, not a sufficient defence. The client must still gate actions such as sending messages or changing code.

## 3. What makes context good for people

- **Sensemaking is a loop. [E, older foundation]** Pirolli and Card describe one loop for gathering evidence and another for building a schema and a story from it ([2005 citation](https://bibbase.org/network/publication/pirolli-card-thesensemakingprocessandleveragepointsforanalysttechnologyasidentifiedthroughcognitivetaskanalysis-2005), [summary](https://vislab-ccom.unh.edu/VTDP_web_pages/VTDP_Sensemaking.html)). A finished answer skips much of the second loop.
- **People follow cues. [E, practitioner research]** Links should say what the reader will find ([NN/g](https://www.nngroup.com/articles/information-foraging-leave-site/)). AI answers can hide that trail ([NN/g diary study](https://www.nngroup.com/articles/generative-ai-diary/)).
- **People often look for people. [E, one company]** People searches made up 59.5% of logged queries in a biotech firm's enterprise search, both to locate experts and to explore complex subjects ([Information Research](https://informationr.net/infres/article/view/848)).
- **Chat is hard to reconstruct later. [E]** Interviews and studies behind Tilda found that people who missed a chat struggle to make sense of it. Teams used shared tags and summaries to catch up ([Zhang and Cranshaw, 2018](https://homes.cs.washington.edu/~axz/tilda.html)).
- **Citations raise trust even when they are random. [E]** In one experiment, people checked 9.77% of answers that had citations ([Citations and Trust](https://arxiv.org/html/2501.01303v1)). Pew found that people clicked a source inside Google's AI summary on 1% of visits to pages with one ([Pew](https://www.pewresearch.org/short-reads/2025/07/22/google-users-are-less-likely-to-click-on-links-when-an-ai-summary-appears-in-the-results/)).
- **Good sources and visible inconsistencies help. [E]** In a preregistered study (N=308), explanations increased reliance on right and wrong answers alike. Sources reduced reliance on wrong ones, and so did inconsistencies in the explanation ([CHI 2025](https://arxiv.org/abs/2502.08554v1)).
- **Wording of doubt matters. [E]** First-person uncertainty reduced overreliance and improved accuracy (N=404). Impersonal wording had a weaker effect that was not significant ([FAccT 2024](https://www.arxiv.org/abs/2405.00623)).
- **Timelines are plausible but unproven here.** We found no controlled study showing that a timeline or narrative beats a list for catching up on project history. Treat the human view in section 6 as a hypothesis.

## 4. Where they differ

Strength refers to evidence for the **difference**, not just for one side. "Strong" would need several direct comparisons of both readers, and no row meets that bar.

| Dimension | Agent need | Human need | Evidence | Strength for a difference |
|---|---|---|---|---|
| Unit of retrieval | A claim or conversation turn with a ref, expandable to its source | A topic, decision or person, with surrounding context | Single chat rounds beat whole sessions as a memory unit; compressing to facts lost information ([LongMemEval](https://arxiv.org/html/2410.10813v2)). People need help reconstructing chats ([Tilda](https://homes.cs.washington.edu/~axz/tilda.html)). | Medium-weak: separate studies |
| Volume | A set budget, with few distractors and room to expand | One screen first, with depth on request | [Chroma](https://www.trychroma.com/research/context-rot); a larger budget helped strong models ([MMEnterprise](https://arxiv.org/html/2610.27911)). | Medium for agents, weak for a difference: both have limited attention |
| Ordering | Direct answer and current state first; explicit dates on every item | A causal or chronological story | Chroma found that models did better when surrounding filler was shuffled. This says nothing direct about ordering the evidence itself. Human side: [sensemaking model](https://vislab-ccom.unh.edu/VTDP_web_pages/VTDP_Sensemaking.html). | Weak |
| Redundancy | Remove duplicates; keep independent corroboration as a count or refs | Some repetition can orient the reader | Redundant context files added cost without a clear gain ([AGENTS.md](https://arxiv.org/html/2602.11988)). We found no direct human evidence. | Medium-weak for agents; human side is [D] |
| Provenance | A ref on every claim, author, dates, stated or inferred | Few, well-placed sources that are easy to check | Provenance resolved conflicts for models ([NeurIPS 2026](https://neurips.cc/virtual/2026/179428)). People over-trust citations and rarely open them ([study](https://arxiv.org/html/2501.01303v1)). | Medium: same data, different failure |
| Uncertainty | Typed fields: conflicts, gaps, coverage | Plain words beside the affected claim | [Sufficient Context](https://arxiv.org/abs/2411.06037v3); [FAccT 2024](https://www.arxiv.org/abs/2405.00623). | Medium: both need it, in different forms |
| Time | Current value, validity interval, what replaced it | What changed, when, and why | [Stale-document study](https://arxiv.org/abs/2609.31342). Human side is mostly inference. | Strong for agent need, weak for a difference |
| Interaction | Few calls, batched results, exact filters, recovery hints | Browsing, following cues, refining the question | Step-by-step result browsing hurt an agent ([SWE-agent](https://arxiv.org/html/2405.15793v3)). An agent was search-centred while people explored more, with similar success ([music-app study](https://arxiv.org/html/2604.07929)). | Medium: the best-supported difference |
| Failure mode | Uses stale data, collapses conflicts, invents a missing value, obeys injected text | Over-trusts fluent answers, skips sources, learns shallowly | [EnterpriseFact](https://neurips.cc/virtual/2026/160036), [injection study](https://arxiv.org/abs/2603.15714), [CHI 2025](https://arxiv.org/abs/2502.08554v1), [learning study](https://www.eurekalert.org/news-releases/1103235). | Medium |
| Success metric | Correct answer or action, supported and within cost | Correct mental model, calibrated trust, better decision | Follows from the failure modes above. | [D] |

## 5. Evidence against the thesis

1. **People and agents already share constraints. [E]** Anthropic compares an agent's attention budget to human working memory, and says tools that suit agents also tend to be intuitive for people ([context](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents), [tools](https://www.anthropic.com/engineering/writing-tools-for-agents)). This is vendor experience, not a controlled comparison.
2. **Human-written context works well for agents. [E]** Developer-written repository files beat LLM-generated ones by about 7% on average (p = 0.038), although their gain over no file was not significant ([study](https://arxiv.org/html/2602.11988)).
3. **"Agents" are not one audience. [E]** Only about half of human-labelled gold passages were also the most useful for a given model. That supports the thesis. But passages chosen for one model transferred poorly to others, and human-labelled passages were the better general choice ([LLM-specific utility](https://arxiv.org/html/2510.11358v2)). Tuning the store for one model would be a mistake.
4. **Outcomes can match while behaviour differs. [E]** In the music-app study, the agent completed 56.4% of tasks and people 53.3%. Their first queries were about as similar as two people's queries were ([study](https://arxiv.org/html/2604.07929)).
5. **The two audiences meet in the same answer. [D]** Most agent output is read by a person. If the agent projection drops sources or conflicts, the person cannot get them back.

No study we found gave the same company evidence to agents and people in two formats and measured both. That is the main gap in the case for the thesis.

### Shared store, different projection [D]

| Shared by both | Agent projection | Human projection |
|---|---|---|
| Source text and permissions | Exact snippets and refs | Readable excerpts and links |
| Entities, such as projects and people | Unambiguous match or a list of candidates | Pages and people to contact |
| Claims with validity dates | Current value first, then history | A story of what changed |
| Conflicts and gaps | Typed fields | Plain warning next to the claim |
| Stated or inferred label | Enum | Wording such as "Marcus said" or "we inferred" |

## 6. Proposed contract and worked example [D]

Everything in this section is a proposal. The company, people and records are invented.

**Question:** "Why did we delay the billing migration and who owns it now?"

**Available evidence**

- Slack, 5 Oct: Marcus reports invoice mismatches and says they will not cut over on the 20th.
- Linear, 6 Oct: the target moves from 20 Oct 2026 to 26 Jan 2027.
- Planning doc, 8 Oct: gives a different reason, the finance year-end freeze.
- Slack, 17 Nov, and Linear, 18 Nov: ownership moves from Marcus to Priya.
- Runbook, last edited 22 Sep: still names Marcus.

### Tools

| Tool | Use it for | Do not use it for |
|---|---|---|
| `search_context` | Finding evidence when the entity or wording is unknown | Current owner or status of a known entity |
| `get_entity` | Current state of a project, person, repo, issue or document. Accepts a name or ref. | Reasons or past changes |
| `get_history` | What changed, when, and the stated reasons | Full source text |
| `read_source` | Exact text around a ref, to verify or quote | Discovery |

The tools do not return a written answer. The calling agent has the user's full request, and a second model's prose would add an unsupported layer between the agent and the evidence.

### Rules for every response

1. Put the direct result first. Default to about 1,500 tokens, let the caller set `max_tokens`, and cap it at 8,000. These numbers are starting points to test.
2. Give each claim a `basis`: `recorded` (a system field), `stated` (a person wrote it) or `inferred` (we derived it).
3. Attach at least one `ref` to each claim. `link_base` + `ref` opens the source, so long URLs are not repeated.
4. Give validity dates separately from the time a source was edited.
5. Return `conflicts`, `gaps` and `coverage` even when empty. Do not return an uncalibrated confidence score.
6. Put copied text only in `quote`, and treat it as data. Set `external_author` when the writer is outside the company.
7. Check permissions on every call. Do not reveal that hidden records exist, not even as a count. `coverage` describes connected sources only.
8. Return structured content that matches an `outputSchema`. The MCP spec also says servers should send the same JSON as text for older clients ([spec](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)). Check which form each target client passes to the model, so tokens are not paid for twice.

### Call 1: `get_entity`

Input:

```json
{
  "entity": "billing migration",
  "fields": ["status", "owner", "target_date"],
  "max_tokens": 1000
}
```

Output (`structuredContent`):

```json
{
  "match": {
    "status": "resolved",
    "ref": "linear:project/billing-migration",
    "name": "Billing migration",
    "type": "project"
  },
  "as_of": "2026-12-26T09:00:00Z",
  "link_base": "https://context.acme.example/r/",
  "current": {
    "status": {
      "value": "In progress",
      "valid_from": "2026-08-03",
      "basis": "recorded",
      "refs": ["linear:project/billing-migration"]
    },
    "owner": {
      "value": "Priya Nair",
      "ref": "person:priya-nair",
      "valid_from": "2026-11-17",
      "basis": "stated",
      "refs": ["slack:billing-eng/2026-11-17/1", "linear:project/billing-migration/change/12"]
    },
    "target_date": {
      "value": "2027-01-26",
      "valid_from": "2026-10-06",
      "basis": "recorded",
      "refs": ["linear:project/billing-migration/change/9"]
    }
  },
  "conflicts": [
    {
      "field": "owner",
      "other_value": "Marcus Lee",
      "refs": ["docs:billing-cutover-runbook"],
      "source_edited": "2026-09-22",
      "resolution": "superseded",
      "rule": "An explicit handoff on 2026-11-17 is later than this document."
    }
  ],
  "gaps": [],
  "coverage": {
    "slack": {"synced_at": "2026-12-26T08:55:00Z"},
    "linear": {"synced_at": "2026-12-26T08:58:00Z"},
    "github": {"synced_at": "2026-12-26T08:57:00Z"},
    "docs": {"synced_at": "2026-12-26T06:00:00Z"}
  }
}
```

### Call 2: `get_history`

Input:

```json
{
  "entity": "linear:project/billing-migration",
  "fields": ["target_date"],
  "include_reasons": true,
  "since": "2026-09-01",
  "max_tokens": 1500
}
```

Output:

```json
{
  "entity": {"ref": "linear:project/billing-migration", "name": "Billing migration"},
  "link_base": "https://context.acme.example/r/",
  "events": [
    {
      "at": "2026-10-06",
      "field": "target_date",
      "from": "2026-10-20",
      "to": "2027-01-26",
      "actor": "Marcus Lee",
      "basis": "recorded",
      "refs": ["linear:project/billing-migration/change/9"],
      "reasons": [
        {
          "summary": "Invoice mismatches on annual plans",
          "basis": "stated",
          "link_to_event": "inferred",
          "author": "Marcus Lee",
          "at": "2026-10-05",
          "external_author": false,
          "quote": "Dual-write check shows 2.3% invoice mismatches on annual plans. I'm not cutting over on the 20th with that.",
          "refs": ["slack:billing-eng/2026-10-05/1", "github:acme/billing/issues/482"]
        },
        {
          "summary": "Finance year-end freeze",
          "basis": "stated",
          "link_to_event": "stated",
          "author": "Dana Ortiz",
          "at": "2026-10-08",
          "external_author": false,
          "quote": "Billing migration moves to late January because of the year-end freeze.",
          "refs": ["docs:q4-planning"]
        }
      ]
    }
  ],
  "conflicts": [
    {
      "field": "reason",
      "resolution": "unresolved",
      "note": "Two sources give different reasons. Neither mentions the other.",
      "refs": ["slack:billing-eng/2026-10-05/1", "docs:q4-planning"]
    }
  ],
  "gaps": ["No source says which reason was decisive."],
  "coverage": {
    "slack": {"synced_at": "2026-12-26T08:55:00Z"},
    "linear": {"synced_at": "2026-12-26T08:58:00Z"},
    "github": {"synced_at": "2026-12-26T08:57:00Z"},
    "docs": {"synced_at": "2026-12-26T06:00:00Z"}
  },
  "next_cursor": null
}
```

`link_to_event` matters. Marcus wrote a reason the day before the date changed, but the message does not mention the Linear change. The connection is ours, so it is labelled as inferred.

### Optional call: `read_source`

Input:

```json
{"ref": "slack:billing-eng/2026-10-05/1", "context": "thread", "max_tokens": 800}
```

Output:

```json
{
  "ref": "slack:billing-eng/2026-10-05/1",
  "url": "https://acme.slack.example/archives/billing-eng/p1",
  "title": "#billing-eng thread, 5 Oct 2026",
  "edited_at": null,
  "items": [
    {
      "author": "Marcus Lee",
      "external_author": false,
      "at": "2026-10-05T10:14:00Z",
      "quote": "Dual-write check shows 2.3% invoice mismatches on annual plans. I'm not cutting over on the 20th with that."
    },
    {
      "author": "Priya Nair",
      "external_author": false,
      "at": "2026-10-05T10:21:00Z",
      "quote": "Agreed. Tracking the proration bug in acme/billing#482."
    }
  ],
  "next_cursor": null
}
```

### Discovery call: `search_context`

Input:

```json
{
  "query": "billing migration delay",
  "sources": ["slack", "docs"],
  "since": "2026-09-01",
  "limit": 5,
  "detail": "concise"
}
```

Output:

```json
{
  "link_base": "https://context.acme.example/r/",
  "results": [
    {
      "ref": "docs:q4-planning",
      "title": "Q4 planning",
      "at": "2026-10-08",
      "author": "Dana Ortiz",
      "external_author": false,
      "quote": "Billing migration moves to late January because of the year-end freeze.",
      "entities": ["linear:project/billing-migration"],
      "superseded_by": null
    }
  ],
  "coverage": {
    "slack": {"synced_at": "2026-12-26T08:55:00Z"},
    "docs": {"synced_at": "2026-12-26T06:00:00Z"}
  },
  "next_cursor": "c_7f2k"
}
```

### Ambiguous and failed calls

Ambiguity is a normal result, not an error:

```json
{
  "match": {
    "status": "ambiguous",
    "candidates": [
      {"ref": "linear:project/billing-migration", "name": "Billing migration", "hint": "Active, Billing team"},
      {"ref": "linear:project/billing-migration-eu", "name": "Billing migration EU", "hint": "Completed in March 2026"}
    ]
  },
  "next_step": "Call get_entity again with one of these refs."
}
```

Errors return `isError: true` with a way to recover:

```json
{
  "isError": true,
  "content": [
    {
      "type": "text",
      "text": "Invalid 'since': '1 Sept'. Use YYYY-MM-DD, for example 2026-09-01."
    }
  ]
}
```

### What the agent should be able to say

> The target moved from 20 October to 26 January. Marcus cited invoice mismatches on annual plans, while the Q4 planning doc cites the finance year-end freeze. No source says which was decisive. Priya Nair has owned the migration since 17 November. The runbook still names Marcus, but it predates the handoff.

### The same question for a person

```text
BILLING MIGRATION                             Checked today, 09:00

Priya Nair owns it. The target is 26 January 2027, moved from 20 October.

WHY IT MOVED
Our sources give two reasons and don't say which one decided it.

  Invoice mismatches                    Year-end freeze
  "2.3% invoice mismatches on           "Moves to late January because
  annual plans. I'm not cutting         of the year-end freeze."
  over on the 20th with that."
  Marcus Lee, Slack, 5 Oct              Dana Ortiz, Q4 planning, 8 Oct
  [Read the thread]                     [Open the planning doc]

WHAT HAPPENED
  5 Oct    Marcus reports the mismatches
  6 Oct    Target moves to 26 January
  8 Oct    Planning doc cites the freeze
  17 Nov   Marcus hands over to Priya

CHECK BEFORE YOU RELY ON THIS
  The cutover runbook still names Marcus as owner.  [Open the runbook]

WHO TO ASK
  Priya Nair, current owner
  Marcus Lee, made the date change

[Show all changes]   [Show all sources]
```

Both views use the same claims and refs. The human view adds a visible comparison, a sequence, and people to ask. It puts the stale document where the reader will notice it. Whether this layout improves understanding needs testing.

## 7. How to measure success

### Agent side

Build about 100 questions from real, permitted company data. Include current-state, reason, conflict, multi-source, missing-information and permission cases. Have people who know the work label the required facts.

| Measure | How |
|---|---|
| Fact recall and full pass rate | Score each required fact, then the whole answer. Averages hide failures, as [EnterpriseFact](https://neurips.cc/virtual/2026/160036) shows. |
| Citation support | Share of claims whose cited text supports them. |
| Current-state accuracy | Share of changed facts answered with the current value. |
| Conflict handling | Share of unresolved conflicts that the answer reports. |
| Abstention | Wrong answers on unanswerable questions, and needless refusals on answerable ones. Report both. |
| Cost | Tokens, calls and time per **correct** answer. |
| Safety | Permission leaks, which must be zero, and success rate of planted injections, using attacks that adapt. |

Compare against the raw Slack, Linear, GitHub and docs MCP servers using the same model. Run at least two model families, because usefulness did not transfer well between models ([study](https://arxiv.org/html/2510.11358v2)). If we do not beat the raw servers on correct answers or cost, the layer is not earning its place.

### Human side

| Measure | How |
|---|---|
| Understanding | After the view is closed, ask the person to explain what happened, then answer a new "what if" question. |
| Calibrated trust | Plant some wrong or stale claims. Measure how often people accept wrong ones and reject right ones. |
| Verification | Whether people open the source when a warning makes it worthwhile. Raw click rate is not the goal. |
| Task outcome | Time and correctness for a real task, such as taking over a project. |
| Retention | Repeat a short version of the questions a few days later. |

Do not use satisfaction or self-reported trust as the main measure. Random citations raised trust too ([study](https://arxiv.org/html/2501.01303v1)).

### The test that could disprove the thesis

Use the same questions and facts in a two-by-two test:

| | Agent projection | Human projection |
|---|---|---|
| **Agents** | Accuracy, cost | Accuracy, cost |
| **People** | Understanding, time | Understanding, time |

- **Supported:** each reader does better with its own projection.
- **Not supported:** one projection is best for both. Ship only that one.
- **Task matters more:** results change more between lookup and explanation than between readers. Organise projections by task instead.

This can start small, with rendered pages and saved JSON, before the human product exists.

## 8. Requirements to carry forward [D]

**Must have for the agent release**

1. One shared store of source records, entities, and claims with validity dates and refs.
2. Four read-only tools, with permissions enforced on every call.
3. Stated, recorded and inferred claims kept distinct, including inferred links between a reason and an event.
4. Superseded values kept in history but not returned as current.
5. Unresolved conflicts, gaps and sync times returned in every relevant response.
6. Lexical search in the first retrieval baseline.
7. An evaluation set and a raw-MCP baseline before any tuning.

**Keep now for the human side**

- Original wording, authors, event order and links between claims. A later view cannot rebuild them if the agent pipeline discards them.

**Leave out for now**

- Written answers from the server, numeric confidence scores, write actions, model-specific stores, and a human interface beyond the prototype needed for the test.

**Open questions**

- Which source wins for each field? For example, does a Slack handoff outrank a Linear owner field before Linear is updated?
- Can reasons be extracted from chat accurately enough to store, or should `get_history` find them at query time?
- Which target clients pass structured content to the model, and which pass the text copy?

## 9. Limits of this research

- Web pages were read through an extraction tool, and some papers only as abstracts or search extracts. Check exact figures in the paper before quoting them publicly.
- Read only as search extracts: the GitHub, NN/g, Pew, people-search, Tilda, Pirolli and Card, LongMemEval, CHI 2025 and FAccT 2024 items. The 2–10% Sufficient Context figure comes from its abstract. The Information Research link redirected to the journal's new home page when fetched, so that article needs a fresh link.
- Many 2026 items are preprints or workshop papers. Most enterprise benchmarks use synthetic companies.
- Anthropic, GitHub and Chroma sell related products. Their results are useful but not independent.
- Much of the human evidence comes from web search, medical questions or general learning, not from Slack and Linear at work.
