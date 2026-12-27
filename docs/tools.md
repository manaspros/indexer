# What an agent can do

| Tool | Use |
|---|---|
| `search_context` | Up to 3 queries, exact terms, filters by source, kind and date, or a search inside earlier results |
| `read_source` | Read one source or its whole thread as numbered lines, by ref, key (`PAY-12`, `acme/payments#210`) or URL. Includes assignees, lead, due date, priority and labels |
| `get_entity`, `get_history` | Current state, and what changed. Off by default: set `extra_tools = true` in `config.toml` |

Each result gives its author, assignees, dates and link, and names a newer item if a recorded or written link says it replaces this one. A replacement the agent can't read isn't mentioned. Fields with nothing to say are left out. An empty answer reads the same whether the thing is hidden or doesn't exist.

If semantic search or the reranker is switched on but fails, the search still answers and names the part under `degraded`. Parts that are switched off, as both are by default, aren't mentioned.

All of them only read. There is no tool that writes to a source.
