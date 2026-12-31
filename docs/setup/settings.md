# Settings

Settings are in `config.toml` in the home folder (`~/.indexer`, or `INDEXER_HOME`). `indexer init` writes every setting there, so edit the existing line instead of adding a second one. Restart the server after changing them.

| Setting | Default | Meaning |
|---|---|---|
| `host`, `port` | `"127.0.0.1"`, `8765` | Where the HTTP server listens |
| `public_url` | `""` | The `https://` address others use. Required if `host` isn't this machine |
| `extra_tools` | `false` | Adds `get_entity` and `get_history` |
| `calls_per_minute` | `120` | Limit for each agent |
| `content_minutes` | `5` | How often to fetch new content |
| `access_minutes` | `15` | How often to copy access lists. At most half of either limit below |
| `max_age_restricted_minutes` | `60` | Private content is hidden when its access list is older than this |
| `max_age_members_minutes` | `1440` | The same for content open to all members. Also the limit for accounts: one its source has not listed for this long reads nothing from that source. People you add yourself have no limit |
| `excluded_sources` | `[]` | Never show these sources to anyone |
| `excluded_containers` | `[]` | Never show these channels, teams or repositories, by full id, such as `slack:channel:C0123`. `indexer containers` lists them |
| `semantic_search` | `false` | Also search by meaning, with a local model. Needs `uv sync --extra local-models`. Its effect on quality is not measured here |
| `rerank` | `false` | Put the best results in a better order with a local model. See below |
| `rerank_depth` | `30` | How many text chunks it orders for each search. Time grows with the number |
| `long_passages` | `5` | How many of the first search results show their whole passage |
| `short_passage_chars` | `600` | About how much text the other results show, around the best match. At least 100 |
| `github_include` | `[]` | Owners or `owner/repo` to index. Empty means all the token sees |
| `github_api` | `"https://api.github.com"` | Another address for the GitHub API, such as a fake one for testing. For GitHub Enterprise Server give `https://HOST/api/v3`; GraphQL is then asked at `https://HOST/api/graphql`. Never tried on a live server |
| `slack_direct_messages` | `false` | Index direct messages too |
| `audit_log` | `true` | Record who searched and read what. See [below](#audit-log) |
| `audit_days` | `90` | Audit records older than this are deleted. At least 1 |
| `audit_queries` | `true` | Keep the text of queries and questions in the audit log |
| `server_id` | random | Ties agent tokens to this server. Changing it cancels every token |
| `[sources]` | | Which sources are connected |

Raising the two `max_age` limits means a person who lost access can keep it here for longer when syncing fails.

`excluded_sources` and `excluded_containers` hide content that is already stored. They don't delete it: use `indexer disconnect` for that.

**Reranker.** Keyword search finds the candidates, and `ettin-reranker-150m-v1` (Apache-2.0) then orders the best of them. No text leaves the machine.

1. Run `uv sync --extra local-models`.
2. Run `indexer download-reranker`. It fetches 150 MB from Hugging Face once, at a fixed revision, and checks each file.
3. Set `rerank = true` and restart the server. Loading took 37 seconds on our laptop, and a search in that time waits for it.

It needs an Intel GPU to be usable. Measured on a Core Ultra 9 185H laptop that was busy with other work:

| Where it runs | Chunks | Added to each search |
|---|---:|---:|
| Intel Arc GPU | 30 | 3.1 s median, 8.8 s for the slowest 5% |
| Intel Arc GPU | 100 | 11.7 s median, 17.0 s for the slowest 5% |
| CPU | 30 | About 50 s, so leave it off |

Without a GPU it falls back to the CPU, and `indexer doctor` says so. It handles one search at a time, so people searching at once wait for each other. If the model is missing or fails, search goes on without it and lists `reranker` under `degraded`. It finds better results in our tests ([numbers](../benchmarks/README.md#reranker)), but whether agents then answer better is not measured yet. That is why it is off by default.

## Audit log

Records are in `audit.db` in the home folder, readable only by you. Read them with [`indexer audit`](../commands.md#audit-log).

- **Never kept:** source text, answers, Indexer tokens and API keys. A key pasted into a query is blanked if it looks like one of ours, GitHub's, Linear's, Slack's, Google's (`AIza`), Groq's (`gsk_`) or an `sk-` key. Other kinds are not recognised.
- **Kept:** what was asked. A query can itself quote private text, and Ask's model writes its own queries from what it has read. `audit_queries = false` leaves out queries, exact terms and questions, and keeps a ref asked for only if the call returned that ref.
- **If a record can't be written** (a full disk, say), the call is still answered and an error is logged. Check the server's log if the audit must be complete.
- **Refusals** are limited, so that they can't fill the disk. Refused sign-ins are recorded at most 60 times a minute, other calls without a valid token at most 60 times a minute, and calls over the rate limit at most 60 times a minute for each agent. A request from the browser page with no session cookie, or one rejected as malformed, is not recorded.
- **Retention:** old records are deleted when the next one is written or the log is read. `audit_log = false` stops recording and keeps what is there; delete `audit.db` to remove it. `indexer disconnect` doesn't touch it.

**Approved terms.** Put company terms your team has reviewed in `terms.json` in the same folder. `read_source`, `get_entity` and `get_history` then accept a term as a name for the items it links to that the caller can read. Restart the server after changing the file.

```json
{
  "terms": [
    {
      "name": "Checkout",
      "definition": "The service that takes payments.",
      "audience": "everyone",
      "aliases": ["cart service"],
      "linked_items": ["linear:issue:4f1c"],
      "approved_by": "github:user:12345",
      "approved_at": "2026-12-01T00:00:00Z"
    }
  ]
}
```

- `audience` is who may see the term: `"everyone"`, or a list of container ids such as `["slack:channel:C0123"]`, for people who can read all of them. `indexer containers` lists them.
- `linked_items` are refs, as search results give them.
- `approved_by` and `approved_at` go together. A term without them does nothing.
- An unknown field is an error, and the server doesn't start.

**Secrets** are files in `secrets/`, readable only by you, or environment variables: `INDEXER_GITHUB_TOKEN`, `INDEXER_LINEAR_TOKEN`, `INDEXER_SLACK_TOKEN`, `INDEXER_SLACK_APP_TOKEN` and `INDEXER_AGENT_TOKEN` (for `serve --stdio` without `--agent`). The environment wins, but is never saved: a server that an MCP client starts usually can't see it, so save the token with `indexer connect` instead. The server refuses a secret file that other users can read.
