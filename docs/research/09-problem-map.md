# Problem map

Version 2, 2026-12-26. Built from reports 01 to 05, 07 and 08, corrected by `papers/claim-audit.md`. The other paper deep dives and the benchmark report (06) are still running, so every "best answer so far" is provisional.

How to use it: each piece has one question, one best answer so far, and what would change that answer. A piece is closed only when its evidence is graded A or B (see `papers/BRIEF.md`) or we have measured it ourselves.

**Status:** `leading` = evidence favours this answer. `test` = needs our own comparison. `open` = no good answer yet. `legal` = needs advice from a lawyer or the vendor.

## 1. The pieces

### A. Getting the data in

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| A1 | Which sources first? | GitHub, Linear, then Slack | Early users keep decisions in Notion | leading | 04 |
| A2 | How does a company connect Slack? | It creates its own internal app, which keeps full rate limits | Slack's written answer on open-source app templates | legal | 04 |
| A3 | Index or search live? | Support both per source; never store results from Slack's search API | Tests showing live search is good enough | test | 01, 04 |
| A4 | How do we stay in sync? | Polling is the source of truth and webhooks are hints; Slack uses events | Real throughput measurements | leading | 04 |
| A5 | How are edits and deletes handled? | Versions and tombstones in the record schema | - | leading | 04 |
| A6 | Google Drive and Notion? | Drive waits for legal advice; Notion is live search or admin-set audiences | Google and Notion terms | legal | 04 |

### B. Permissions and safety

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| B1 | Where are permissions enforced? | Filter before ranking, including ranking statistics, recheck final results, deny when unsure; exact search for readers with narrow access | Recall or latency cost of filtering | leading | 04, `permissions-security` |
| B2 | Who can see a derived fact? | Only people who can read every source behind it | Too many useful facts get hidden | leading | 04 |
| B3 | How do we prove there are no leaks? | Extend an existing suite (`ragleak`, Apache-2.0) with real source rules, side channels, revocation timing and cross-product runs | `ragleak` proving unsuitable when run | test | 01, `permissions-security` |
| B4 | What about malicious text in a message? | Controls outside the model: read-only tools, permission checks on every call; prompt and detector defences fail under adaptive attack | Adaptive tests of outside-the-model controls | open | 03, `permissions-security` |

### C. Structure and meaning

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| C1 | What structure comes free? | Ticket status and assignee, PR links, threads, timestamps | Linear history proving too untyped to use | leading | 05, 07 |
| C2 | Are two accounts the same person? | Deterministic signals first (email, IDs, links) | Measured match rates; none are published | open | 05 |
| C3 | Do we need an ontology? | Small, human-approved core (arm O1) | O1 fails to beat the same facts as plain text (B+) | test | 07 |
| C4 | Do we need a knowledge graph? | Not as the core; test it as an extra tool | It adds quality on top of a strong stack | test | 02, 05, 07 |
| C5 | How are decisions captured? | Optional index pointing to quoted messages | Extraction precision under 90%, or under 5 points gained | test | 05 |
| C6 | Who owns this? | Keep lead, assignee, code owner and claimed owner separate | - | leading | 07 |
| C7 | What is true now? | Recorded state, dates shown, and an explicit `superseded_by`; dates alone fail when only the old version is found | Labels don't help on workplace data | test | 02, 05 |

### D. Finding things

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| D1 | Base search | BM25 keyword search | Real questions that share few words with the answer | leading | 02 |
| D2 | Add vector search? | Test score blending beside rank fusion (RRF); either can lose when one half is weak | No gain on real data | test | 02 |
| D3 | Rerank? | Yes; scorer choice matters, not just size | Gain too small for the cost or delay | leading | 02 |
| D4 | How to split documents? | Pending | `retrieval-components` | open | 02, 08 |
| D5 | LLM enrichment at index time? | Little gain once retrieval is strong; compare with a free metadata prefix | Gain on short chat messages | test | 02, 08 |
| D6 | One search or many? | The agent searches repeatedly | - | leading | 02 |
| D7 | Does a small company need an index? | Unclear; raw-file search holds up on small corpora | Crossover point on our data | test | 02 |

