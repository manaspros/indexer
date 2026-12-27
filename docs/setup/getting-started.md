# Getting started with your own sources

Try it on a test organisation or workspace first. No connector has run against a live account yet.

You need Python 3.12 or later, [uv](https://docs.astral.sh/uv/), and **full-disk encryption** on the machine (BitLocker, FileVault or LUKS). The index holds copies of company text and is not encrypted by this program.

```sh
git clone https://github.com/manaspros/indexer indexer
cd indexer
uv sync
uv run indexer init --name "Your Name" --email you@company.com
```

Use the email your source accounts have verified. It is how the server knows which accounts are yours.

**1. Connect a source.** Follow the page for it to make a token, then run the command. It asks for the token, tries it, and saves it in a file only you can read.

| Source | Make the token | Then |
|---|---|---|
| GitHub | [docs/setup/github.md](github.md) | `uv run indexer connect github --include your-org/your-repo` |
| Linear | [docs/setup/linear.md](linear.md) | `uv run indexer connect linear` |
| Slack | [docs/setup/slack.md](slack.md), including open questions about Slack's terms | `uv run indexer connect slack` |

**2. Sync, then check.**

```sh
uv run indexer sync
uv run indexer people list      # are your accounts linked?
uv run indexer doctor
```

`people list` should show an account such as `github:user:12345` under your name. `doctor` will warn that there is no active agent, which is expected until step 3.

If an account is missing, link it: `uv run indexer people link you@company.com github:user:12345`. [How to find a GitHub account id](github.md#matching-people). A similar name is never enough to link an account.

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

To share one server between people, see [docs/setup/team.md](team.md).
