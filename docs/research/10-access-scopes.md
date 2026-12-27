# Access scopes: the rule every part of the design must obey

Version 1, 2026-12-26. The user set this as a core requirement. Evidence and grades are in [papers/permissions-security.md](papers/permissions-security.md); source-specific limits are in [04-connectors-permissions.md](04-connectors-permissions.md). This is the original design; [STATUS.md](../STATUS.md) says what is built and tested.

## 1. The rule

**A person, or an agent acting for them, gets only information that person can open in the original tool today.** This covers the text and any sign that hidden information exists.

If a feature cannot meet this rule, it does not ship. Quality and cost results count only if they were measured with the rule switched on.

## 2. How a scope is worked out

```
what this request may see
  = what the person can read in the source tools
  ∩ what this agent has been granted
  ∩ what this session was limited to   (optional, such as "Linear only")
  ∩ what the administrator allows      (such as "never index #legal")
```

Every step can only remove access. An agent never sees more than its user. If any part is unknown, the answer is no access.

**Example.** Asha can read `#payments`, `#leads-private` and the `billing` repository. Her coding agent is granted GitHub and public Slack channels only.

| Item | Asha | Her agent | Ben, who is not in `#leads-private` |
|---|---|---|---|
| Message in `#payments` (public channel) | Yes | Yes | Yes |
| Message in `#leads-private` | Yes | **No** | **No** |
| Pull request in `billing` | Yes | Yes | Only with repository access |
| Decision built from both channels | Yes | **No** | **No** |

Ben's agent is not told that something was hidden. It gets the same response as if the item did not exist.

## 3. Where scopes come from

| Source | The access boundary | Watch for |
|---|---|---|
| Slack | Channel or direct message | Guests, shared channels |
| Linear | Team | Single issues shared outside a private team; uploaded files use workspace-wide access |
| GitHub | Repository | Outside collaborators, nested teams |
| Google Drive | File, folder or shared drive | "Anyone with the link" is not the same as "show in search" |
| Notion | Cannot be read through a public API | Live search as the user, or an audience the administrator sets and we label as such |

People are matched across tools with verified signals only, such as a confirmed email. A similar name never grants access.

## 4. What it means for each part

| Part | Requirement |
|---|---|
| Connectors | Save content and its access rules together. Content without rules stays invisible |
| Keyword search | Search only readable containers, and count word statistics only over them |
| Vector search | Filter before ranking. Use exact search when a person can read little |
| Reranker and any model | Never receive a forbidden item, even to discard it |
| Ontology and graph | A link is visible only if both ends and its evidence are. The type list and approved company terms also need an audience |
| Facts, decisions, summaries | Store every input. Visible only to someone who can read all inputs of one complete evidence set |
| Current state and history | Old versions follow today's access, never the access at the time |
| Agent tools | Check on every call, including `read_source`. Hidden and nonexistent look identical |
| Coverage and gap messages | Say a source is unavailable only if the person may know it exists. Never give hidden counts |
| Caches, cursors, saved sessions | Belong to one identity and are rechecked on use |
| Logs and usage data | Store ids, not text, with their own restricted access |
| Human views | Use the same check as agents, with no separate path |

## 5. Enforcing it in layers

1. Work out the scope once per request, from one database snapshot.
2. Every query takes that scope as a required input. There is no unscoped search function to call by mistake.
3. Postgres row-level security acts as an independent second check.
4. Final results are rechecked just before they are returned. This step can only remove items.

**When access is removed:** apply removals before grants, and reach every copy (chunks, vectors, facts, summaries, caches). If access data for a source is too old, hide that source. Proposed limits are 1 hour for restricted content and 24 hours for the rest. These need testing, and the real delay should be published for each source. An answer already given to an agent cannot be taken back.

## 6. What it costs us

- **Company-wide summaries** cannot be shared freely. They are built inside one access boundary, or at question time for one person.
- **Some correct facts will be hidden** because one input was private. Measure how often.
- **Keyword search needs its own ranking statistics.** A standard search engine over one shared index does not meet the rule. Postgres `ts_rank` avoids the leak but ranks less well than BM25.
- **Caching saves less**, because results cannot be shared between people with different access.

## 7. Limits of the promise

- We copy the source's rules. If a channel is too open in Slack, it is too open here.
- Between a change in the source and our next sync, old access can remain. We can shorten and publish that delay, not remove it.
- An agent can still be misled by a document its user may read. Scopes do not solve prompt injection.
- System load can still affect timing slightly.

## 8. How we prove it

| Test | Pass |
|---|---|
| Every person against every item, through every tool | Zero leaks |
| Two companies identical except for one hidden item | The same results, order and counts |
| Mixed-source facts and links | Hidden if any required input is hidden |
| Access removed, with events dropped or sync stopped | Hidden within the published limit |
| Agent with less access than its user | Never exceeds its own grant |
| Readable items | Still found, so that returning nothing cannot pass |

These run on every change from the first connector on. The expected answers come from a separate program that shares no code with the product, and a deliberately broken version must fail.

## 9. Decisions and tests still open

1. Which leak-free keyword ranking to use: per-container BM25 statistics, or `ts_rank`. Compare quality and speed.
2. How much answer quality is lost for people with narrow access, reported by how much they can read.
3. Whether Omni's or PipesHub v1.3.0's permission code passes these tests.
4. Default agent grant. Proposed: the user picks sources when connecting an agent, with private channels and direct messages off until chosen.