### E. Giving it to agents

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| E1 | Which tools? | `search_context` and `read_source` first; `get_entity` and `get_history` as a separate test arm | State tools beating search and read alone | test | 03, `agentic-search` |
| E2 | Answer or evidence? | Return evidence; the caller's agent writes the answer | Small models doing better with more help | leading | 03, 08 |
| E3 | What goes in a result? | Claim, source, date, and whether it was recorded, stated or inferred | Extra fields cost tokens without helping | test | 03 |
| E4 | What if nothing is found or sources disagree? | Return gaps and conflicts as data | - | leading | 03 |

### F. Giving it to people (second phase)

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| F1 | A separate store for people? | No: one store, two views | - | leading | 03 |
| F2 | A separate view for people? | Probably; it starts from the story, not the current state | The two-by-two test shows one format wins for both | test | 03 |

### G. Cost and quality

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| G1 | What drives cost? | Questions, far more than indexing | Real question volume per person | leading | 08 |
| G2 | Who pays for the model? | The caller's agent, in an MCP-first design | - | leading | 08 |
| G3 | When is local worth it? | For privacy, control or heavy steady use | Local quality, which nobody has measured here | test | 08 |
| G4 | How do teams choose? | Profiles showing price and measured quality, or "not measured" | - | leading | 08 |

### H. Proving it and shipping it

| # | Question | Best answer so far | What would change it | Status | Source |
|---|---|---|---|---|---|
| H1 | What do we test on? | A synthetic enterprise benchmark plus a real linked dataset | 06 and `real-data` | open | 02 |
| H2 | What do we compare with? | Agent + BM25, raw files, Omni, PipesHub, and Claude with official MCP servers | What can be run fairly | leading | 01, 02 |
| H3 | Build, fork or reuse? | Try PipesHub v1.3.0 and Omni before building; both include permission sync under Apache-2.0 | How they perform in use | test | 01 |
| H4 | Why would anyone choose this? | Measured cost and quality profiles, plus the most complete public leak test; neither open permission sync nor a leak test alone is unique | A competitor ships these first | open | 01 |

## 2. The perspectives

Each perspective reviews every piece and may veto an answer only by naming a concrete failure.

| Perspective | Asks | Pushes hardest on |
|---|---|---|
| The calling agent | Can I answer correctly with few calls and tokens? | D, E |
| The employee | Can I trust this, and is it current? | C7, E4, F |
| The security admin | Can anyone see something they shouldn't, even briefly? | B, A3 |
| The person paying | What does each extra dollar buy? | D3, D5, G |
| The small or local model team | Does this work without a frontier model? | E1, E3, G3 |
| The open-source maintainer | Can a few people keep this running? | A, C3, H3 |
| The source vendor | Are you allowed to do this with our data? | A2, A3, A6 |
| The attacker | What can I plant, infer or outlast? | B |
| The sceptic | Would a simpler thing do just as well? | C, D7, H |

## 3. Where perspectives conflict

| Conflict | Combined answer | Decided by |
|---|---|---|
| Quality wants everything indexed; security and vendors want little stored | Index or live search is a per-source setting, behind the same tools | A3 test |
| Agents want the current answer; employees want to know why | One store holding both state and history, shown two ways | F2 test |
| Quality wants rich extracted facts; security must hide any built from private sources | Facts point to sources and inherit the strictest access | B2, leak suite |
| The ontology promises meaning; the maintainer fears upkeep | Small core filled from source systems, plus terms a person approves | C3: O1 against B+ |
| The ceiling wants the best models; the buyer wants a low bill | Every stage is swappable and measured alone | G4 |
| Frontier models may not need an index; small models may | Report results for each model size, never one average | D7, H2 |
| We want to build; the sceptic says others exist | Baselines run before any large build | H2, H3 |

## 4. Order of work

1. **Can we trust the inputs?** Claim audit, H1.
2. **What is the bar?** H2 baselines, D1, D6, D7.
3. **How good can finding get?** D2 to D5, one at a time on a strong base.
4. **Does meaning add anything?** C3, C4, C5, C7, always against B+.
5. **Does the agent use it well?** E1, E3, across model sizes.
6. **What does it cost?** G, using the measured runs from steps 2 to 5.
7. **Build decision.** H3 and H4, then the goal file.

**B is a gate, not a step.** Every piece must meet [10-access-scopes.md](10-access-scopes.md), and no quality or cost result counts if it relied on content the asker couldn't see.

## 5. Biggest unknowns

- Real workplace questions with checked answers (H1).
- Quality of local models on this task (G3).
- Matching people across tools (C2).
- Finding decisions in chat reliably (C5).
- Whether an index still helps the strongest models (D7, H2).
