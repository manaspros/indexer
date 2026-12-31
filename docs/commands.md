# Commands

| Command | Does |
|---|---|
| `indexer demo` | Shows two people getting different answers, with invented data. Needs no accounts, and leaves nothing behind |
| `indexer init` | Creates the settings and an empty index in `~/.indexer` (change it with `--home` or `INDEXER_HOME`). Refuses a folder that other users of the machine can open |
| `indexer connect SOURCE` | Adds a source, after trying its token |
| `indexer disconnect SOURCE` | Deletes everything stored from a source, and its token. Agents and other settings stay, as do account ids needed to keep accounts right. Someone added with `people add` who already matched an account there is removed with it if they have no account elsewhere, so add them again |
| `indexer import-slack PATH` | Loads a Slack export, to avoid a slow first import |
| `indexer sync [SOURCE] [--full]` | Syncs now. `--full` also looks for deletions that were missed |
| `indexer status [--json]` | Last syncs, failures, unfinished imports, and what is hidden and why. `sweep` is the search for missed deletions: hourly for Linear, daily for the rest. `tidy` merges small parts of the search index, hourly and after a first import. It changes no result, only speed |
| `indexer containers` | Lists every channel, team and repository with its id, and which are hidden from everyone and why. For the administrator |
| `indexer people list\|add\|link\|unlink` | People and their accounts |
| `indexer agent add\|list\|revoke` | Agents and what they may use |
| `indexer serve [--stdio]` | Runs the MCP server and the syncing |
| `indexer reset-vectors` | Embeds everything again after changing the embedding model |
| `indexer estimate [PROFILE] [--people N]` | Estimated costs per profile. Quality is shown only where a recorded benchmark run measured it |
| `indexer doctor` | Checks the local setup, without contacting any source |
| `indexer audit [--person P] [--agent ID] [--since DATE] [--limit N] [--json]` | Who searched and read what. For the administrator |

Tokens are never accepted as command-line arguments, where other programs could see them. You can type them, pipe them in, or set `INDEXER_GITHUB_TOKEN`, `INDEXER_LINEAR_TOKEN` or `INDEXER_SLACK_TOKEN`. All settings are explained in [docs/setup/settings.md](setup/settings.md).

## Audit log

`indexer audit` shows every search, source read and Ask made through MCP and the browser page: time (UTC), agent id, person id, tool, the query or ref asked for, the ids returned, and `ok`, `refused` or `error`. Refused tokens appear too, without the token. `--since` is a date or time in UTC. `--limit` keeps the newest N, 100 unless you use `--json`, which exports everything that matches.

It runs on the server's machine, on a file only you can read. No agent tool or web page shows it. [Settings](setup/settings.md#audit-log) say what is kept and for how long.
