# indexer

**Permission-aware search over your company's Slack, GitHub and Linear, for AI agents. Self-hosted, in one SQLite file, over [MCP](https://modelcontextprotocol.io).**

Each agent gets only what the person it works for can already open.

> [!WARNING]
> **Early version.** The connectors have only been tested against fake API servers, never a live workspace. Try it on a test organisation before real data. No licence has been chosen yet, so please read [Licence](#licence) before you reuse the code.

## Try it in a minute

No accounts or tokens needed. You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/manaspros/indexer
cd indexer
uv sync
uv run python examples/demo.py
```

The demo asks one question for two people in an invented company:

```text
Question: Why did the billing cutover move?

Asha's agent gets 2 results:
  billing    The billing cutover moved from 30 September to 15 November.
  leads      Billing cutover: we move it because the Acme contract is not signed.

Ben's agent gets 1 result:
  billing    The billing cutover moved from 30 September to 15 November.
```

Ben isn't in the private `leads` channel. His agent doesn't get the message, and nothing in the reply says that one was left out.

## How it works

```mermaid
flowchart LR
    S[Slack] --> I
    G[GitHub] --> I
    L[Linear] --> I
    I[("One SQLite file:<br/>text, reader lists,<br/>search index")] --> P{"What can this<br/>person open?"}
    P --> M[MCP server] --> A[Your agent]
```

1. **Connectors copy the text and its reader lists**: who is in each channel, repository and team.
2. **Every call works out what the person can open**, then searches only that.
3. **The server returns evidence**: passages with source, author, dates and links. Your agent writes the answer.

The agent gets two read-only tools, `search_context` and `read_source`. Nothing can write to your sources. [More about the tools](docs/tools.md).

## Connect your own sources

| Source | Guide |
|---|---|
| GitHub | [Token and settings](docs/setup/github.md) |
| Linear | [Token and settings](docs/setup/linear.md) |
| Slack | [App and settings](docs/setup/slack.md), including open questions about Slack's terms |

```sh
uv run indexer init --name "Your Name" --email you@company.com
uv run indexer connect github --include your-org/your-repo
uv run indexer sync
uv run indexer agent add "Claude Code" --person you@company.com --private
```

The last command prints what to paste into Claude Code or another MCP client. `--private` lets the agent use the private places that you can open yourself.

**Follow [Getting started](docs/setup/getting-started.md) for the full steps**, including disk encryption: the index holds copies of company text and isn't encrypted by this program. There are also guides for [sharing a server with a team](docs/setup/team.md), [all commands](docs/commands.md) and [all settings](docs/setup/settings.md).

## Permissions

> A person, or an agent acting for them, gets only what that person can open in the original tool. That covers the text and any sign that hidden information exists.

- Access is checked on every call. Hidden and nonexistent items get the same reply.
- Ranking uses word statistics from readable text only, so hidden text can't shift the results.
- If the server can't tell who may read something, nobody can.
- An agent's own limits can only narrow what its person sees.

**What it can't do**

- **Changes take time to arrive.** Someone who loses access in Slack can keep it here until the next copy of the reader lists: normally up to 15 minutes, longer if syncing fails. Private content is hidden once its list is over 1 hour old, and content open to all members after 24 hours.
- **Some deletions can go unnoticed for a while**, if the source refuses to say what was deleted. Only people who can still open that channel, repository or team can read it.
- **Whoever runs the server can read the whole index.**
- **Prompt injection isn't solved.** Results are marked as untrusted, but a document can still try to mislead your agent.

The full rule, with its reasons, is in [Access scopes](docs/research/10-access-scopes.md).

## What has been tested

| Check | Result on 27 December 2026 |
|---|---|
| Slack, GitHub or Linear partly failing (fake servers) | 531 scenarios, no leak found |
| Invented company, 80 people and 15,000 records | 10,425 access questions in process and again over HTTP, no leak found |
| Invented company, 200 people and 100,000 records | **Not finished:** 2 of 10 categories done |

"No leak found" isn't "leak-free". At 15,000 records, the 95% upper limit on the leak rate is 0.4% to 3.6%, depending on the category. [Status and limits](docs/STATUS.md).

<!-- benchmark:start -->
## Benchmark

An agent (Claude Haiku 5.5) answered 150 questions about an invented company with 14,818 documents, from [EnterpriseSaga](https://arxiv.org/abs/2612.25235). Claude Sonnet 5.6 judged the answers. Everyone in this run could read everything.

| Version | Answer score | Needed documents shown to the agent |
|---|---:|---:|
| Before our reviews | 62.1 | 80.7% |
| After them (`bench-candidate-2`) | 62.1 | 80.5% |
| The same, with the optional local reranker | 65.3 | 84.5% |

**No clear difference has been shown between these versions.** The reviews fixed access and reliability problems, and the score changed by 0.0 (95% interval -7.0 to +7.2). The reranker changed it by +3.2 (-4.0 to +10.4) and added about 10 seconds per question on a laptop, so it's off by default.

About two thirds of the lost points come from documents that no search showed. Searches now return 20 results instead of 10 because of that, and we haven't yet measured whether answers get better.

These are development questions that we also used to choose settings, on a small part of the dataset. **Don't compare the score with published ones.** [Results](docs/benchmarks/results/), [why answers failed](docs/benchmarks/results/2026-12-27-saga-failures.md) and [how to run it](docs/benchmarks/README.md).
<!-- benchmark:end -->

## Privacy

- The index stays on your machine. There is no telemetry.
- The server contacts the sources you connect. With the default settings it sends no text to a model provider.
- Your agent does send what it reads to its own model.

## Alternatives

Each of these connects to many more sources than this project, and all are further along:

- [Onyx](https://github.com/onyx-dot-app/onyx): chat, search and agents for a whole company. Copying permissions from the source [needs Onyx Cloud or its Enterprise Edition](https://docs.onyx.app/admins/connectors/overview).
- [PipesHub](https://github.com/pipeshub-ai/pipeshub-ai): a context layer and enterprise search platform. It lists permission sync under its [Business licence](https://github.com/pipeshub-ai/pipeshub-ai#business-and-enterprise-edition).
- [Omni](https://github.com/getomnico/omni): an Apache-2.0 AI agent for company data, on Postgres, with [permissions on each document](https://docs.getomni.co/user-guide/access-control).

Checked on 27 December 2026 from their documentation, not by running them. Choose this project if you want something small to read, run and test.

## Next

- Run each connector against a real test workspace.
- Measure 20 results per search, and answers for people who can read only part of the content.
- Confirm any gain once, on 430 questions we haven't opened.

## Development

```sh
uv run pytest -q
uv run ruff check .
```

The tests need no network or accounts. [GOAL.md](GOAL.md) has the design decisions, and [docs/research](docs/research) the evidence behind them. Bug reports are welcome, connector problems most of all. Please don't put tokens or company text in an issue.

## Licence

None has been chosen yet. Until there is one, you can read the code here, but you have no general permission to reuse or redistribute it.
