# indexer

A self-hosted context layer for AI agents. You connect GitHub, Linear and Slack; your agents search them over [MCP](https://modelcontextprotocol.io). Each agent gets only what the person it works for can already open.

The server returns evidence (passages with source, author, dates and links), never written answers. Your agent writes the answer.

## Status: version 0, not proven

| Part | State |
|---|---|
| GitHub, Linear and Slack connectors | Tested only against fake API servers. **None has run against a live account or workspace** |
| Access rules, search, MCP server | Tested with invented companies, including a fake source running through the real store and server |
| Search quality | Not measured in this README. No claim is made here |
| Cost | Not measured |
| Large companies, or months of running | Not tested on real data. A review with invented data found problems at about 200 people. The serious ones are fixed, but only tested with invented data |

Expect to find bugs in the connectors first. Try it on a test organisation or workspace before real data.

**Licence:** none has been chosen yet, so this isn't open source until one is added.

## Quick start

You need Python 3.12 or later, [uv](https://docs.astral.sh/uv/), and **full-disk encryption** on the machine (BitLocker, FileVault or LUKS). The index holds copies of company text and is not encrypted by this program.

```sh
git clone <this repository> indexer
cd indexer
uv sync
uv run indexer init --name "Your Name" --email you@company.com
```

Use the email your source accounts have verified. It is how the server knows which accounts are yours.

**1. Connect a source.** Follow the page for it to make a token, then run the command. It asks for the token, tries it, and saves it in a file only you can read.

| Source | Make the token | Then |
|---|---|---|
| GitHub | [docs/setup/github.md](docs/setup/github.md) | `uv run indexer connect github --include your-org/your-repo` |
| Linear | [docs/setup/linear.md](docs/setup/linear.md) | `uv run indexer connect linear` |
| Slack | [docs/setup/slack.md](docs/setup/slack.md), including open questions about Slack's terms | `uv run indexer connect slack` |

**2. Sync, then check.**

```sh
uv run indexer sync
uv run indexer people list      # are your accounts linked?
uv run indexer doctor
```

`people list` should show an account such as `github:user:12345` under your name. `doctor` will warn that there is no active agent, which is expected until step 3.

If an account is missing, link it: `uv run indexer people link you@company.com github:user:12345`. [How to find a GitHub account id](docs/setup/github.md#matching-people). A similar name is never enough to link an account.

`sync` and `status` say if old Slack messages are still being imported. `status`, `doctor` and `containers` say if a repository or channel is hidden from everyone because its reader list couldn't be read, for example because the GitHub token lacks write access.

**3. Add your agent.**

```sh
uv run indexer agent add "Claude Code" --person you@company.com --private
```

**`--private` lets the agent use the private repositories, channels and teams that you can open yourself**, and direct messages if you index them. Without it, a question about a private repository gets an empty answer. Leave it out if the agent should see only what is open to all members, or name single places with `--container ID` (`indexer containers` lists the ids).

This prints the command and the JSON you need for step 4, with this agent's id filled in.

**4. Connect the MCP client.** For Claude Code, put the printed command after `--`:

```sh
claude mcp add --scope user company-context -- <the printed command>
```

`--scope user` makes it available in all your projects. Without it, Claude Code adds the server [only for the folder you are in](https://code.claude.com/docs/en/mcp).

For clients configured with JSON, paste the printed JSON into the client's settings. Starting took 20 to 30 seconds on a slow laptop. If Claude Code gives up, start it with a longer limit in milliseconds, such as `MCP_TIMEOUT=60000 claude`. Then ask your agent something that only your sources can answer.

The server also keeps the index up to date while it runs. **This needs tokens that `indexer connect` saved.** A token given only as an `INDEXER_*_TOKEN` variable is never saved, and a server started by your client usually doesn't get that variable. It then can't sync, and content disappears from answers as its access list gets too old. To fix that, unset the variable and run `indexer connect` again.

To share one server between people, see [docs/setup/team.md](docs/setup/team.md).

## What the agent can do

| Tool | Use |
|---|---|
| `search_context` | Up to 3 queries, exact terms, filters by source, kind and date, or a search inside earlier results |
| `read_source` | Read one source or its whole thread as numbered lines, by ref, key (`PAY-12`, `acme/payments#210`) or URL. Includes assignees, lead, due date, priority and labels |
| `get_entity`, `get_history` | Current state, and what changed. Off by default: set `extra_tools = true` in `config.toml` |

Each result gives its author, assignees, dates and link, and names a newer item if a recorded or written link says it replaces this one. A replacement the agent can't read isn't mentioned. Fields with nothing to say are left out. An empty answer reads the same whether the thing is hidden or doesn't exist.

A search result lists `dense` and `reranker` under `degraded` when those optional parts aren't in use. By default they are both off, and that isn't a fault.

All of them only read. There is no tool that writes to a source.

## The access promise

> A person, or an agent acting for them, gets only what that person can open in the original tool. That covers the text and any sign that hidden information exists.

- Access is checked on every call. A hidden item and a nonexistent one get the same reply.
- Search ranking uses word statistics from readable content only.
- If the server can't tell who may read something, nobody can.
- An agent's own limits can only narrow what its person sees. Revoking it takes effect on its next call.

**Limits you should know**

- **There is a delay.** We copy each source's access lists on a schedule. After someone loses access in the source, they can keep it here until the next copy: normally up to 15 minutes, longer if syncing fails.
- **The delay has a ceiling.** Private content is hidden when its access list is over 1 hour old, and content open to all members after 24 hours. This holds even if syncing stops completely. An account the source has not listed for 24 hours reads nothing from it, so someone deactivated there is shut out within a day even if the list of accounts keeps failing. A shorter failure of that list hides nothing. `indexer status` shows both limits and what is hidden now.
- **We copy the source's rules.** A channel that is too open in Slack is too open here.
- **Content the administrator excludes is hidden from everyone, but still stored on disk.** `indexer disconnect` is what deletes.
- **Whoever runs the server can read everything in the index**, and so can anyone with that person's files.
- **An answer can't be taken back** once an agent has it.
- **Prompt injection isn't solved.** Results are marked as untrusted, hidden characters are removed, and image links are defused, but a document you may read can still try to mislead your agent.
- **Timing** can vary slightly with load.

The full rule is in [docs/research/10-access-scopes.md](docs/research/10-access-scopes.md).

## Commands

| Command | Does |
|---|---|
| `indexer init` | Creates the settings and an empty index in `~/.indexer` (change it with `--home` or `INDEXER_HOME`). Refuses a folder that other users of the machine can open |
| `indexer connect SOURCE` | Adds a source, after trying its token |
| `indexer disconnect SOURCE` | Deletes everything stored from a source, and its token. Agents and other settings stay |
| `indexer import-slack PATH` | Loads a Slack export, to avoid a slow first import |
| `indexer sync [SOURCE] [--full]` | Syncs now. `--full` also looks for deletions that were missed |
| `indexer status [--json]` | Last syncs, failures, unfinished imports, and what is hidden and why. `sweep` is the search for missed deletions: hourly for Linear, daily for the rest |
| `indexer containers` | Lists every channel, team and repository with its id, and which are hidden from everyone and why. For the administrator |
| `indexer people list\|add\|link\|unlink` | People and their accounts |
| `indexer agent add\|list\|revoke` | Agents and what they may use |
| `indexer serve [--stdio]` | Runs the MCP server and the syncing |
| `indexer reset-vectors` | Embeds everything again after changing the embedding model |
| `indexer estimate [PROFILE] [--people N]` | Estimated costs per profile. Quality is shown only where a recorded benchmark run measured it |
| `indexer doctor` | Checks the local setup, without contacting any source |

Tokens are never accepted as command-line arguments, where other programs could see them. You can type them, pipe them in, or set `INDEXER_GITHUB_TOKEN`, `INDEXER_LINEAR_TOKEN` or `INDEXER_SLACK_TOKEN`. All settings are explained in [docs/setup/settings.md](docs/setup/settings.md).

## Development

```sh
uv run pytest -q
uv run ruff check .
```

The tests need no network or accounts. The plan is in [GOAL.md](GOAL.md) and the research behind it in [docs/research](docs/research).
