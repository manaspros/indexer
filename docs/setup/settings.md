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
| `github_include` | `[]` | Owners or `owner/repo` to index. Empty means all the token sees |
| `github_api` | `"https://api.github.com"` | Another address for the GitHub API, such as a fake one for testing. GitHub Enterprise Server is untested |
| `slack_direct_messages` | `false` | Index direct messages too |
| `server_id` | random | Ties agent tokens to this server. Changing it cancels every token |
| `[sources]` | | Which sources are connected |

Raising the two `max_age` limits means a person who lost access can keep it here for longer when syncing fails.

`excluded_sources` and `excluded_containers` hide content that is already stored. They don't delete it: use `indexer disconnect` for that.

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
